"""M1 unit & concurrency tests: SQLite WAL atomic budget reservations, fail-closed corruption,
cooldown scopes, task idempotency, dual-tone events, and CLI config-check.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest

try:
    from _env import IsolatedEnvTestCase
except ImportError:
    from tests._env import IsolatedEnvTestCase
from datetime import datetime, timedelta, timezone
from pathlib import Path

from harnessgrid.contracts import CostMode, ModelTier, RouteSpec
from harnessgrid.router.state_db import StateDB, StateStoreUnavailableError
from harnessgrid.security import SecretLeakError


class TestM1StateDB(IsolatedEnvTestCase):
    def test_planning_handle_isolation_recovery_and_replacement(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=1) as pool:
            db = StateDB(tmp)

            def concurrent_write():
                with db.planning_session(), db.write_tx() as conn:
                    conn.execute("CREATE TABLE observed (n INTEGER)")
                    return conn

            with db.planning_session(), db.read_conn() as first:
                with db.planning_session(), db.read_conn() as nested:
                    self.assertIs(first, nested)
                self.assertIsNot(first, pool.submit(concurrent_write).result(timeout=5))
            with db.planning_session(), db.read_conn() as second:
                self.assertIs(first, second)
                self.assertEqual(second.execute("SELECT count(*) FROM observed").fetchone()[0], 0)
            with self.assertRaises(ValueError), db.planning_session(), db.write_tx() as conn:
                conn.execute("INSERT INTO observed VALUES (1)")
                raise ValueError("discard this preview")
            with db.planning_session(), db.read_conn() as recovered:
                self.assertIsNot(recovered, first)
                self.assertEqual(recovered.execute("SELECT count(*) FROM observed").fetchone()[0], 0)
            db.close()
            db.db_path.rename(Path(tmp) / "previous.sqlite3")
            with self.assertRaises(StateStoreUnavailableError), db.planning_session():
                self.fail("missing ledger reused")
            db.db_path.touch()
            with self.assertRaises(StateStoreUnavailableError), db.planning_session():
                self.fail("replaced ledger reused")

    def test_concurrent_budget_reservations_never_overspend(self) -> None:
        """AC-06: 20 concurrent threads racing on daily_budget=1.50, reserve=0.50 admit strictly 3."""
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(tmp)
            barrier = threading.Barrier(20)
            results: list[object] = []
            errors: list[BaseException] = []
            lock = threading.Lock()

            def worker(idx: int) -> None:
                try:
                    barrier.wait(timeout=5.0)
                    res = db.reserve_budget(
                        account_id="deepseek_api",
                        task_id=f"tsk_{idx}",
                        stage_id="implement",
                        reserve_amount=0.50,
                        daily_budget=1.50,
                        currency="CNY",
                        day_bucket="2026-12-06",
                    )
                    with lock:
                        results.append(res)
                except BaseException as exc:  # pragma: no cover
                    with lock:
                        errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)

            self.assertEqual(errors, [])
            admitted = [r for r in results if r is not None]
            rejected = [r for r in results if r is None]
            self.assertEqual(len(admitted), 3)
            self.assertEqual(len(rejected), 17)

            summary = db.get_daily_spend_summary("deepseek_api", day_bucket="2026-12-06")
            self.assertAlmostEqual(summary["reserved"], 1.50)
            self.assertAlmostEqual(summary["committed"], 1.50)

            # Release one reservation -> frees 0.50 capacity so exactly one more succeeds
            db.release_budget(admitted[0].reservation_id)
            extra = db.reserve_budget(
                account_id="deepseek_api",
                task_id="tsk_after_release",
                stage_id="implement",
                reserve_amount=0.50,
                daily_budget=1.50,
                currency="CNY",
                day_bucket="2026-12-06",
            )
            self.assertIsNotNone(extra)

            # Settle one at actual spend 0.20 -> frees 0.30
            db.settle_budget(admitted[1].reservation_id, 0.20)
            db.settle_budget(admitted[1].reservation_id, 0.20)
            with self.assertRaises(KeyError):
                db.settle_budget(admitted[1].reservation_id, 0.21)
            summary2 = db.get_daily_spend_summary("deepseek_api", day_bucket="2026-12-06")
            self.assertAlmostEqual(summary2["settled"], 0.20)
            self.assertAlmostEqual(summary2["reserved"], 1.00)
            self.assertAlmostEqual(summary2["committed"], 1.20)

    def test_corrupted_sqlite_ledger_fails_closed(self) -> None:
        """AC-06: Corrupted SQLite file MUST raise StateStoreUnavailableError, never reset spend to 0."""
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(tmp)
            first = db.reserve_budget(
                account_id="paid_acc",
                task_id="tsk_1",
                stage_id="s1",
                reserve_amount=1.0,
                daily_budget=2.0,
                day_bucket="2026-12-06",
            )
            self.assertIsNotNone(first)

            # Corrupt database file bytes directly and remove WAL sidecars
            for p in Path(tmp).glob("state.sqlite3*"):
                p.unlink()
            (Path(tmp) / "state.sqlite3").write_bytes(b"NOT_A_VALID_SQLITE3_HEADER_BYTES" * 8)

            with self.assertRaises(StateStoreUnavailableError):
                db.reserve_budget(
                    account_id="paid_acc",
                    task_id="tsk_2",
                    stage_id="s1",
                    reserve_amount=1.0,
                    daily_budget=2.0,
                    day_bucket="2026-12-06",
                )

            with self.assertRaises(StateStoreUnavailableError):
                StateDB(tmp)

    def test_routes_cooldowns_scoreboard_tasks_and_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(tmp)
            route = RouteSpec(
                node="local",
                harness="antigravity",
                account_id="gemini_sub",
                family="gemini",
                model="gemini-4-carbon",
                tier=ModelTier.FLAGSHIP,
                capabilities=("reasoning", "frontend_ui", "verification"),
                cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                source="auto_discovered",
            )
            db.upsert_route(route)
            routes = db.list_routes()
            self.assertEqual(len(routes), 1)
            self.assertEqual(routes[0].route_id, "local:antigravity:gemini_sub:gemini-4-carbon")

            # Cooldown set & expiry
            future_iso = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(timespec="seconds")
            db.set_cooldown(f"route:{route.route_id}", failure_class="rate_limit_429", reason="429 quota", reset_at=future_iso)
            self.assertIsNotNone(db.get_active_cooldown(f"route:{route.route_id}"))
            after_expiry = datetime.now(timezone.utc) + timedelta(minutes=15)
            self.assertIsNone(db.get_active_cooldown(f"route:{route.route_id}", now_dt=after_expiry))

            # Scoreboard Laplace smoothing
            self.assertAlmostEqual(db.get_smoothed_win_rate(route.route_id), 0.5)
            db.record_route_outcome(route.route_id, outcome="success", duration_ms=1200)
            db.record_route_outcome(route.route_id, outcome="success", duration_ms=800)
            self.assertGreater(db.get_smoothed_win_rate(route.route_id), 0.7)

            # Task idempotency, waiting_quota wakeup, and secret-checked dual-tone events
            t1 = db.create_task(
                task_id="tsk_alpha",
                idempotency_key="idem_001",
                title="Build Undo Feature",
                goal="Add undo support for voice time blocks",
                playbook_id="code_strict",
                workspace_driver="git_worktree",
                source_path="/tmp/repo",
                plan_sha256="a" * 64,
            )
            t_dup = db.create_task(
                task_id="tsk_beta_ignored",
                idempotency_key="idem_001",
                title="Duplicate",
                goal="Duplicate",
                playbook_id="code_strict",
                workspace_driver="git_worktree",
                source_path="/tmp/repo",
                plan_sha256="a" * 64,
            )
            self.assertEqual(t1["task_id"], "tsk_alpha")
            self.assertEqual(t_dup["task_id"], "tsk_alpha")

            past_wakeup = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(timespec="seconds")
            db.update_task("tsk_alpha", status="waiting_quota", next_wakeup_at=past_wakeup)
            due = db.list_due_waiting_tasks()
            self.assertEqual([d["task_id"] for d in due], ["tsk_alpha"])

            ev = db.append_event(
                task_id="tsk_alpha",
                stage_id="implement",
                event_type="route_failover",
                user_message="主通道限流，已自动切换备用通道继续处理。",
                tech_detail={"skipped_route": "codex", "code": "rate_limit_429"},
            )
            self.assertEqual(ev["seq"], 1)
            self.assertEqual(len(db.list_events("tsk_alpha")), 1)

            leaked_tok = "s" + "k-live-" + ("Z1x2C3v4" * 3)
            with self.assertRaises(SecretLeakError):
                db.append_event(
                    task_id="tsk_alpha",
                    event_type="debug",
                    user_message="ok",
                    tech_detail={"raw": leaked_tok},
                )

    def test_cli_config_check_json(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as state_tmp:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "harnessgrid",
                    "--config",
                    str(repo_root / "examples" / "harnessgrid.example.toml"),
                    "--state-dir",
                    state_tmp,
                    "config-check",
                    "--json",
                ],
                env={"PYTHONPATH": str(repo_root / "src")},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["routing_mode"], "auto")
            self.assertIn("gemini_sub", payload["accounts"])


if __name__ == "__main__":
    unittest.main()
