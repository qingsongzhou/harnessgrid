"""Tests for execution summary (preset diff, final workflow, stage timings) and blocker next-step suggestions."""

from __future__ import annotations

import io
import json
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch
import unittest
from pathlib import Path

from harnessgrid.config import load_config
from harnessgrid.cli import main
from harnessgrid.contracts import RouteSpec
from harnessgrid.mcp_server import HarnessGridMCPServer
from harnessgrid.router.state_db import StateDB
from harnessgrid.security import atomic_write_json, sha256_json
from harnessgrid.workflow.engine import WorkflowEngine
from tests._env import IsolatedEnvTestCase


class FeedbackUXGapsTest(IsolatedEnvTestCase):
    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.state_dir = self.root / "state"
        self.cfg_path = self.root / "config.toml"
        self.cfg_path.write_text(
            f"""
[workspace]
state_dir = "{self.state_dir}"

[routing]
auto_discover_harnesses = false
""",
            encoding="utf-8",
        )
        cfg = load_config(self.cfg_path)
        self.db = StateDB(self.state_dir)
        engine = WorkflowEngine(cfg, self.db, adapters={})
        self.server = HarnessGridMCPServer(cfg, self.db, engine=engine, config_path=self.cfg_path)
        self.routes = {}
        for seat, family in (("a", "alpha"), ("b", "beta"), ("c", "gamma")):
            route = RouteSpec(
                "local", "mock", f"acct_{seat}", family, f"model-{seat}",
                capabilities=("reasoning", "architecture", "backend_code", "verification"),
            )
            self.db.upsert_route(route)
            self.routes[seat] = route.route_id

    def create_task(self, task_id: str, playbook_id: str, status: str) -> None:
        self.db.create_task(
            task_id=task_id,
            idempotency_key=task_id,
            title="test",
            goal="test",
            playbook_id=playbook_id,
            workspace_driver="git_worktree",
            source_path=str(self.ws),
            plan_sha256="",
            status=status,
        )

    def cli(self, *args):
        with redirect_stdout(io.StringIO()) as output:
            rc = main(["--config", str(self.cfg_path), "--state-dir", str(self.state_dir), *args])
        return rc, output.getvalue()

    def test_recover_task_id_and_follow_once_through_pause(self):
        key = "tsk_trace"
        self.create_task(key, "code_strict", "running")
        recent = self.server._call_tool("hgrid_status", {})
        self.assertEqual(set(recent["tasks"][0]), {"task_id", "playbook_id", "status", "created_at", "updated_at"})
        self.assertEqual(json.loads(self.cli("status", "--json")[1]), recent)
        self.db.append_event(task_id=key, stage_id="implement", event_type="stage_started",
                             user_message="entered-stage", tech_detail={})
        def pause(_):
            self.db.append_event(task_id=key, stage_id="implement", event_type="waiting_quota",
                                 user_message="slot-paused", tech_detail={"pool_busy": True})
            self.db.update_task(key, status="waiting_quota")
        with patch("harnessgrid.cli.time.sleep", side_effect=pause):
            rc, output = self.cli("status", "pln_trace", "--follow")
        self.assertEqual(rc, 0)
        self.assertEqual(output.count("entered-stage"), 1)
        self.assertEqual(output.count("slot-paused"), 1)
        self.assertIn("pool_busy", output)
        current = json.loads(self.cli("status", key, "--json")[1])
        self.assertIn("execution_summary", current)
        self.assertIn("槽位", current["blocker"]["reason_zh"])

    def test_resume_progress_and_heartbeat_keep_stdout_parseable(self):
        import threading

        heartbeat = threading.Event()

        class Monitor(io.StringIO):
            def write(self, text):
                if "waiting for the next update" in text:
                    heartbeat.set()
                return super().write(text)

        def resume(engine, key):
            if engine.event_callback:
                engine.event_callback({"task_id": key, "event_type": "worker_resumed",
                                       "stage_id": "verify", "user_message": "Restored"})
                self.assertTrue(heartbeat.wait(2))
            return {"task_id": key, "status": "completed"}

        with patch("harnessgrid.cli._HEARTBEAT_SECONDS", .01), \
                patch("harnessgrid.cli.WorkflowEngine.resume_task", new=resume):
            with redirect_stderr(Monitor()) as monitor:
                rc, output = self.cli("resume", "tsk_progress")
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(output)["status"], "completed")
            self.assertIn("hgrid status tsk_progress --follow", monitor.getvalue())
            self.assertIn("verify | waiting", monitor.getvalue())
            self.assertFalse(any(t.name == "hgrid-cli-progress" for t in threading.enumerate()))
            with redirect_stderr(io.StringIO()) as silent:
                self.assertEqual(self.cli("resume", "tsk_progress", "--json"), (rc, output))
            self.assertEqual(silent.getvalue(), "")

    def test_status_waits_for_worker_to_publish_final_reason(self):
        from harnessgrid.workflow.runtime import acquire, marker, inspect_worker
        key = "tsk_tail"
        self.create_task(key, "code_strict", "running")
        path = marker(self.db, key)
        path.parent.mkdir(exist_ok=True)
        with acquire(path) as lock:
            lock.write("active")
            lock.flush()
            self.db.update_task(key, status="failed")
            self.assertEqual(inspect_worker(self.db, key)["status"], "running")
            self.db.append_event(task_id=key, event_type="task_failed_closed", user_message="超时",
                                 tech_detail={"code": "stage_timeout"})
        result = self.server.control.poll_events(task_id=key)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["blocker"]["code"], "stage_timeout")

    def test_text_status_and_wait_keep_decision_and_worker_feedback_without_repeating_logs(self):
        assignment = {"model": "backup", "channel": "subscription", "priority": 1}
        data = {"task_id": "tsk_sample", "status": "running",
                "events": [{"stage_id": "review", "event_type": "stage_started",
                            "user_message": "using backup", "tech_detail": {"trace": "x" * 4096}}],
                "council_progress": {"assignments": {"review": assignment}, "switched": ["review"],
                                     "completed_reviews": 1, "total_reviews": 2},
                "timings": {"total_ms": 3200, "heartbeat_stale": False}}
        for ui in (False, True):
            self.server.ui_enabled = ui
            for name in ("hgrid_status", "hgrid_wait"):
                with patch.object(self.server, "_call_tool", return_value=data):
                    result = self.server.handle_message({
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": name, "arguments": {"task_id": data["task_id"]}},
                    })["result"]
                self.assertEqual(result["structuredContent"], data)
                text = json.loads(result["content"][0]["text"])
                self.assertNotIn("events", text)
                self.assertEqual(text["active_models"], ["backup"])
                self.assertEqual(text["last_event"]["user_message"], "using backup")
                self.assertEqual(text["council_progress"]["assignments"]["review"], assignment)
                self.assertEqual(text["total_ms"], 3200)
                self.assertNotIn("tech_detail", text["last_event"])
                done = {**data, "status": "ready_to_apply", "council_decision_markdown": "full",
                        "council_decision_summary": "short", "council_progress": {"summary": "short"}}
                projected = self.server._project_llm_text_payload(name, done)
                self.assertEqual(projected["council_decision_markdown"], "full")
                self.assertNotIn("short", json.dumps(projected))
                self.assertEqual(done["council_progress"]["summary"], "short")
                failed = self.server._project_llm_text_payload(name, {**data, "status": "failed"})
                self.assertIn("last_event", failed)

    def test_explicit_refresh_bypasses_fresh_readings_but_keeps_probe_guards(self):
        from harnessgrid.router.discovery import GLOBAL_QUOTA_PROBE_MANAGER, sync_discovered_routes

        installed = {"codex": {"installed": True}, "grok": {"installed": False}}
        cached = {"codex": {"default": {"freshness": "fresh", "min_remaining": .5}}}
        control = self.server.control
        with patch("harnessgrid.control.probe_local_harnesses", return_value=installed), \
             patch("harnessgrid.router.discovery.read_cached_live_quota_usage", return_value=cached), \
             patch.object(GLOBAL_QUOTA_PROBE_MANAGER, "schedule_probe") as schedule, \
             patch.object(GLOBAL_QUOTA_PROBE_MANAGER, "wait_for_pool", return_value=True) as wait, \
             patch.object(GLOBAL_QUOTA_PROBE_MANAGER, "failure_count", return_value=1):
            sync_discovered_routes(control.config, self.db, probe_report=installed,
                                   trigger_async_probe=True, persist=False)
            control.get_usage()
            schedule.assert_not_called()
            report = control.get_usage(refresh=True)
            schedule.assert_called_once_with("codex", self.state_dir)
            self.assertEqual(report["refresh_failed"], ["codex"])
            self.assertEqual(report["pending"], [])
            wait.return_value = False
            report = control.get_usage(refresh=True)
            self.assertEqual(report["pending"], ["codex"])
            self.assertEqual(report["refresh_failed"], [])

    def test_usage_refresh_does_not_recompute_the_plan(self):
        control = self.server.control
        with patch.object(control, "get_usage", return_value={"ok": True}) as refresh, \
             patch.object(control, "recompute_plan") as recompute:
            result = self.server._call_tool("hgrid_ui_open_console", {"refresh_usage_only": True})
            self.assertTrue(result["ok"])
            refresh.assert_called_once_with(refresh=True)
            recompute.assert_not_called()

    def test_follow_detaches_without_interrupting_the_worker(self):
        self.create_task("tsk_detach", "code_strict", "running")
        with patch("harnessgrid.cli.time.sleep", side_effect=KeyboardInterrupt):
            rc, output = self.cli("status", "tsk_detach", "-f")
        self.assertEqual(rc, 130)
        self.assertIn("hgrid status tsk_detach", output)
        self.assertEqual(self.db.get_task("tsk_detach")["status"], "running")

    def test_quorum_reports_permission_root_and_ignores_previous_attempt(self):
        key = "tsk_blocked"
        self.create_task(key, "council_decision", "failed")
        self.db.append_event(task_id=key, event_type="task_failed", user_message="评审不足",
                             tech_detail={"failed_stages": [
                                 {"stage_id": "analyst_a", "error_code": "invalid_report"},
                                 {"stage_id": "analyst_b", "error_code": "permission_cancelled"}]})
        result = self.server._call_tool("hgrid_status", {"task_id": key})["blocker"]
        self.assertEqual((result["stage_id"], result["code"]), ("analyst_b", "permission_cancelled"))
        self.assertIn("必要操作", result["suggested_actions"][0])
        self.assertEqual(len(result["failed_stages"]), 2)
        self.db.append_event(task_id=key, event_type="worker_resumed", user_message="恢复", tech_detail={})
        self.db.append_event(task_id=key, event_type="task_failed_closed", user_message="中断",
                             tech_detail={"code": "worker_lost"})
        current = self.server._call_tool("hgrid_status", {"task_id": key})["blocker"]
        self.assertIsNone(current["stage_id"])
        self.assertEqual(current["code"], "worker_lost")
        self.assertEqual(self.cli("status", key, "-f")[0], 1)

    def test_bad_state_cannot_replay_completed_seats_or_hide_task_status(self):
        self.assertEqual(self.cli("resume", "tsk_missing")[0], 1)
        key = "tsk_recover"
        plan = {"playbook_id": "council_decision"}
        self.db.create_task(task_id=key, idempotency_key=key, title="test", goal="test",
                            playbook_id="council_decision", workspace_driver="read_only_ref",
                            source_path=str(self.ws), plan_sha256=sha256_json(plan), status="failed")
        run = self.server.control.engine.runs_dir / key
        run.mkdir(parents=True)
        path = run / "deliverables.json"
        path.write_text("{")
        self.db.update_task(key, sandbox_path=str(self.ws), deliverables_path=str(path))
        self.db.append_event(task_id=key, event_type="stage_completed", user_message="done",
                             stage_id="analyst_a", tech_detail={})
        self.assertIn("deliverables_unreadable", self.server._call_tool("hgrid_status", {"task_id": key})["warnings"])
        with patch.object(WorkflowEngine, "_execute_from_checkpoint") as invoke:
            self.assertIn("invalid_resume_plan", self.cli("resume", key)[1])
            atomic_write_json(run / "plan.json", plan)
            for broken in (None, "{", "[]", "{}"):
                if broken is not None:
                    (run / "checkpoint.json").write_text(broken)
                rc, output = self.cli("resume", key)
                self.assertEqual(rc, 1)
                self.assertIn("invalid_resume_checkpoint", output)
            invoke.assert_not_called()
        self.assertNotIn("worker_resumed", [e["event_type"] for e in self.db.list_events(key)])

    def test_preset_snapshot_preserved_and_execution_summary_reports_changes_and_timings(self) -> None:
        plan = self.server.control.plan_task(
            goal="对比两种缓存架构方案",
            workspace_path=str(self.ws),
            playbook_id="council_decision",
            workflow={"workflow_mode": "council"},
        )
        plan_id = plan["plan_id"]
        task_id = plan["task_id"]
        saved = self.server.control.load_plan(plan_id)
        self.assertIsNotNone(saved)
        self.assertIn("preset_snapshot", saved)
        self.assertEqual(saved["preset_snapshot"]["workflow_mode"], "council")

        # Recompute to relay mode: preset_snapshot must still reflect original council preset
        recomputed = self.server.control.recompute_plan(plan_id, workflow_mode="relay")
        self.assertTrue(recomputed["ok"])
        saved_v2 = self.server.control.load_plan(plan_id)
        self.assertEqual(saved_v2["preset_snapshot"]["workflow_mode"], "council")

        # Switch back to council and override analyst_a model + simulate runtime failover on analyst_b
        recomputed_v3 = self.server.control.recompute_plan(plan_id, workflow_mode="council")
        self.assertTrue(recomputed_v3["ok"])
        preset_stages = {s["stage_id"]: s for s in saved_v2["preset_snapshot"]["stages"]}
        orig_a_route = preset_stages["analyst_a"]["route_id"]
        alt_a_route = next(route for route in self.routes.values() if route != orig_a_route)
        alt_a_model = alt_a_route.rsplit(":", 1)[-1]

        self.create_task(task_id, "council_decision", "completed")
        roster = [
            {"stage_id": "analyst_a", "title": "独立评审 A", "route_id": alt_a_route, "model": alt_a_model, "harness": "mock", "skipped": False},
            {"stage_id": "analyst_b", "title": "独立评审 B", "route_id": self.routes["b"], "model": "model-b", "harness": "mock", "skipped": False},
            {"stage_id": "decision", "title": "审核汇总", "route_id": self.routes["c"], "model": "model-c", "harness": "mock", "skipped": False},
        ]
        self.db.append_event(
            task_id=task_id,
            event_type="execution_plan_announced",
            user_message="排班已公布",
            tech_detail={"roster": roster},
        )
        self.db.append_event(
            task_id=task_id,
            stage_id="analyst_a",
            event_type="stage_started",
            user_message="A 开始",
            tech_detail={"route_id": alt_a_route, "model": alt_a_model, "channel": "Mock", "account_id": "acct_a", "priority": 0, "cost_mode": "subscription_quota"},
        )
        self.db.append_event(
            task_id=task_id,
            stage_id="analyst_a",
            event_type="stage_completed",
            user_message="A 完成",
            tech_detail={"duration_ms": 1500, "observed_model": alt_a_model},
        )
        self.db.append_event(
            task_id=task_id,
            stage_id="analyst_b",
            event_type="route_failover",
            user_message="B 主选额度耗尽",
            tech_detail={"next_route": self.routes["c"], "code": "rate_limit"},
        )
        self.db.append_event(
            task_id=task_id,
            stage_id="analyst_b",
            event_type="stage_started",
            user_message="B 切换替补",
            tech_detail={"route_id": self.routes["c"], "model": "model-c", "channel": "Mock-C", "account_id": "acct_c", "priority": 1, "cost_mode": "subscription_quota"},
        )
        self.db.append_event(
            task_id=task_id,
            stage_id="analyst_b",
            event_type="stage_completed",
            user_message="B 完成",
            tech_detail={"duration_ms": 2300, "observed_model": "model-c"},
        )
        self.db.append_event(
            task_id=task_id,
            stage_id="decision",
            event_type="stage_started",
            user_message="汇总开始",
            tech_detail={"route_id": self.routes["c"], "model": "model-c", "channel": "Mock-C", "account_id": "acct_c", "priority": 0, "cost_mode": "subscription_quota"},
        )
        self.db.append_event(
            task_id=task_id,
            stage_id="decision",
            event_type="stage_completed",
            user_message="汇总完成",
            tech_detail={"duration_ms": 1800, "observed_model": "model-c"},
        )

        status = self.server._call_tool("hgrid_status", {"task_id": task_id})
        summary = status.get("execution_summary")
        self.assertIsNotNone(summary)
        self.assertEqual(summary["workflow_mode"], "council")
        self.assertEqual(summary["workflow_label_zh"], "并行决策")
        self.assertTrue(summary["has_changes"])

        changes = {c["kind"]: c for c in summary["changes_from_preset"]}
        self.assertIn("user_model_override", changes)
        self.assertEqual(changes["runtime_failover"]["reason"], "rate_limit")

        by_stage = {s["stage_id"]: s for s in summary["stages"]}
        self.assertEqual(list(by_stage), ["analyst_a", "analyst_b", "decision"])
        self.assertEqual(by_stage["analyst_a"]["duration_ms"], 1500)
        self.assertEqual(by_stage["analyst_b"]["final_model"], "model-c")
        self.assertTrue(by_stage["analyst_b"]["observed"])
        self.assertEqual(by_stage["analyst_b"]["priority"], 1)
        self.assertTrue(by_stage["analyst_b"]["switched"])

    def test_run_only_workflow_is_reported_without_inventing_a_preset(self) -> None:
        task_id = "tsk_1234567890"
        self.create_task(task_id, "app_builder", "completed")
        run_dir = self.server.engine.runs_dir / task_id
        run_dir.mkdir(parents=True)
        atomic_write_json(run_dir / "plan.json", {
            "workflow": {"workflow_mode": "custom", "parallel": True, "workflow_title": "自定义审查"},
        })

        status = self.server._call_tool("hgrid_status", {"task_id": task_id})
        summary = status["execution_summary"]
        self.assertEqual(summary["workflow_mode"], "custom")
        self.assertEqual(summary["workflow_label_en"], "Custom Parallel")
        self.assertEqual(summary["workflow_title"], "自定义审查")
        self.assertFalse(summary["preset_available"])
        self.assertEqual(summary["changes_from_preset"], [])

    def test_blocker_summary_includes_suggested_actions_for_failed_and_quota(self) -> None:
        for tid, status_val, code, expected_kw in [
            ("tsk_fail_quota01", "waiting_quota", "rate_limit_429", "额度"),
            ("tsk_fail_time002", "failed", "stage_timeout", "超时"),
            ("tsk_fail_gate003", "failed", "gate_check_failed", "stage_errors.log"),
        ]:
            self.create_task(tid, "code_strict", status_val)
            self.db.append_event(
                task_id=tid,
                stage_id="implement",
                event_type="stage_failed" if status_val == "failed" else "waiting_quota",
                user_message="阶段受阻",
                tech_detail={"code": code},
            )
            res = self.server._call_tool("hgrid_status", {"task_id": tid})
            blocker = res.get("blocker")
            self.assertIsNotNone(blocker, f"expected blocker for {tid}")
            actions = blocker.get("suggested_actions") or []
            self.assertTrue(actions, f"expected suggested_actions for {tid}")
            self.assertTrue(any(expected_kw in a for a in actions), f"missing {expected_kw} in {actions}")
            poll = self.server._call_tool("hgrid_ui_poll_events", {"task_id": tid, "after_seq": 1})
            self.assertEqual(poll["events"], [])
            self.assertEqual(poll["blocker"], blocker)


if __name__ == "__main__":
    unittest.main()
