"""SQLite WAL state, cooldown, scoreboard, task, and fail-closed budget ledger."""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

from ..contracts import BudgetReservation, CostMode, ModelTier, QuotaTier, RouteSpec
from ..security import (
    assert_no_secret_literals,
    canonical_json,
    ensure_secure_dir,
    ensure_secure_file,
    now_utc_iso,
)


class StateStoreUnavailableError(RuntimeError):
    """Raised when the SQLite state ledger is corrupted, unreadable, or unwritable.

    Callers MUST fail closed (refuse metered invocations) when this is raised.
    """


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS discovered_routes (
    route_id TEXT PRIMARY KEY,
    node TEXT NOT NULL,
    harness TEXT NOT NULL,
    account_id TEXT NOT NULL,
    family TEXT NOT NULL,
    model TEXT NOT NULL,
    tier TEXT NOT NULL,
    capabilities_json TEXT NOT NULL,
    cost_mode TEXT NOT NULL,
    source TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    usable INTEGER NOT NULL DEFAULT 1,
    quota_tier TEXT NOT NULL DEFAULT 'standard'
);

CREATE TABLE IF NOT EXISTS cooldowns (
    scope_key TEXT PRIMARY KEY,
    failure_class TEXT NOT NULL,
    reason TEXT NOT NULL,
    blocked_at TEXT NOT NULL,
    reset_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS budget_ledger (
    reservation_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    stage_id TEXT NOT NULL,
    day_bucket TEXT NOT NULL,
    currency TEXT NOT NULL,
    reserved_amount REAL NOT NULL,
    settled_amount REAL,
    status TEXT NOT NULL CHECK (status IN ('reserved', 'settled', 'released')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_budget_account_day
    ON budget_ledger (account_id, day_bucket, status);

CREATE TABLE IF NOT EXISTS route_scoreboard (
    route_id TEXT NOT NULL,
    task_category TEXT NOT NULL,
    success_count INTEGER NOT NULL DEFAULT 0,
    repair_needed_count INTEGER NOT NULL DEFAULT 0,
    rate_limit_count INTEGER NOT NULL DEFAULT 0,
    avg_duration_ms REAL NOT NULL DEFAULT 0.0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (route_id, task_category)
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    goal TEXT NOT NULL,
    playbook_id TEXT NOT NULL,
    status TEXT NOT NULL,
    workspace_driver TEXT NOT NULL,
    source_path TEXT NOT NULL,
    sandbox_path TEXT,
    branch_name TEXT,
    base_snapshot_ref TEXT,
    next_wakeup_at TEXT,
    plan_sha256 TEXT NOT NULL,
    deliverables_path TEXT,
    proof_path TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_status_wakeup
    ON tasks (status, next_wakeup_at);

CREATE TABLE IF NOT EXISTS task_events (
    task_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    at TEXT NOT NULL,
    stage_id TEXT,
    event_type TEXT NOT NULL,
    user_message TEXT NOT NULL,
    tech_detail_json TEXT NOT NULL,
    PRIMARY KEY (task_id, seq),
    FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS task_chat_notifications (
    task_id TEXT PRIMARY KEY,
    plan_id TEXT,
    notify_pending INTEGER NOT NULL DEFAULT 1,
    acked_keys_json TEXT NOT NULL DEFAULT '[]',
    outbox_json TEXT NOT NULL DEFAULT '[]',
    terminal_acked_status TEXT,
    updated_at TEXT NOT NULL
);
"""


def local_day_bucket(dt_val: datetime | None = None) -> str:
    target = dt_val or datetime.now(timezone.utc).astimezone()
    return target.date().isoformat()


class StateDB:
    """Thread- and process-safe SQLite WAL ledger with explicit BEGIN IMMEDIATE locks."""

    def __init__(self, state_dir: str | Path) -> None:
        try:
            self.state_dir = ensure_secure_dir(state_dir, mode=0o700)
        except OSError as exc:
            raise StateStoreUnavailableError(f"Cannot prepare state directory {state_dir}: {exc}") from exc
        self.db_path = self.state_dir / "state.sqlite3"
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=15.0,
                isolation_level=None,  # Explicit transaction control
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 15000;")
            conn.execute("PRAGMA foreign_keys = ON;")
            return conn
        except (sqlite3.Error, OSError) as exc:
            raise StateStoreUnavailableError(f"Failed to open state ledger {self.db_path}: {exc}") from exc

    def _initialize(self) -> None:
        conn = self._connect()
        try:
            mode_row = conn.execute("PRAGMA journal_mode = WAL;").fetchone()
            if not mode_row:
                raise StateStoreUnavailableError("Unable to enable WAL journal mode")
            check_row = conn.execute("PRAGMA quick_check(1);").fetchone()
            if not check_row or check_row[0] != "ok":
                raise StateStoreUnavailableError(f"SQLite quick_check failed: {check_row[0] if check_row else 'empty'}")
            conn.executescript(SCHEMA_SQL)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(discovered_routes);").fetchall()}
            if "quota_tier" not in cols:
                conn.execute("ALTER TABLE discovered_routes ADD COLUMN quota_tier TEXT NOT NULL DEFAULT 'standard';")
            ensure_secure_file(self.db_path, mode=0o600)
        except (sqlite3.Error, OSError) as exc:
            raise StateStoreUnavailableError(f"State ledger corrupted or unusable ({self.db_path}): {exc}") from exc
        finally:
            conn.close()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except StateStoreUnavailableError:
            self._safe_rollback(conn)
            raise
        except sqlite3.IntegrityError:
            self._safe_rollback(conn)
            raise
        except (sqlite3.Error, OSError) as exc:
            self._safe_rollback(conn)
            raise StateStoreUnavailableError(f"Ledger write transaction failed: {exc}") from exc
        except Exception:
            self._safe_rollback(conn)
            raise
        finally:
            conn.close()

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            # Verify header integrity on read so mid-flight file corruption is caught immediately.
            row = conn.execute("PRAGMA quick_check(1);").fetchone()
            if not row or row[0] != "ok":
                raise StateStoreUnavailableError("SQLite integrity check failed during read")
            yield conn
        except StateStoreUnavailableError:
            raise
        except (sqlite3.Error, OSError) as exc:
            raise StateStoreUnavailableError(f"Ledger read failed: {exc}") from exc
        finally:
            conn.close()

    @staticmethod
    def _safe_rollback(conn: sqlite3.Connection) -> None:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
        except sqlite3.Error:
            pass

    # ------------------------------------------------------------------
    # 1. Discovered Routes
    # ------------------------------------------------------------------
    def upsert_route(self, route: RouteSpec) -> None:
        ts = now_utc_iso()
        caps_json = canonical_json(list(route.capabilities))
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO discovered_routes (
                    route_id, node, harness, account_id, family, model,
                    tier, capabilities_json, cost_mode, source, last_seen_at, usable, quota_tier
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(route_id) DO UPDATE SET
                    family = excluded.family,
                    tier = excluded.tier,
                    capabilities_json = excluded.capabilities_json,
                    cost_mode = excluded.cost_mode,
                    source = excluded.source,
                    last_seen_at = excluded.last_seen_at,
                    usable = excluded.usable,
                    quota_tier = excluded.quota_tier
                """,
                (
                    route.route_id,
                    route.node,
                    route.harness,
                    route.account_id,
                    route.family,
                    route.model,
                    route.tier.value,
                    caps_json,
                    route.cost_mode.value,
                    route.source,
                    ts,
                    1 if route.usable else 0,
                    route.quota_tier.value,
                ),
            )

    def list_routes(self, *, only_usable: bool = True) -> list[RouteSpec]:
        sql = "SELECT * FROM discovered_routes"
        if only_usable:
            sql += " WHERE usable = 1"
        sql += " ORDER BY route_id ASC"
        with self.read_conn() as conn:
            rows = conn.execute(sql).fetchall()
        return [
            RouteSpec(
                node=row["node"],
                harness=row["harness"],
                account_id=row["account_id"],
                family=row["family"],
                model=row["model"],
                tier=ModelTier(row["tier"]),
                capabilities=tuple(json.loads(row["capabilities_json"])),
                cost_mode=CostMode(row["cost_mode"]),
                source=row["source"],
                usable=bool(row["usable"]),
                quota_tier=QuotaTier(row["quota_tier"]) if "quota_tier" in row.keys() and row["quota_tier"] in {"abundant", "standard", "scarce"} else QuotaTier.STANDARD,
            )
            for row in rows
        ]

    # ------------------------------------------------------------------
    # 2. Cooldowns (Route-level & Account-level)
    # ------------------------------------------------------------------
    def set_cooldown(
        self,
        scope_key: str,
        *,
        failure_class: str,
        reason: str,
        reset_at: str | None = None,
        cooldown_seconds: int = 300,
    ) -> str:
        assert_no_secret_literals(reason, context=f"cooldown reason for {scope_key}")
        now_dt = datetime.now(timezone.utc)
        effective_reset = reset_at or (now_dt + timedelta(seconds=cooldown_seconds)).isoformat(timespec="seconds")
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO cooldowns (scope_key, failure_class, reason, blocked_at, reset_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    failure_class = excluded.failure_class,
                    reason = excluded.reason,
                    blocked_at = excluded.blocked_at,
                    reset_at = excluded.reset_at
                """,
                (scope_key, failure_class, reason, now_dt.isoformat(timespec="seconds"), effective_reset),
            )
        return effective_reset

    def get_active_cooldown(self, scope_key: str, *, now_dt: datetime | None = None) -> dict[str, str] | None:
        ref = now_dt or datetime.now(timezone.utc)
        with self.read_conn() as conn:
            row = conn.execute("SELECT * FROM cooldowns WHERE scope_key = ?", (scope_key,)).fetchone()
        if not row:
            return None
        try:
            reset_dt = datetime.fromisoformat(row["reset_at"])
            if reset_dt.tzinfo is None:
                reset_dt = reset_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return dict(row)
        if reset_dt <= ref:
            return None
        return dict(row)

    def clear_cooldown(self, scope_key: str) -> None:
        with self.write_tx() as conn:
            conn.execute("DELETE FROM cooldowns WHERE scope_key = ?", (scope_key,))

    # ------------------------------------------------------------------
    # 3. Atomic Budget Reservation & Settlement (Fail-Closed)
    # ------------------------------------------------------------------
    def reserve_budget(
        self,
        *,
        account_id: str,
        task_id: str,
        stage_id: str,
        reserve_amount: float,
        daily_budget: float,
        currency: str = "USD",
        day_bucket: str | None = None,
    ) -> BudgetReservation | None:
        """Atomically admit and reserve spend under BEGIN IMMEDIATE.

        Returns a BudgetReservation if within daily_budget, or None if budget is exhausted.
        Raises StateStoreUnavailableError if the ledger cannot be read/written safely.
        """
        if reserve_amount < 0 or daily_budget < 0:
            raise ValueError("reserve_amount and daily_budget must be non-negative")
        bucket = day_bucket or local_day_bucket()
        ts = now_utc_iso()
        res_id = f"res_{uuid.uuid4().hex[:16]}"

        with self.write_tx() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(
                    SUM(
                        CASE
                            WHEN status = 'reserved' THEN reserved_amount
                            WHEN status = 'settled' THEN COALESCE(settled_amount, reserved_amount)
                            ELSE 0.0
                        END
                    ),
                    0.0
                ) AS committed
                FROM budget_ledger
                WHERE account_id = ? AND day_bucket = ?
                """,
                (account_id, bucket),
            ).fetchone()
            committed = float(row["committed"]) if row else 0.0
            if committed + reserve_amount > daily_budget + 1e-9:
                return None

            conn.execute(
                """
                INSERT INTO budget_ledger (
                    reservation_id, account_id, task_id, stage_id, day_bucket,
                    currency, reserved_amount, settled_amount, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 'reserved', ?, ?)
                """,
                (res_id, account_id, task_id, stage_id, bucket, currency, reserve_amount, ts, ts),
            )
        return BudgetReservation(
            reservation_id=res_id,
            account_id=account_id,
            task_id=task_id,
            stage_id=stage_id,
            day_bucket=bucket,
            currency=currency,
            reserved_amount=reserve_amount,
            settled_amount=None,
            status="reserved",
        )

    def settle_budget(self, reservation_id: str, settled_amount: float) -> None:
        if settled_amount < 0:
            raise ValueError("settled_amount must be non-negative")
        with self.write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE budget_ledger
                SET settled_amount = ?, status = 'settled', updated_at = ?
                WHERE reservation_id = ? AND status = 'reserved'
                """,
                (settled_amount, now_utc_iso(), reservation_id),
            )
            if cur.rowcount != 1:
                if conn.execute(
                    "SELECT 1 FROM budget_ledger WHERE reservation_id=? AND status='settled' AND settled_amount=?",
                    (reservation_id, settled_amount),
                ).fetchone():
                    return
                raise KeyError(f"Active reservation not found: {reservation_id!r}")

    def settle_interrupted(self, task_id: str) -> None:
        """Called only under exclusive worker ownership. Unknown charges stay fully counted."""
        with self.write_tx() as conn:
            conn.execute("""UPDATE budget_ledger SET settled_amount=reserved_amount,
                         status='settled', updated_at=? WHERE task_id=? AND status='reserved'""",
                         (now_utc_iso(), task_id))

    def release_budget(self, reservation_id: str) -> None:
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE budget_ledger
                SET settled_amount = 0.0, status = 'released', updated_at = ?
                WHERE reservation_id = ? AND status = 'reserved'
                """,
                (now_utc_iso(), reservation_id),
            )

    def get_daily_spend_summary(self, account_id: str, *, day_bucket: str | None = None) -> dict[str, float]:
        bucket = day_bucket or local_day_bucket()
        with self.read_conn() as conn:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN status = 'reserved' THEN reserved_amount ELSE 0.0 END), 0.0) AS reserved,
                    COALESCE(SUM(CASE WHEN status = 'settled' THEN COALESCE(settled_amount, 0.0) ELSE 0.0 END), 0.0) AS settled
                FROM budget_ledger
                WHERE account_id = ? AND day_bucket = ?
                """,
                (account_id, bucket),
            ).fetchone()
        reserved = float(row["reserved"]) if row else 0.0
        settled = float(row["settled"]) if row else 0.0
        return {"reserved": reserved, "settled": settled, "committed": reserved + settled}

    # ------------------------------------------------------------------
    # 4. Local Historical Scoreboard
    # ------------------------------------------------------------------
    def record_route_outcome(
        self,
        route_id: str,
        *,
        task_category: str = "general",
        outcome: str,  # "success" | "repair_needed" | "rate_limit"
        duration_ms: int = 0,
    ) -> None:
        if outcome not in {"success", "repair_needed", "rate_limit"}:
            raise ValueError(f"Unsupported outcome: {outcome!r}")
        ts = now_utc_iso()
        s_inc = 1 if outcome == "success" else 0
        r_inc = 1 if outcome == "repair_needed" else 0
        l_inc = 1 if outcome == "rate_limit" else 0
        with self.write_tx() as conn:
            existing = conn.execute(
                "SELECT * FROM route_scoreboard WHERE route_id = ? AND task_category = ?",
                (route_id, task_category),
            ).fetchone()
            if not existing:
                conn.execute(
                    """
                    INSERT INTO route_scoreboard (
                        route_id, task_category, success_count, repair_needed_count,
                        rate_limit_count, avg_duration_ms, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (route_id, task_category, s_inc, r_inc, l_inc, float(duration_ms), ts),
                )
            else:
                total_prev = (
                    int(existing["success_count"])
                    + int(existing["repair_needed_count"])
                    + int(existing["rate_limit_count"])
                )
                new_avg = ((float(existing["avg_duration_ms"]) * total_prev) + duration_ms) / (total_prev + 1)
                conn.execute(
                    """
                    UPDATE route_scoreboard
                    SET success_count = success_count + ?,
                        repair_needed_count = repair_needed_count + ?,
                        rate_limit_count = rate_limit_count + ?,
                        avg_duration_ms = ?,
                        updated_at = ?
                    WHERE route_id = ? AND task_category = ?
                    """,
                    (s_inc, r_inc, l_inc, new_avg, ts, route_id, task_category),
                )

    def get_smoothed_win_rate(self, route_id: str, *, task_category: str = "general") -> float:
        """Laplace-smoothed historical pass rate in (0, 1) without cold-start bias."""
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM route_scoreboard WHERE route_id = ? AND task_category = ?",
                (route_id, task_category),
            ).fetchone()
        if not row:
            return 0.5
        succ = int(row["success_count"])
        total = succ + int(row["repair_needed_count"]) + int(row["rate_limit_count"])
        return (succ + 1.0) / (total + 2.0)

    # ------------------------------------------------------------------
    # 5. Durable Tasks & Dual-Tone Events
    # ------------------------------------------------------------------
    def create_task(
        self,
        *,
        task_id: str,
        idempotency_key: str,
        title: str,
        goal: str,
        playbook_id: str,
        workspace_driver: str,
        source_path: str,
        plan_sha256: str,
        status: str = "queued",
    ) -> dict[str, Any]:
        assert_no_secret_literals(goal, context=f"task {task_id} goal")
        ts = now_utc_iso()
        with self.write_tx() as conn:
            existing = conn.execute(
                "SELECT * FROM tasks WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing:
                return dict(existing)
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, idempotency_key, title, goal, playbook_id, status,
                    workspace_driver, source_path, plan_sha256, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    idempotency_key,
                    title,
                    goal,
                    playbook_id,
                    status,
                    workspace_driver,
                    source_path,
                    plan_sha256,
                    ts,
                    ts,
                ),
            )
            created = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            return dict(created)

    def update_task(
        self,
        task_id: str,
        *,
        status: str | None = None,
        sandbox_path: str | None = None,
        branch_name: str | None = None,
        base_snapshot_ref: str | None = None,
        next_wakeup_at: str | None = None,
        deliverables_path: str | None = None,
        proof_path: str | None = None,
    ) -> None:
        updates: list[str] = ["updated_at = ?"]
        params: list[Any] = [now_utc_iso()]
        for col, val in (
            ("status", status),
            ("sandbox_path", sandbox_path),
            ("branch_name", branch_name),
            ("base_snapshot_ref", base_snapshot_ref),
            ("next_wakeup_at", next_wakeup_at),
            ("deliverables_path", deliverables_path),
            ("proof_path", proof_path),
        ):
            if val is not None:
                updates.append(f"{col} = ?")
                params.append(val)
        params.append(task_id)
        with self.write_tx() as conn:
            conn.execute(f"UPDATE tasks SET {', '.join(updates)} WHERE task_id = ?", params)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return dict(row) if row else None

    def list_due_waiting_tasks(self, *, now_iso_str: str | None = None) -> list[dict[str, Any]]:
        cutoff = now_iso_str or now_utc_iso()
        with self.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM tasks
                WHERE status = 'waiting_quota' AND next_wakeup_at IS NOT NULL AND next_wakeup_at <= ?
                ORDER BY next_wakeup_at ASC
                """,
                (cutoff,),
            ).fetchall()
        return [dict(r) for r in rows]

    def append_event(
        self,
        *,
        task_id: str,
        event_type: str,
        user_message: str,
        tech_detail: Mapping[str, Any] | None = None,
        stage_id: str | None = None,
    ) -> dict[str, Any]:
        assert_no_secret_literals(user_message, context=f"task {task_id} event user_message")
        detail_json = canonical_json(dict(tech_detail or {}))
        assert_no_secret_literals(detail_json, context=f"task {task_id} event tech_detail")
        ts = now_utc_iso()
        with self.write_tx() as conn:
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM task_events WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            seq = int(seq_row["next_seq"])
            conn.execute(
                """
                INSERT INTO task_events (task_id, seq, at, stage_id, event_type, user_message, tech_detail_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (task_id, seq, ts, stage_id, event_type, user_message, detail_json),
            )
        return {
            "schema_version": "1.0",
            "seq": seq,
            "task_id": task_id,
            "stage_id": stage_id,
            "at": ts,
            "event_type": event_type,
            "user_message": user_message,
            "tech_detail": dict(tech_detail or {}),
        }

    def list_events(self, task_id: str, *, after_seq: int = 0) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM task_events WHERE task_id = ? AND seq > ? ORDER BY seq ASC",
                (task_id, after_seq),
            ).fetchall()
        return [
            {
                "schema_version": "1.0",
                "seq": int(r["seq"]),
                "task_id": r["task_id"],
                "stage_id": r["stage_id"],
                "at": r["at"],
                "event_type": r["event_type"],
                "user_message": r["user_message"],
                "tech_detail": json.loads(r["tech_detail_json"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # 6. Durable Card Chat Notification Ledger (Iframe Remount Recovery)
    # ------------------------------------------------------------------
    @staticmethod
    def _decode_chat_notification_row(row: sqlite3.Row) -> dict[str, Any]:
        try:
            acked = json.loads(row["acked_keys_json"])
            if not isinstance(acked, list):
                acked = []
        except (TypeError, ValueError):
            acked = []
        try:
            outbox = json.loads(row["outbox_json"])
            if not isinstance(outbox, list):
                outbox = []
        except (TypeError, ValueError):
            outbox = []
        return {
            "task_id": str(row["task_id"]),
            "plan_id": str(row["plan_id"]) if row["plan_id"] else None,
            "notify_pending": bool(row["notify_pending"]),
            "acked_keys": [str(k) for k in acked if isinstance(k, str) and k],
            "outbox": [
                [str(item[0]), str(item[1]), str(item[2])]
                for item in outbox
                if isinstance(item, list) and len(item) == 3 and all(isinstance(v, str) for v in item)
            ],
            "terminal_acked_status": str(row["terminal_acked_status"]) if row["terminal_acked_status"] else None,
            "updated_at": str(row["updated_at"]),
        }

    def get_chat_notification(self, task_id: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM task_chat_notifications WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return self._decode_chat_notification_row(row) if row else None

    def register_chat_notification(
        self,
        task_id: str,
        *,
        plan_id: str | None = None,
        notify_pending: bool = True,
    ) -> dict[str, Any]:
        ts = now_utc_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO task_chat_notifications (
                    task_id, plan_id, notify_pending, acked_keys_json, outbox_json, terminal_acked_status, updated_at
                ) VALUES (?, ?, ?, '[]', '[]', NULL, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    plan_id = COALESCE(task_chat_notifications.plan_id, excluded.plan_id),
                    updated_at = excluded.updated_at
                """,
                (task_id, plan_id, 1 if notify_pending else 0, ts),
            )
            row = conn.execute(
                "SELECT * FROM task_chat_notifications WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return self._decode_chat_notification_row(row)

    def update_chat_notification(
        self,
        task_id: str,
        *,
        plan_id: str | None = None,
        ack_keys: list[str] | tuple[str, ...] = (),
        add_outbox: list[list[str]] | tuple[tuple[str, str, str], ...] = (),
        remove_outbox_keys: list[str] | tuple[str, ...] = (),
        ack_terminal: str | None = None,
    ) -> dict[str, Any]:
        from ..security import sanitize_text

        ts = now_utc_iso()
        with self.write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM task_chat_notifications WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if not row:
                current = {
                    "plan_id": plan_id,
                    "notify_pending": True,
                    "acked_keys": [],
                    "outbox": [],
                    "terminal_acked_status": None,
                }
            else:
                current = self._decode_chat_notification_row(row)
                if not current["plan_id"] and plan_id:
                    current["plan_id"] = plan_id

            merged_acked = list(
                dict.fromkeys(
                    [*current["acked_keys"], *(str(k) for k in ack_keys if isinstance(k, str) and k.strip())]
                )
            )[-100:]
            acked_set = set(merged_acked)
            remove_set = {str(k) for k in remove_outbox_keys if isinstance(k, str) and k.strip()}

            outbox_by_key: dict[str, list[str]] = {}
            for item in current["outbox"]:
                if len(item) == 3 and item[1] not in acked_set and item[1] not in remove_set:
                    outbox_by_key[item[1]] = item
            for item in add_outbox:
                if isinstance(item, (list, tuple)) and len(item) == 3:
                    owner_val, key_val, text_val = str(item[0]), str(item[1]), sanitize_text(str(item[2]))[:1200]
                    if key_val and key_val not in acked_set and key_val not in remove_set:
                        outbox_by_key[key_val] = [owner_val, key_val, text_val]
            merged_outbox = list(outbox_by_key.values())[-50:]

            terminal_acked = current["terminal_acked_status"]
            pending = bool(current["notify_pending"])
            if isinstance(ack_terminal, str) and ack_terminal.strip():
                terminal_acked = sanitize_text(ack_terminal.strip())[:80]
                if not terminal_acked.startswith("failed:"):
                    pending = False

            conn.execute(
                """
                INSERT INTO task_chat_notifications (
                    task_id, plan_id, notify_pending, acked_keys_json, outbox_json, terminal_acked_status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    plan_id = COALESCE(task_chat_notifications.plan_id, excluded.plan_id),
                    notify_pending = excluded.notify_pending,
                    acked_keys_json = excluded.acked_keys_json,
                    outbox_json = excluded.outbox_json,
                    terminal_acked_status = excluded.terminal_acked_status,
                    updated_at = excluded.updated_at
                """,
                (
                    task_id,
                    current["plan_id"],
                    1 if pending else 0,
                    canonical_json(merged_acked),
                    canonical_json(merged_outbox),
                    terminal_acked,
                    ts,
                ),
            )
            saved = conn.execute(
                "SELECT * FROM task_chat_notifications WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return self._decode_chat_notification_row(saved)
