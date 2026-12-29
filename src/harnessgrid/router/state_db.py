"""SQLite WAL state, cooldown, scoreboard, task, and fail-closed budget ledger."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
import weakref
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

from ..contracts import BudgetReservation, CostMode, ModelTier, PoolLease, QuotaTier, RouteSpec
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
    quota_tier TEXT NOT NULL DEFAULT 'standard',
    quota_pool_id TEXT NOT NULL DEFAULT '',
    quota_source TEXT NOT NULL DEFAULT 'static_rule',
    quota_freshness TEXT NOT NULL DEFAULT 'unknown',
    remaining_fraction REAL,
    quota_observed_at TEXT,
    quota_reset_at TEXT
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

CREATE TABLE IF NOT EXISTS quota_pool_states (
    quota_pool_id TEXT PRIMARY KEY,
    hysteresis_state TEXT NOT NULL DEFAULT 'normal',
    remaining_fraction REAL,
    observed_at TEXT,
    reset_at TEXT,
    exhausted INTEGER NOT NULL DEFAULT 0,
    quota_source TEXT NOT NULL DEFAULT 'static_rule',
    degrade_reason TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pool_leases (
    lease_id TEXT PRIMARY KEY,
    quota_pool_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    stage_id TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'released', 'expired'))
);
CREATE INDEX IF NOT EXISTS idx_pool_leases_active
    ON pool_leases (quota_pool_id, status, expires_at);

CREATE TABLE IF NOT EXISTS decision_records (
    record_id TEXT PRIMARY KEY,
    plan_id TEXT,
    task_id TEXT,
    plan_revision INTEGER NOT NULL DEFAULT 1,
    rule_version TEXT NOT NULL,
    goal_digest TEXT NOT NULL,
    record_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decision_records_plan
    ON decision_records (plan_id, plan_revision);
CREATE INDEX IF NOT EXISTS idx_decision_records_task
    ON decision_records (task_id);

CREATE TABLE IF NOT EXISTS plan_confirmations (
    plan_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    plan_revision INTEGER NOT NULL,
    goal_digest TEXT NOT NULL,
    config_digest TEXT NOT NULL,
    selection_sha256 TEXT NOT NULL,
    result_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS seat_capability_evaluations (
    model_version TEXT NOT NULL,
    harness TEXT NOT NULL,
    task_category TEXT NOT NULL,
    seat_role TEXT NOT NULL CHECK (seat_role IN ('analyst', 'adjudicator')),
    sample_count INTEGER NOT NULL DEFAULT 0,
    last_evaluated_at TEXT,
    mean_score REAL,
    score_lower REAL,
    score_upper REAL,
    subscores_json TEXT NOT NULL DEFAULT '{}',
    critical_errors INTEGER NOT NULL DEFAULT 0,
    evidence_source TEXT NOT NULL DEFAULT 'blind_eval',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (model_version, harness, task_category, seat_role)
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
        self._scope = threading.local()
        self._decisions_dir: Path | None = None
        self._initialize()
        self._ledger_identity = self.db_path.stat()
        self._plan_lock = threading.Lock()
        self._plan_conn: sqlite3.Connection | None = None
        self._plan_cleanup: weakref.finalize | None = None

    def _connect(self) -> sqlite3.Connection:
        conn = None
        try:
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=15.0,
                isolation_level=None,  # Explicit transaction control
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 15000;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA foreign_keys = ON;")
            return conn
        except (sqlite3.Error, OSError) as exc:
            if conn is not None:
                conn.close()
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
            migrations = (
                ("quota_tier", "ALTER TABLE discovered_routes ADD COLUMN quota_tier TEXT NOT NULL DEFAULT 'standard';"),
                ("quota_pool_id", "ALTER TABLE discovered_routes ADD COLUMN quota_pool_id TEXT NOT NULL DEFAULT '';"),
                ("quota_source", "ALTER TABLE discovered_routes ADD COLUMN quota_source TEXT NOT NULL DEFAULT 'static_rule';"),
                ("quota_freshness", "ALTER TABLE discovered_routes ADD COLUMN quota_freshness TEXT NOT NULL DEFAULT 'unknown';"),
                ("remaining_fraction", "ALTER TABLE discovered_routes ADD COLUMN remaining_fraction REAL;"),
                ("quota_observed_at", "ALTER TABLE discovered_routes ADD COLUMN quota_observed_at TEXT;"),
                ("quota_reset_at", "ALTER TABLE discovered_routes ADD COLUMN quota_reset_at TEXT;"),
            )
            for col_name, alter_sql in migrations:
                if col_name not in cols:
                    conn.execute(alter_sql)
            if "windows_json" not in {r[1] for r in conn.execute("PRAGMA table_info(quota_pool_states)")}:
                conn.execute("ALTER TABLE quota_pool_states ADD COLUMN windows_json TEXT NOT NULL DEFAULT '[]'")
            ensure_secure_file(self.db_path, mode=0o600)
        except (sqlite3.Error, OSError) as exc:
            raise StateStoreUnavailableError(f"State ledger corrupted or unusable ({self.db_path}): {exc}") from exc
        finally:
            conn.close()

    @contextmanager
    def planning_session(self) -> Iterator[None]:
        """Reuse one idle handle across previews without sharing a transaction or snapshot.

        Closing the last SQLite handle checkpoints the WAL. Avoid that synchronous
        work on every preview. Concurrent callers never wait for the idle slot.
        """
        if getattr(self._scope, "conn", None) is not None:
            yield
            return
        try:
            if not os.path.samestat(self.db_path.stat(), self._ledger_identity):
                raise StateStoreUnavailableError("State ledger replaced during planning")
        except OSError as exc:
            raise StateStoreUnavailableError("State ledger unavailable during planning") from exc
        owns_slot = self._plan_lock.acquire(blocking=False)
        try:
            if owns_slot and self._plan_conn is None:
                self._plan_conn = self._connect()
                self._plan_cleanup = weakref.finalize(self, self._plan_conn.close)
            conn = self._plan_conn if owns_slot else self._connect()
            self._scope.conn = conn
            try:
                yield
            except BaseException:
                if owns_slot:
                    self._discard_plan_connection()
                raise
            finally:
                del self._scope.conn
                if not owns_slot:
                    conn.close()
                elif self._plan_conn is not None and conn.in_transaction:
                    self._discard_plan_connection()
        finally:
            if owns_slot:
                self._plan_lock.release()

    def _discard_plan_connection(self) -> None:
        if self._plan_cleanup is not None:
            self._plan_cleanup()
            self._plan_cleanup = None
            self._plan_conn = None

    def close(self) -> None:
        """Release the idle planning handle; subsequent calls may open a new one."""
        with self._plan_lock:
            self._discard_plan_connection()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        shared = getattr(self._scope, "conn", None)
        conn = shared or self._connect()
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
            if shared is None:
                conn.close()

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        shared = getattr(self._scope, "conn", None)
        conn = shared or self._connect()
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
            if shared is None:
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
    def upsert_routes_batch(self, routes: list[RouteSpec] | tuple[RouteSpec, ...]) -> None:
        """Batch-upsert routes in a single SQLite transaction for <10ms planning performance."""
        if not routes:
            return
        ts = now_utc_iso()
        rows = [
            (
                r.route_id,
                r.node,
                r.harness,
                r.account_id,
                r.family,
                r.model,
                r.tier.value,
                canonical_json(list(r.capabilities)),
                r.cost_mode.value,
                r.source,
                ts,
                1 if r.usable else 0,
                r.quota_tier.value,
                r.quota_pool_id,
                r.quota_source,
                r.quota_freshness,
                r.remaining_fraction,
                r.quota_observed_at,
                r.quota_reset_at,
            )
            for r in routes
        ]
        with self.write_tx() as conn:
            conn.executemany(
                """
                INSERT INTO discovered_routes (
                    route_id, node, harness, account_id, family, model,
                    tier, capabilities_json, cost_mode, source, last_seen_at, usable,
                    quota_tier, quota_pool_id, quota_source, quota_freshness,
                    remaining_fraction, quota_observed_at, quota_reset_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(route_id) DO UPDATE SET
                    family = excluded.family,
                    tier = excluded.tier,
                    capabilities_json = excluded.capabilities_json,
                    cost_mode = excluded.cost_mode,
                    source = excluded.source,
                    last_seen_at = excluded.last_seen_at,
                    usable = excluded.usable,
                    quota_tier = excluded.quota_tier,
                    quota_pool_id = excluded.quota_pool_id,
                    quota_source = excluded.quota_source,
                    quota_freshness = excluded.quota_freshness,
                    remaining_fraction = excluded.remaining_fraction,
                    quota_observed_at = excluded.quota_observed_at,
                    quota_reset_at = excluded.quota_reset_at
                """,
                rows,
            )

    def upsert_route(self, route: RouteSpec) -> None:
        self.upsert_routes_batch([route])

    def list_routes(self, *, only_usable: bool = True) -> list[RouteSpec]:
        sql = "SELECT * FROM discovered_routes"
        if only_usable:
            sql += " WHERE usable = 1"
        sql += " ORDER BY route_id ASC"
        with self.read_conn() as conn:
            rows = conn.execute(sql).fetchall()
        out: list[RouteSpec] = []
        for row in rows:
            keys = set(row.keys())
            q_tier_raw = row["quota_tier"] if "quota_tier" in keys else "standard"
            q_tier = QuotaTier(q_tier_raw) if q_tier_raw in {"abundant", "standard", "scarce"} else QuotaTier.STANDARD
            out.append(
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
                    quota_tier=q_tier,
                    quota_pool_id=str(row["quota_pool_id"]) if "quota_pool_id" in keys and row["quota_pool_id"] else "",
                    quota_source=str(row["quota_source"]) if "quota_source" in keys and row["quota_source"] else "static_rule",
                    quota_freshness=str(row["quota_freshness"]) if "quota_freshness" in keys and row["quota_freshness"] else "unknown",
                    remaining_fraction=float(row["remaining_fraction"]) if "remaining_fraction" in keys and row["remaining_fraction"] is not None else None,
                    quota_observed_at=str(row["quota_observed_at"]) if "quota_observed_at" in keys and row["quota_observed_at"] else None,
                    quota_reset_at=str(row["quota_reset_at"]) if "quota_reset_at" in keys and row["quota_reset_at"] else None,
                )
            )
        return out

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
            if val is not None or (col == "next_wakeup_at" and status is not None):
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
                WHERE status = 'waiting_quota' AND julianday(next_wakeup_at) <= julianday(?)
                ORDER BY julianday(next_wakeup_at) ASC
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

    # ------------------------------------------------------------------
    # 7. Quota Pool Hysteresis States (P0-2 / P1-2)
    # ------------------------------------------------------------------
    def get_routing_snapshot(
        self,
        *,
        now_dt: datetime | None = None,
        task_category: str = "general",
        only_usable: bool = True,
    ) -> dict[str, Any]:
        """Single-connection snapshot of routes, active cooldowns, pool states, win rates & daily spend.

        Preserves PRAGMA quick_check(1) fail-closed safety while avoiding N+1 SQLite opens during planning.
        """
        ref = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
        bucket = local_day_bucket()
        with self.read_conn() as conn:
            sql = "SELECT * FROM discovered_routes"
            if only_usable:
                sql += " WHERE usable = 1"
            sql += " ORDER BY route_id ASC"
            route_rows = conn.execute(sql).fetchall()
            cd_rows = conn.execute("SELECT * FROM cooldowns").fetchall()
            ps_rows = conn.execute("SELECT * FROM quota_pool_states").fetchall()
            sb_rows = conn.execute(
                "SELECT route_id, success_count, repair_needed_count, rate_limit_count, avg_duration_ms "
                "FROM route_scoreboard WHERE task_category = ?",
                (task_category,),
            ).fetchall()
            lease_rows = conn.execute(
                "SELECT quota_pool_id, COUNT(*) AS cnt FROM pool_leases "
                "WHERE status = 'active' AND expires_at > ? GROUP BY quota_pool_id",
                (ref.isoformat(timespec="seconds"),),
            ).fetchall()
            eval_rows = conn.execute("SELECT * FROM seat_capability_evaluations").fetchall()
            spend_rows = conn.execute(
                """
                SELECT account_id,
                    COALESCE(SUM(CASE WHEN status = 'reserved' THEN reserved_amount ELSE 0.0 END), 0.0) AS reserved,
                    COALESCE(SUM(CASE WHEN status = 'settled' THEN COALESCE(settled_amount, 0.0) ELSE 0.0 END), 0.0) AS settled
                FROM budget_ledger
                WHERE day_bucket = ?
                GROUP BY account_id
                """,
                (bucket,),
            ).fetchall()

        routes: list[RouteSpec] = []
        for row in route_rows:
            keys = set(row.keys())
            q_tier_raw = row["quota_tier"] if "quota_tier" in keys else "standard"
            q_tier = QuotaTier(q_tier_raw) if q_tier_raw in {"abundant", "standard", "scarce"} else QuotaTier.STANDARD
            routes.append(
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
                    quota_tier=q_tier,
                    quota_pool_id=str(row["quota_pool_id"]) if "quota_pool_id" in keys and row["quota_pool_id"] else "",
                    quota_source=str(row["quota_source"]) if "quota_source" in keys and row["quota_source"] else "static_rule",
                    quota_freshness=str(row["quota_freshness"]) if "quota_freshness" in keys and row["quota_freshness"] else "unknown",
                    remaining_fraction=float(row["remaining_fraction"]) if "remaining_fraction" in keys and row["remaining_fraction"] is not None else None,
                    quota_observed_at=str(row["quota_observed_at"]) if "quota_observed_at" in keys and row["quota_observed_at"] else None,
                    quota_reset_at=str(row["quota_reset_at"]) if "quota_reset_at" in keys and row["quota_reset_at"] else None,
                )
            )

        cooldowns: dict[str, dict[str, str]] = {}
        for row in cd_rows:
            try:
                reset_dt = datetime.fromisoformat(row["reset_at"])
                if reset_dt.tzinfo is None:
                    reset_dt = reset_dt.replace(tzinfo=timezone.utc)
                if reset_dt <= ref:
                    continue
            except ValueError:
                pass
            cooldowns[str(row["scope_key"])] = dict(row)

        pool_states: dict[str, dict[str, Any]] = {}
        for row in ps_rows:
            d = dict(row)
            d["exhausted"] = bool(d.get("exhausted"))
            pool_states[str(d["quota_pool_id"])] = d

        win_rates: dict[str, float] = {}
        scoreboard_stats: dict[str, dict[str, Any]] = {}
        for row in sb_rows:
            succ = int(row["success_count"])
            rep = int(row["repair_needed_count"])
            rl = int(row["rate_limit_count"])
            total = succ + rep + rl
            rid = str(row["route_id"])
            win_rates[rid] = (succ + 1.0) / (total + 2.0)
            scoreboard_stats[rid] = {
                "success_count": succ,
                "repair_needed_count": rep,
                "rate_limit_count": rl,
                "total_runs": total,
                "avg_duration_ms": float(row["avg_duration_ms"] or 0.0),
                "win_rate": win_rates[rid],
            }

        active_pool_leases: dict[str, int] = {
            str(r["quota_pool_id"]): int(r["cnt"]) for r in lease_rows
        }

        seat_evaluations: dict[str, dict[str, Any]] = {}
        for row in eval_rows:
            d = dict(row)
            try:
                d["subscores"] = json.loads(d.pop("subscores_json", "{}") or "{}")
            except ValueError:
                d["subscores"] = {}
            key = f"{d['model_version']}|{d['harness']}|{d['task_category']}|{d['seat_role']}"
            seat_evaluations[key] = d

        daily_spend: dict[str, dict[str, float]] = {}
        for row in spend_rows:
            res = float(row["reserved"])
            set_amt = float(row["settled"])
            daily_spend[str(row["account_id"])] = {"reserved": res, "settled": set_amt, "committed": res + set_amt}

        return {
            "routes": routes,
            "cooldowns": cooldowns,
            "pool_states": pool_states,
            "win_rates": win_rates,
            "scoreboard_stats": scoreboard_stats,
            "active_pool_leases": active_pool_leases,
            "seat_evaluations": seat_evaluations,
            "daily_spend": daily_spend,
        }

    def sync_routes_and_pools_batch(
        self,
        *,
        routes: list[RouteSpec] | tuple[RouteSpec, ...],
        pool_state_rows: list[tuple[Any, ...]] = (),
        pool_cooldown_rows: list[tuple[Any, ...]] = (),
        clear_cooldown_keys: list[str] | tuple[str, ...] = (),
    ) -> None:
        """Persist discovered routes, pool hysteresis states, and exhausted pool cooldowns in ONE transaction."""
        ts = now_utc_iso()
        with self.write_tx() as conn:
            if routes:
                conn.executemany(
                    """
                    INSERT INTO discovered_routes (
                        route_id, node, harness, account_id, family, model,
                        tier, capabilities_json, cost_mode, source, last_seen_at, usable,
                        quota_tier, quota_pool_id, quota_source, quota_freshness,
                        remaining_fraction, quota_observed_at, quota_reset_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(route_id) DO UPDATE SET
                        family = excluded.family,
                        tier = excluded.tier,
                        capabilities_json = excluded.capabilities_json,
                        cost_mode = excluded.cost_mode,
                        source = excluded.source,
                        last_seen_at = excluded.last_seen_at,
                        usable = excluded.usable,
                        quota_tier = excluded.quota_tier,
                        quota_pool_id = excluded.quota_pool_id,
                        quota_source = excluded.quota_source,
                        quota_freshness = excluded.quota_freshness,
                        remaining_fraction = excluded.remaining_fraction,
                        quota_observed_at = excluded.quota_observed_at,
                        quota_reset_at = excluded.quota_reset_at
                    """,
                    [
                        (
                            r.route_id,
                            r.node,
                            r.harness,
                            r.account_id,
                            r.family,
                            r.model,
                            r.tier.value,
                            canonical_json(list(r.capabilities)),
                            r.cost_mode.value,
                            r.source,
                            ts,
                            1 if r.usable else 0,
                            r.quota_tier.value,
                            r.quota_pool_id,
                            r.quota_source,
                            r.quota_freshness,
                            r.remaining_fraction,
                            r.quota_observed_at,
                            r.quota_reset_at,
                        )
                        for r in routes
                    ],
                )
            if pool_state_rows:
                conn.executemany(
                    """
                    INSERT INTO quota_pool_states (
                        quota_pool_id, hysteresis_state, remaining_fraction, observed_at,
                        reset_at, exhausted, quota_source, degrade_reason, updated_at, windows_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(quota_pool_id) DO UPDATE SET
                        windows_json = excluded.windows_json,
                        hysteresis_state = excluded.hysteresis_state,
                        remaining_fraction = excluded.remaining_fraction,
                        observed_at = excluded.observed_at,
                        reset_at = excluded.reset_at,
                        exhausted = excluded.exhausted,
                        quota_source = excluded.quota_source,
                        degrade_reason = excluded.degrade_reason,
                        updated_at = excluded.updated_at
                    """,
                    [row if len(row) == 10 else (*row, "[]") for row in pool_state_rows],
                )
            if pool_cooldown_rows:
                conn.executemany(
                    """
                    INSERT INTO cooldowns (scope_key, failure_class, reason, blocked_at, reset_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(scope_key) DO UPDATE SET
                        failure_class = excluded.failure_class,
                        reason = excluded.reason,
                        blocked_at = excluded.blocked_at,
                        reset_at = excluded.reset_at
                    """,
                    pool_cooldown_rows,
                )
            if clear_cooldown_keys:
                conn.executemany(
                    "DELETE FROM cooldowns WHERE scope_key = ?",
                    [(key,) for key in clear_cooldown_keys],
                )

    def get_quota_pool_state(self, quota_pool_id: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM quota_pool_states WHERE quota_pool_id = ?",
                (quota_pool_id,),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["exhausted"] = bool(d.get("exhausted"))
        return d

    def list_quota_pool_states(self) -> dict[str, dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute("SELECT * FROM quota_pool_states ORDER BY quota_pool_id ASC").fetchall()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            d = dict(row)
            d["exhausted"] = bool(d.get("exhausted"))
            out[str(d["quota_pool_id"])] = d
        return out

    def upsert_quota_pool_state(
        self,
        *,
        quota_pool_id: str,
        hysteresis_state: str,
        remaining_fraction: float | None = None,
        observed_at: str | None = None,
        reset_at: str | None = None,
        exhausted: bool = False,
        quota_source: str = "static_rule",
        degrade_reason: str | None = None,
    ) -> dict[str, Any]:
        ts = now_utc_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO quota_pool_states (
                    quota_pool_id, hysteresis_state, remaining_fraction, observed_at,
                    reset_at, exhausted, quota_source, degrade_reason, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(quota_pool_id) DO UPDATE SET
                    hysteresis_state = excluded.hysteresis_state,
                    remaining_fraction = excluded.remaining_fraction,
                    observed_at = excluded.observed_at,
                    reset_at = excluded.reset_at,
                    exhausted = excluded.exhausted,
                    quota_source = excluded.quota_source,
                    degrade_reason = excluded.degrade_reason,
                    updated_at = excluded.updated_at
                """,
                (
                    quota_pool_id,
                    hysteresis_state,
                    remaining_fraction,
                    observed_at,
                    reset_at,
                    1 if exhausted else 0,
                    quota_source,
                    degrade_reason,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM quota_pool_states WHERE quota_pool_id = ?",
                (quota_pool_id,),
            ).fetchone()
        d = dict(row)
        d["exhausted"] = bool(d.get("exhausted"))
        return d

    # ------------------------------------------------------------------
    # 8. Shared Quota Pool Atomic Concurrency Leases (P1-7)
    # ------------------------------------------------------------------
    def acquire_pool_lease(
        self,
        *,
        quota_pool_id: str,
        task_id: str,
        stage_id: str,
        max_concurrency: int,
        ttl_seconds: int = 600,
        now_dt: datetime | None = None,
    ) -> PoolLease | None:
        """Atomically reclaim expired leases and reserve a shared pool concurrency slot."""
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        ref = now_dt or datetime.now(timezone.utc)
        now_iso = ref.isoformat(timespec="seconds")
        exp_iso = (ref + timedelta(seconds=max(1, int(ttl_seconds)))).isoformat(timespec="seconds")
        lease_id = f"lse_{uuid.uuid4().hex[:16]}"
        with self.write_tx() as conn:
            # Reclaim expired leases first
            conn.execute(
                """
                UPDATE pool_leases
                SET status = 'expired'
                WHERE quota_pool_id = ? AND status = 'active' AND expires_at <= ?
                """,
                (quota_pool_id, now_iso),
            )
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM pool_leases
                WHERE quota_pool_id = ? AND status = 'active' AND expires_at > ?
                """,
                (quota_pool_id, now_iso),
            ).fetchone()
            active = int(row["cnt"]) if row else 0
            if active >= max_concurrency:
                return None
            conn.execute(
                """
                INSERT INTO pool_leases (
                    lease_id, quota_pool_id, task_id, stage_id, acquired_at, expires_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, 'active')
                """,
                (lease_id, quota_pool_id, task_id, stage_id, now_iso, exp_iso),
            )
        return PoolLease(
            lease_id=lease_id,
            quota_pool_id=quota_pool_id,
            task_id=task_id,
            stage_id=stage_id,
            acquired_at=now_iso,
            expires_at=exp_iso,
            status="active",
        )

    def release_pool_lease(self, lease_id: str) -> bool:
        """Idempotently release a pool lease; releasing an already released/expired lease succeeds."""
        with self.write_tx() as conn:
            conn.execute(
                "UPDATE pool_leases SET status = 'released' WHERE lease_id = ? AND status = 'active'",
                (lease_id,),
            )
            row = conn.execute("SELECT 1 FROM pool_leases WHERE lease_id = ?", (lease_id,)).fetchone()
        return row is not None

    def reclaim_expired_pool_leases(self, *, now_dt: datetime | None = None) -> int:
        ref = now_dt or datetime.now(timezone.utc)
        now_iso = ref.isoformat(timespec="seconds")
        with self.write_tx() as conn:
            cur = conn.execute(
                "UPDATE pool_leases SET status = 'expired' WHERE status = 'active' AND expires_at <= ?",
                (now_iso,),
            )
            return int(cur.rowcount)

    def count_active_pool_leases(self, quota_pool_id: str, *, now_dt: datetime | None = None) -> int:
        ref = now_dt or datetime.now(timezone.utc)
        now_iso = ref.isoformat(timespec="seconds")
        with self.read_conn() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM pool_leases
                WHERE quota_pool_id = ? AND status = 'active' AND expires_at > ?
                """,
                (quota_pool_id, now_iso),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    # ------------------------------------------------------------------
    # 9. Minimal Decision Records (P0-5 / P1-6 Offline Replay)
    # ------------------------------------------------------------------
    def save_decision_record(self, record: Mapping[str, Any]) -> dict[str, Any]:
        from ..security import sanitize_mapping

        sanitized = sanitize_mapping(dict(record))
        rec_id = str(sanitized.get("record_id") or f"dec_{uuid.uuid4().hex[:12]}")
        sanitized["record_id"] = rec_id
        ts = now_utc_iso()
        sanitized.setdefault("created_at", ts)
        sanitized["updated_at"] = ts

        # Keep bulky audit details out of the pages scanned by SQLite quick_check.
        replay_snap = sanitized.get("replay_snapshot")
        db_record = dict(sanitized)
        if replay_snap is not None:
            from ..security import atomic_write_text
            audit = {k: db_record.pop(k) for k in list(db_record)
                     if k == "stage_decisions" or k.startswith("council_")}
            snap_encoded = canonical_json({"snapshot": replay_snap, "audit": audit})
            db_record["snapshot_format"] = 2
            assert_no_secret_literals(snap_encoded, context=f"decision_snapshot:{rec_id}")
            if self._decisions_dir is None or not self._decisions_dir.is_dir():
                self._decisions_dir = ensure_secure_dir(self.state_dir / "decisions", mode=0o700)
            snap_path = self._decisions_dir / f"{rec_id}.snapshot.json"
            atomic_write_text(snap_path, snap_encoded, check_secrets=False)
            db_record.pop("replay_snapshot", None)
            db_record["replay_snapshot_ref"] = snap_path.name

        encoded = canonical_json(db_record)
        assert_no_secret_literals(encoded, context=f"decision_record:{rec_id}")
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO decision_records (
                    record_id, plan_id, task_id, plan_revision, rule_version,
                    goal_digest, record_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(record_id) DO UPDATE SET
                    task_id = COALESCE(excluded.task_id, decision_records.task_id),
                    plan_revision = excluded.plan_revision,
                    record_json = excluded.record_json,
                    updated_at = excluded.updated_at
                """,
                (
                    rec_id,
                    sanitized.get("plan_id"),
                    sanitized.get("task_id"),
                    int(sanitized.get("plan_revision", 1)),
                    str(sanitized.get("rule_version", "v1")),
                    str(sanitized.get("goal_digest", "")),
                    encoded,
                    str(sanitized["created_at"]),
                    ts,
                ),
            )
        return sanitized

    def _hydrate_decision_record(self, raw_json: str) -> dict[str, Any]:
        rec = json.loads(raw_json)
        ref = rec.get("replay_snapshot_ref")
        if ref and "replay_snapshot" not in rec:
            snap_path = self.state_dir / "decisions" / str(ref)
            if rec.get("snapshot_format") == 2:
                try:
                    data = json.loads(snap_path.read_text(encoding="utf-8"))
                    audit = data["audit"]
                    if not isinstance(audit, dict) or not isinstance(data["snapshot"], dict) or any(
                        k != "stage_decisions" and not k.startswith("council_") for k in audit
                    ):
                        raise ValueError("invalid audit")
                    rec.update(audit)
                    rec["replay_snapshot"] = data["snapshot"]
                    rec.pop("snapshot_format")
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    raise StateStoreUnavailableError("Invalid decision snapshot") from exc
            elif snap_path.is_file():
                try:
                    rec["replay_snapshot"] = json.loads(snap_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass
        return rec

    def get_decision_record(self, record_id: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT record_json FROM decision_records WHERE record_id = ?",
                (record_id,),
            ).fetchone()
        return self._hydrate_decision_record(row["record_json"]) if row else None

    def get_latest_decision_record_for_plan(self, plan_id: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute(
                """
                SELECT record_json FROM decision_records
                WHERE plan_id = ?
                ORDER BY plan_revision DESC, created_at DESC
                LIMIT 1
                """,
                (plan_id,),
            ).fetchone()
        return self._hydrate_decision_record(row["record_json"]) if row else None

    def get_latest_decision_record_for_task(self, task_id: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute(
                """
                SELECT record_json FROM decision_records
                WHERE task_id = ?
                ORDER BY plan_revision DESC, created_at DESC
                LIMIT 1
                """,
                (task_id,),
            ).fetchone()
        return self._hydrate_decision_record(row["record_json"]) if row else None

    def list_decision_records(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute(
                "SELECT record_json FROM decision_records ORDER BY created_at DESC LIMIT ?",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        return [self._hydrate_decision_record(r["record_json"]) for r in rows]

    def update_decision_record_execution(
        self,
        *,
        plan_id: str | None = None,
        task_id: str | None = None,
        user_overrides: Mapping[str, Any] | None = None,
        runtime_failover: Mapping[str, Any] | None = None,
        outcome: str | None = None,
    ) -> dict[str, Any] | None:
        rec = (
            self.get_latest_decision_record_for_task(task_id)
            if task_id
            else (self.get_latest_decision_record_for_plan(plan_id) if plan_id else None)
        )
        if rec is None and plan_id:
            rec = self.get_latest_decision_record_for_plan(plan_id)
        if rec is None:
            return None
        if task_id:
            rec["task_id"] = task_id
        if user_overrides is not None:
            rec["user_overrides"] = dict(user_overrides)
        if runtime_failover is not None:
            existing = list(rec.get("runtime_failovers") or [])
            existing.append(dict(runtime_failover))
            rec["runtime_failovers"] = existing[-50:]
        if outcome is not None:
            rec["execution_outcome"] = outcome
        return self.save_decision_record(rec)

    # ------------------------------------------------------------------
    # 10. Durable Plan Confirmations (Idempotency & Concurrency Guard)
    # ------------------------------------------------------------------
    def get_plan_confirmation(self, plan_id: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM plan_confirmations WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["result"] = json.loads(d["result_json"]) if d.get("result_json") else None
        return d

    def reserve_plan_confirmation(
        self,
        *,
        plan_id: str,
        task_id: str,
        plan_revision: int,
        goal_digest: str,
        config_digest: str,
        selection_sha256: str,
    ) -> tuple[str, dict[str, Any]]:
        """Atomically record a plan confirmation.

        Returns ("created", row), ("replayed", existing_row), or ("conflict", existing_row).
        """
        ts = now_utc_iso()
        with self.write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM plan_confirmations WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            if row:
                d = dict(row)
                d["result"] = json.loads(d["result_json"]) if d.get("result_json") else None
                if (
                    int(d["plan_revision"]) == int(plan_revision)
                    and str(d["goal_digest"]) == str(goal_digest)
                    and str(d["selection_sha256"]) == str(selection_sha256)
                ):
                    return "replayed", d
                return "conflict", d
            conn.execute(
                """
                INSERT INTO plan_confirmations (
                    plan_id, task_id, plan_revision, goal_digest, config_digest,
                    selection_sha256, result_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    plan_id,
                    task_id,
                    int(plan_revision),
                    goal_digest,
                    config_digest,
                    selection_sha256,
                    ts,
                    ts,
                ),
            )
            created = conn.execute(
                "SELECT * FROM plan_confirmations WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
        d = dict(created)
        d["result"] = None
        return "created", d

    def finalize_plan_confirmation(self, plan_id: str, result: Mapping[str, Any]) -> None:
        from ..security import sanitize_mapping

        encoded = canonical_json(sanitize_mapping(dict(result)))
        with self.write_tx() as conn:
            conn.execute(
                "UPDATE plan_confirmations SET result_json = ?, updated_at = ? WHERE plan_id = ?",
                (encoded, now_utc_iso(), plan_id),
            )

    # ------------------------------------------------------------------
    # 11. Version-Isolated Domain & Seat Capability Evaluations (Ch. 6.2/6.4)
    # ------------------------------------------------------------------
    def upsert_seat_capability_evaluation(
        self,
        *,
        model_version: str,
        harness: str,
        task_category: str,
        seat_role: str,
        sample_count: int,
        last_evaluated_at: str | None = None,
        mean_score: float | None = None,
        score_lower: float | None = None,
        score_upper: float | None = None,
        subscores: Mapping[str, float] | None = None,
        critical_errors: int = 0,
        evidence_source: str = "blind_eval",
    ) -> None:
        if seat_role not in {"analyst", "adjudicator"}:
            raise ValueError(f"Invalid seat_role: {seat_role!r}")
        if int(sample_count) < 0:
            raise ValueError("sample_count must be >= 0")
        # Never store fabricated numeric scores when sample_count == 0
        eff_samples = int(sample_count)
        eff_mean = float(mean_score) if (eff_samples > 0 and mean_score is not None) else None
        eff_low = float(score_lower) if (eff_samples > 0 and score_lower is not None) else None
        eff_high = float(score_upper) if (eff_samples > 0 and score_upper is not None) else None
        eff_subs = {str(k): float(v) for k, v in (subscores or {}).items()} if eff_samples > 0 else {}
        ts = now_utc_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO seat_capability_evaluations (
                    model_version, harness, task_category, seat_role,
                    sample_count, last_evaluated_at, mean_score, score_lower, score_upper,
                    subscores_json, critical_errors, evidence_source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(model_version, harness, task_category, seat_role) DO UPDATE SET
                    sample_count = excluded.sample_count,
                    last_evaluated_at = excluded.last_evaluated_at,
                    mean_score = excluded.mean_score,
                    score_lower = excluded.score_lower,
                    score_upper = excluded.score_upper,
                    subscores_json = excluded.subscores_json,
                    critical_errors = excluded.critical_errors,
                    evidence_source = excluded.evidence_source,
                    updated_at = excluded.updated_at
                """,
                (
                    str(model_version).strip(),
                    str(harness).strip(),
                    str(task_category).strip(),
                    seat_role,
                    eff_samples,
                    last_evaluated_at,
                    eff_mean,
                    eff_low,
                    eff_high,
                    canonical_json(eff_subs),
                    max(0, int(critical_errors)),
                    str(evidence_source).strip() or "blind_eval",
                    ts,
                ),
            )

    def list_seat_capability_evaluations(
        self,
        *,
        model_version: str | None = None,
        harness: str | None = None,
        task_category: str | None = None,
        seat_role: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if model_version is not None:
            clauses.append("model_version = ?")
            params.append(model_version)
        if harness is not None:
            clauses.append("harness = ?")
            params.append(harness)
        if task_category is not None:
            clauses.append("task_category = ?")
            params.append(task_category)
        if seat_role is not None:
            clauses.append("seat_role = ?")
            params.append(seat_role)
        sql = "SELECT * FROM seat_capability_evaluations"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY model_version ASC, harness ASC, task_category ASC, seat_role ASC"
        with self.read_conn() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            d = dict(row)
            try:
                d["subscores"] = json.loads(d.pop("subscores_json", "{}") or "{}")
            except ValueError:
                d["subscores"] = {}
            out.append(d)
        return out
