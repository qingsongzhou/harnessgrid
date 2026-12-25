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
        self.assertEqual([m["route_id"] for m in plan["available_models"]], self.ids)
        self.assertTrue(all(r["route_id"] == self.ids[0] for r in plan["roster"] if not r.get("skipped")))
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

    def test_run_smoke_parallel_and_reports_skipped_accounts(self):
        from unittest.mock import patch
        from harnessgrid.config import AccountConfig, GridConfig, RoutingConfig
        from harnessgrid.control import ControlService
        from harnessgrid.contracts import HarnessResponse
        from harnessgrid.router.state_db import StateDB
        from harnessgrid.workflow.engine import WorkflowEngine

        class _SlowAdapter:
            def __init__(self, harness_name: str, delay_s: float = 0.25):
                self.harness_name = harness_name
                self.delay_s = delay_s

            def invoke(self, req):
                time.sleep(self.delay_s)
                return HarnessResponse(
                    exit_code=0,
                    stdout="OK",
                    stderr="",
                    requested_model=req.route.model,
                    duration_ms=int(self.delay_s * 1000),
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = GridConfig(
                accounts={
                    "gemini_sub": AccountConfig(
                        account_id="gemini_sub",
                        kind="subscription_oauth",
                        family="gemini",
                        harness="antigravity",
                        models=("gemini-4-carbon",),
                        enabled=True,
                    ),
                    "codex_plus": AccountConfig(
                        account_id="codex_plus",
                        kind="subscription_oauth",
                        family="openai",
                        harness="codex",
                        models=("gpt-6.2-astra",),
                        enabled=True,
                    ),
                    "grok_build": AccountConfig(
                        account_id="grok_build",
                        kind="subscription_oauth",
                        family="xai",
                        harness="grok",
                        models=("grok-4.7", "claude-opus-5-5"),
                        enabled=True,
                    ),
                    "deepseek_direct": AccountConfig(
                        account_id="deepseek_direct",
                        kind="metered_api",
                        family="deepseek",
                        harness="dsh",
                        models=("deepseek-v4-flash",),
                        enabled=True,
                    ),
                },
                routing=RoutingConfig(auto_discover_harnesses=True),
            )
            db = StateDB(root / "state.db")
            eng = WorkflowEngine(
                cfg,
                db,
                adapters={
                    "antigravity": _SlowAdapter("antigravity", 0.25),
                    "codex": _SlowAdapter("codex", 0.25),
                },
            )
            svc = ControlService(cfg, db, engine=eng, config_path=root / "config.toml")
            fake_probe = {
                "antigravity": {"installed": True, "binary": "/usr/bin/agy", "version": "1.0", "harness": "antigravity", "models": ["gemini-4-carbon"]},
                "codex": {"installed": True, "binary": "/usr/bin/codex", "version": "1.0", "harness": "codex", "models": ["gpt-6.2-astra"]},
                "grok": {
                    "installed": False,
                    "binary": None,
                    "version": "",
                    "issue": "broken_symlink",
                    "broken_path": "~/.local/bin/grok",
                    "broken_target": "~/.grok/downloads/agent-host",
                    "harness": "grok",
                    "models": [],
                },
                "dsh": {"installed": True, "binary": "/usr/bin/dsh", "version": "0.2", "harness": "dsh", "models": ["deepseek-v4-flash"]},
            }
            t0 = time.monotonic()
            with patch("harnessgrid.control.probe_local_harnesses", return_value=fake_probe):
                res = svc.run_smoke(scope="subscription_only")
            elapsed = time.monotonic() - t0

        self.assertTrue(res["ok"])
        self.assertLess(elapsed, 0.45, f"expected parallel smoke execution, took {elapsed:.2f}s")
        by_acc = {item["account_id"]: item for item in res["results"]}
        self.assertEqual(set(by_acc.keys()), {"gemini_sub", "codex_plus", "grok_build", "deepseek_direct"})
        self.assertTrue(by_acc["gemini_sub"]["ok"])
        self.assertTrue(by_acc["codex_plus"]["ok"])
        self.assertTrue(by_acc["grok_build"]["skipped"])
        self.assertEqual(by_acc["grok_build"]["reason"], "broken_symlink")
        self.assertEqual(by_acc["grok_build"]["broken_path"], "~/.local/bin/grok")
        self.assertTrue(by_acc["deepseek_direct"]["skipped"])
        self.assertEqual(by_acc["deepseek_direct"]["reason"], "metered_api_skipped")

    def test_ui_smoke_timeout_and_skip_rendering(self):
        from harnessgrid.ui_assets import load_app_html

        html = load_app_html()
        self.assertIn("request(method, params = {}, timeoutMs = 20000)", html)
        self.assertIn('{ timeoutMs: 65000 }', html)
        self.assertIn('r.reason === "broken_symlink"', html)
        self.assertIn('r.reason === "metered_api_skipped"', html)

    def test_plan_allows_explicit_metered_channel_selection(self):
        from harnessgrid.ui_assets import load_app_html

        plan = self.call("hgrid_plan", dict(goal="并行评估方案", workspace_path=str(self.work), workflow_mode="council"))
        self.assertEqual([m["route_id"] for m in plan["available_models"]], self.ids)
        stages = [r["stage_id"] for r in plan["roster"] if not r.get("skipped")]
        # Default roster stays on subscription routes; explicit metered selection is accepted on confirm
        self.assertTrue(all(r["route_id"] == self.ids[0] for r in plan["roster"] if not r.get("skipped")))
        pins = {s: (self.ids[1] if s == stages[0] else self.ids[0]) for s in stages}
        result = self.call("hgrid_ui_execute_plan", dict(
            plan_id=plan["plan_id"],
            pinned_routes=pins,
            fallback_routes={s: [] for s in stages},
        ))
        self.assertIn("task_id", result, result)
        for _ in range(200):
            status = self.call("hgrid_status", {"task_id": result["task_id"]})
            if status.get("status") in {"ready_to_apply", "completed", "failed"}:
                break
            time.sleep(0.025)
        self.assertIn(status.get("status"), {"completed", "ready_to_apply"}, str(status)[:300])

        html = load_app_html()
        self.assertIn('localText("渠道","Channel")', html)
        self.assertIn("const routes = () => (state.data.available_models || []);", html)
        self.assertIn("已包含按量计费渠道", html)
        self.assertIn('councilTitle: "并行决策"', html)
        self.assertIn('devFlowTitle: "接力实现"', html)
        self.assertIn("window._setRosterTab('council')", html)
        self.assertIn("window._setRosterTab('relay')", html)
