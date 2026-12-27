"""Tests for execution summary (preset diff, final workflow, stage timings) and blocker next-step suggestions."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from harnessgrid.config import load_config
from harnessgrid.contracts import RouteSpec
from harnessgrid.mcp_server import HarnessGridMCPServer
from harnessgrid.router.state_db import StateDB
from harnessgrid.security import atomic_write_json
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
