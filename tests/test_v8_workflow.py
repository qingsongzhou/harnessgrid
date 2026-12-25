import tempfile
import time
import unittest
from pathlib import Path

from harnessgrid.config import ConfigError, load_config, parse_config_mapping
from harnessgrid.contracts import HarnessResponse, RouteSpec, CostMode
from harnessgrid.harnesses.mock import MockHarnessAdapter
from harnessgrid.mcp_server import HarnessGridMCPServer
from harnessgrid.router.state_db import StateDB
from harnessgrid.workflow.engine import WorkflowEngine


class WorkflowCardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.work = root / "work"
        self.work.mkdir()
        path = root / "config.toml"
        path.write_text("version = 1\n[routing]\nauto_discover_harnesses = false\n")
        cfg = load_config(path)
        db = StateDB(root / "state")
        self.calls = []
        self.ids = []
        for cost in (CostMode.SUBSCRIPTION_QUOTA, CostMode.METERED_API):
            route = RouteSpec("local", "mock", cost.value, "family", "one", cost_mode=cost,
                              capabilities=("reasoning", "architecture", "frontend_ui", "backend_code", "verification"))
            db.upsert_route(route)
            self.ids.append(route.route_id)

        def invoke(req, attempt):
            self.calls.append(req)
            if req.stage_id == "implement":
                (req.cwd / "output.txt").write_text("sandbox")
            return HarnessResponse(exit_code=0, stdout="result-" + req.stage_id + "\nVERDICT:PASS",
                                   stderr="", requested_model=req.route.model)

        engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(invoke)})
        self.call = HarnessGridMCPServer(cfg, db, engine=engine, config_path=path, ui_enabled=True)._call_tool

    def execute(self, **options):
        plan = self.call("hgrid_plan", dict(goal="接力实现", workspace_path=str(self.work), **options))
        self.assertEqual([m["route_id"] for m in plan["available_models"]], self.ids[:1])
        stages = [r["stage_id"] for r in plan["roster"]]
        self.assertFalse(self.calls)
        args = dict(plan_id=plan["plan_id"], pinned_routes=dict.fromkeys(stages, self.ids[0]),
                    fallback_routes={k: [] for k in stages}, **options)
        result = self.call("hgrid_ui_execute_plan", args)
        self.assertIn("task_id", result, result)
        for _ in range(200):
            status = self.call("hgrid_status", {"task_id": result["task_id"]})
            if status.get("status") in {"ready_to_apply", "completed", "failed"}:
                break
            time.sleep(.025)
        return status

    def test_relay(self):
        status = self.execute(workflow_mode="relay")
        self.assertEqual(status["status"], "ready_to_apply", str(status)[:500])
        self.assertEqual([r.stage_id for r in self.calls], ["ui_design", "arch_design", "implement", "verify"])
        self.assertIn("result-implement", self.calls[-1].prompt)
        self.assertEqual([r.timeout_seconds for r in self.calls], [600, 600, 1800, 600])
        self.assertFalse((self.work / "output.txt").exists())

    def test_design_only_relay(self):
        status = self.execute(workflow_mode="relay", custom_stages=[dict(title="界面设计")])
        self.assertEqual(status["status"], "completed")
        self.assertEqual(len(self.calls), 1)

    def test_timeout_config(self):
        cfg = parse_config_mapping({"routing": {"implementation_timeout_seconds": 1200,
                                                "review_timeout_seconds": 900}})
        self.assertEqual(cfg.routing.implementation_timeout_seconds, 1200)
        self.assertEqual(cfg.routing.review_timeout_seconds, 900)
        for bad in (True, 0, 7201, "300"):
            with self.assertRaises(ConfigError):
                parse_config_mapping({"routing": {"implementation_timeout_seconds": bad}})

    def test_parallel(self):
        status = self.execute(workflow_mode="custom", parallel=True,
                              custom_stages=[dict(stage_id=k, title=k) for k in ("first", "second")])
        self.assertEqual(status["status"], "completed", str(status)[:500])
        self.assertCountEqual([r.stage_id for r in self.calls], ["first", "second"])

    def test_council_intent_inference(self):
        from harnessgrid.mcp_server import workflow_options, workflow_template

        opt = workflow_options({"goal": "优化一下github现在的描述，对新人更友好，给出优化方案"})
        self.assertEqual(opt, {"workflow_mode": "council"})
        self.assertEqual(workflow_template(opt, {}), "council_decision")

        opt_from_research = workflow_options({
            "goal": "优化一下github现在的描述，结合最新进展给出优化方案",
            "playbook": "research_ops",
        })
        self.assertEqual(opt_from_research, {"workflow_mode": "council"})

        self.assertIsNone(workflow_options({"goal": "起草一份季度运营报告", "playbook": "research_ops"}))
        self.assertEqual(workflow_options({"goal": "接力实现登录功能"}), {"workflow_mode": "relay"})
        self.assertEqual(workflow_options({"goal": "优化描述", "workflow_mode": "relay"}), {"workflow_mode": "relay"})

    def test_broken_symlink_probe_diagnostic(self):
        import os
        from unittest.mock import patch
        from harnessgrid.router.discovery import _probe_binary

        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "fake_grok_cli"
            link.symlink_to(Path(tmp) / "missing_target_bin")
            with patch.dict(os.environ, {"PATH": tmp}):
                info = _probe_binary(("fake_grok_cli",))
        self.assertFalse(info["installed"])
        self.assertIsNone(info["binary"])
        self.assertEqual(info.get("issue"), "broken_symlink")
        self.assertIn("fake_grok_cli", info.get("broken_path", ""))
        self.assertIn("missing_target_bin", info.get("broken_target", ""))

    def test_ui_nowrap_and_localized_relay_stage_titles(self):
        from harnessgrid.ui_assets import load_app_html

        html = load_app_html()
        self.assertIn(".v8 button,#settingsBtn {white-space:nowrap;flex-shrink:0}", html)
        self.assertIn("outline: [\"大纲规划\", \"Outline\"]", html)
        self.assertIn("draft: [\"撰写初稿\", \"Draft\"]", html)
        self.assertIn("fact_check: [\"事实核查\", \"Fact-Check\"]", html)
        self.assertIn("function stageTitle(", html)
        self.assertIn("probe_issue === \"broken_symlink\"", html)
