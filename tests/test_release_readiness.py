"""Offline fault injection and launch contract tests."""

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from harnessgrid.config import AccountConfig, GridConfig, RoutingConfig
from harnessgrid.contracts import CostMode, HarnessRequest, HarnessResponse, RouteSpec, SandboxInfo, StageRequirement
from harnessgrid.harnesses.codex import CodexAdapter
from harnessgrid.workflow.workspace import _run_check
from harnessgrid.harnesses.mock import MockHarnessAdapter
from harnessgrid.mcp_server import HarnessGridMCPServer
from harnessgrid.router.state_db import StateDB
from harnessgrid.workflow.engine import WorkflowEngine


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.db = StateDB(self.root / "state")
        self.db.create_task(task_id="test", idempotency_key="test", title="audit", goal="audit",
                            playbook_id="council_decision", workspace_driver="read_only_ref",
                            source_path=str(self.work), plan_sha256="test")
        self.adapter = MockHarnessAdapter(lambda req, _: HarnessResponse(
            exit_code=124, stdout="", stderr="timeout", requested_model=req.route.model))
        acc = AccountConfig("billing", "api", "test", "mock", daily_budget=1, attempt_reserve=1)
        self.cfg = GridConfig(accounts={"billing": acc}, routing=RoutingConfig(auto_discover_harnesses=False))
        self.engine = WorkflowEngine(self.cfg, self.db, adapters={"mock": self.adapter})
        (self.engine.runs_dir / "test").mkdir()
        for name in ("one", "two"):
            self.db.upsert_route(RouteSpec("local", "mock", "billing", "test", name,
                                           cost_mode=CostMode.METERED_API))

    def attempt(self):
        return self.engine._invoke_stage_with_failover(
            task_id="test", stage=StageRequirement("review", "architect"), prompt="test",
            sandbox=SandboxInfo("read_only_ref", self.work, self.work, "base"),
            strategy_override=None, routes_used=[], failovers=[])

    def test_unknown_timeout_blocks_second_metered_route(self):
        self.assertFalse(self.attempt()[0])
        self.assertEqual(len(self.adapter.calls), 1)
        self.assertEqual(self.db.get_daily_spend_summary("billing"),
                         {"reserved": 0, "settled": 1, "committed": 1})

    def test_known_cost_settled_once_even_on_failure(self):
        with patch.object(self.adapter, "invoke", return_value=HarnessResponse(
                exit_code=1, stdout="", stderr="rejected", requested_model="one", actual_cost=0.25)):
            self.assertFalse(self.attempt()[0])
        self.assertEqual(self.db.get_daily_spend_summary("billing")["committed"], 0.25)

    def test_missing_check_command_binary_is_not_a_pass(self):
        self.assertFalse(_run_check(self.work, [str(self.work / "not-installed")])[0])

    def test_codex_receives_synthesis_material_on_stdin(self):
        prompt = "Independent evidence " * 300 + "critical conclusion"
        route = RouteSpec("local", "mock", "sub", "test", "review")
        with patch("harnessgrid.harnesses.codex.run_subprocess_isolated",
                   return_value=(0, "OK", "", 1, False)) as run:
            CodexAdapter().invoke(HarnessRequest("test", "decision", route, prompt, self.work))
        self.assertNotIn(prompt, run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["stdin_text"], prompt)

    def test_reopened_task_retains_subscription_and_original_priority(self):
        seat = "analyst_a"
        for kind, detail in [
            ("execution_plan_announced", {"roster": [{"stage_id": seat, "skipped": False,
                                                       "route_id": "primary"}]}),
            ("stage_started", {"route_id": "backup", "priority": 2, "channel": "Second subscription",
                               "model": "same-name", "cost_mode": "subscription_quota"}),
            ("stage_completed", {"route_id": "backup", "observed_model": "same-name"}),
        ]:
            self.db.append_event(task_id="test", stage_id=seat, event_type=kind,
                                 user_message="test", tech_detail=detail)
        server = HarnessGridMCPServer(self.cfg, StateDB(self.root / "state"), ui_enabled=True)
        progress = server._call_tool("hgrid_status", {"task_id": "test"})["council_progress"]
        self.assertEqual(progress["assignments"][seat], {
            "model": "same-name", "observed": True, "channel": "Second subscription",
            "priority": 2, "cost_mode": "subscription_quota"})

    def test_event_failure_releases_uninvoked_reservation(self):
        with patch.object(self.db, "append_event", side_effect=OSError("event unavailable")):
            with self.assertRaises(OSError):
                self.attempt()
        self.assertFalse(self.adapter.calls)
        self.assertEqual(self.db.get_daily_spend_summary("billing")["committed"], 0)

    def test_explicit_subscription_launch_only_once(self):
        cfg = GridConfig(routing=RoutingConfig(auto_discover_harnesses=False))
        engine = WorkflowEngine(cfg, self.db, adapters={"mock": self.adapter})
        server = HarnessGridMCPServer(cfg, self.db, engine=engine, ui_enabled=True,
                                      config_path=self.root / "config.toml")
        pins = {}
        for seat in ("analyst_a", "analyst_b", "decision"):
            r = RouteSpec("local", "mock", "sub", "test", seat, capabilities=("reasoning", "architecture"))
            self.db.upsert_route(r)
            pins[seat] = r.route_id
        args = {"request_id": "unique", "goal": "audit", "workspace_path": str(self.work), "pinned_routes": pins}

        def launch(data):
            return server._call_tool("hgrid_start_council", data)

        # Disabled by default unless explicitly opted in via HGRID_ALLOW_DIRECT_COUNCIL=1
        with patch.dict("os.environ", {"HGRID_ALLOW_DIRECT_COUNCIL": ""}):
            self.assertEqual(launch(args)["error"], "plan_confirmation_required")

        with patch.dict("os.environ", {"HGRID_ALLOW_DIRECT_COUNCIL": "1"}):
            for bad in ({}, {**pins, "decision": "local:mock:billing:test:one"}, {**pins, "analyst_a": "missing"}):
                self.assertFalse(launch({**args, "pinned_routes": bad})["ok"])
            with patch.object(engine, "run_task") as run:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(launch, [args, args]))
                self.assertEqual(results[0]["task_id"], results[1]["task_id"])
                run.assert_called_once()
                self.assertEqual(run.call_args.kwargs["confirmed_routes"], {k: [v] for k, v in pins.items()})
                self.assertEqual(launch({**args, "goal": "changed"})["error"], "request_id_conflict")
