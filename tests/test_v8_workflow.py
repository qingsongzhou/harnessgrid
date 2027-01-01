import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path

try:
    from _env import IsolatedEnvTestCase
except ImportError:
    from tests._env import IsolatedEnvTestCase

from harnessgrid.config import ConfigError, load_config, parse_config_mapping
from harnessgrid.contracts import HarnessResponse, RouteSpec, CostMode
from harnessgrid.harnesses.mock import MockHarnessAdapter
from harnessgrid.mcp_server import HarnessGridMCPServer
from harnessgrid.router.state_db import StateDB
from harnessgrid.workflow.engine import WorkflowEngine


class WorkflowCardTest(IsolatedEnvTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.work = root / "work"
        self.work.mkdir()
        path = root / "config.toml"
        path.write_text('version = 1\n[routing]\nauto_discover_harnesses = false\ncouncil_roster_policy = "legacy"\n')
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
        self.server = HarnessGridMCPServer(cfg, db, engine=engine, config_path=path, ui_enabled=True)
        self.call = self.server._call_tool

    def test_doctor_smoke_offline_and_explicit_live_subscriptions_only(self):
        import io
        import json
        from contextlib import redirect_stdout, redirect_stderr
        from harnessgrid.cli import main

        routes = sorted(self.server.state_db.list_routes(), key=lambda r: r.cost_mode.value)
        args = ["--state-dir", str(self.work / "state"), "doctor", "--json"]
        with patch("harnessgrid.cli.load_config", return_value=self.server.config), \
             patch("harnessgrid.cli.WorkflowEngine", return_value=self.server.engine), \
             patch("harnessgrid.cli.probe_local_harnesses", return_value={"mock": {"installed": True}}) as probe, \
             patch("harnessgrid.cli.sync_discovered_routes", return_value=routes) as sync:
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main([*args, "--smoke"]), 0)
            self.assertEqual(json.loads(output.getvalue())["smoke_mode"], "offline")
            probe.assert_called_once_with(versions=False)
            self.assertFalse(sync.call_args.kwargs["persist"])
            self.assertEqual(self.calls, [])
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main([*args, "--smoke", "--live-smoke"])
            self.assertEqual(self.calls, [])
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main([*args, "--live-smoke"]), 0)
            self.assertEqual(json.loads(output.getvalue())["smoke_mode"], "live_subscription")
            self.assertEqual([req.route.cost_mode for req in self.calls], [CostMode.SUBSCRIPTION_QUOTA])
            with redirect_stdout(io.StringIO()) as route_out:
                self.assertEqual(main(["--state-dir", str(self.work / "state"), "routes", "--json"]), 0)
            routes_payload = json.loads(route_out.getvalue())
            self.assertTrue(routes_payload["ok"])
            self.assertIn("excluded", routes_payload)

    def chat(self, view, action, **args):
        return self.call("hgrid_chat_plan", dict(plan_id=view["plan_id"], action=action,
                                               preview_id=view.get("preview_id"), **args))

    def text_plan(self):
        self.server.ui_enabled = False
        return self.call("hgrid_plan", dict(goal="接力实现", workspace_path=str(self.work), workflow_mode="relay"))

    def test_local_cli_without_plugin(self):
        import contextlib
        import io
        import json
        from harnessgrid.cli import main

        def run(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(["--state-dir", str(self.work.parent / "state"),
                             "--config", str(self.work.parent / "config.toml"), *args])
            self.assertEqual(code, 0, out.getvalue())
            return json.loads(out.getvalue())

        pid = run("plan", "测试", "--workspace", str(self.work), "--mode", "council", "--json")["plan_id"]
        view = run("chat", "show", pid)
        edit = run("chat", "edit", pid, "--preview-id", view["preview_id"], "--mode", "relay")
        self.assertIn("串行接力", edit["user_message"])
        cancel = run("chat", "cancel", pid, "--preview-id", edit["preview_id"])
        self.assertEqual(cancel["status"], "cancelled")

    def test_remote_chat_on_ui_host(self):
        draft = dict(goal="评估", workspace_path=str(self.work), workflow_mode="council")
        def create(**options):
            return self.call("hgrid_chat_plan", dict(action="create", plan={**draft, **options}))
        self.assertFalse(create(execute_defaults=True)["ok"])
        view = create()
        self.assertIn("并行议会", view["user_message"])
        self.assertNotIn("_meta", next(t for t in self.server.handle_message(
            dict(id=1, method="tools/list"))["result"]["tools"] if t["name"] == "hgrid_chat_plan"))
        other = create()
        self.assertFalse(self.chat({**view, "plan_id":other["plan_id"]}, "confirm")["ok"])
        skipped = self.chat(view, "edit", pinned_routes={"analyst_c":"__skip__"})
        self.assertIn("analyst_c · 跳过", skipped["user_message"])
        restored = self.chat(skipped, "edit", pinned_routes={"analyst_c":self.ids[0]})
        self.assertIn("analyst_c · one（subscription_quota）", restored["user_message"])
        self.assertFalse(self.calls)
        result = self.chat(restored, "confirm")
        self.assertIn("task_id", result, result)
        self.join_mock_worker(self.server, result["task_id"])
        self.assertEqual({req.stage_id for req in self.calls}, {"analyst_a", "analyst_b", "analyst_c", "decision"})

    def test_concurrent_chat_confirm(self):
        from concurrent.futures import ThreadPoolExecutor
        view = self.text_plan()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.chat(view, "confirm"), range(2)))
        self.join_mock_worker(self.server, view["task_id"])
        self.assertEqual({r.get("task_id") for r in results}, {view["task_id"]}, results)
        self.assertEqual(sum(bool(r.get("replayed")) for r in results), 1)
        self.assertEqual(sum(req.stage_id == "implement" for req in self.calls), 1)

    def rpc(self, method="tools/call", **params):
        return self.server.handle_message(dict(id=1, method=method, params=params))["result"]

    def mode(self, thread=None, **changes):
        return self.rpc(name="hgrid_chat_plan", arguments=dict(action="mode", **changes),
                        _meta={"threadId": thread})["structuredContent"]

    def has_card(self, thread=None):
        tools = self.rpc("tools/list", _meta={"threadId": thread})["tools"]
        return "_meta" in next(t for t in tools if t["name"] == "hgrid_plan")

    def reconnect(self, ui=True):
        self.server = HarnessGridMCPServer(self.server.config, self.server.state_db, ui_enabled=ui)

    def test_mobile_override_and_reconnect(self):
        init = dict(clientInfo={"name": "Codex iOS"}, _meta={"conversationId": "phone"})
        self.rpc("initialize", **init)
        self.assertFalse(self.has_card())
        self.reconnect()
        self.assertFalse(self.has_card("phone"))
        self.assertTrue(self.has_card("desktop"))
        self.assertEqual(self.mode("phone", mode="plugin")["interaction"], "plugin")
        self.reconnect()
        self.rpc("initialize", **init)
        self.assertTrue(self.has_card())
        self.assertFalse(self.calls)

    def test_no_ui_cannot_enable_card(self):
        self.reconnect(False)
        self.rpc("initialize", clientInfo={"name": "terminal"}, _meta={"threadId": "plain"})
        self.assertEqual(self.mode(mode="plugin")["error"], "ui_unavailable")
        self.reconnect()
        self.assertFalse(self.has_card("plain"))
        self.assertTrue(self.has_card("other"))

    def test_invisible_card_latches_future_plans(self):
        args = dict(goal="研究 Android 手机看不到卡片的原因", workspace_path=str(self.work))
        def plan():
            return self.rpc(name="hgrid_plan", arguments=args, _meta={"threadId": "a"})["structuredContent"]
        card = plan()
        self.assertNotIn("preview_id", card)
        show = self.rpc(name="hgrid_chat_plan", arguments=dict(action="show", plan_id=card["plan_id"]),
                        _meta={"threadId": "a"})["structuredContent"]
        self.assertEqual(show["plan_id"], card["plan_id"])
        self.assertTrue(self.has_card("a"))
        self.assertTrue(self.mode("a", mode="chat")["ok"])
        self.assertEqual(plan()["interaction"], "chat")
        self.assertTrue(self.has_card("b"))
        self.assertFalse(self.has_card("a"))
        self.assertFalse(self.mode("a", mode="plugin", plan_id=card["plan_id"])["ok"])
        self.assertFalse(self.mode("a", mode="invalid")["ok"])
        self.assertFalse(self.has_card("a"))
        self.assertTrue(self.mode("a", mode="plugin")["ok"])
        self.assertNotIn("preview_id", plan())
        self.assertFalse(self.calls)

    def test_read_preview_then_native_confirm(self):
        meta = {"threadId": "desktop-native"}
        card = self.rpc(name="hgrid_plan", arguments=dict(goal="接力实现", workspace_path=str(self.work)), _meta=meta)["structuredContent"]
        show = self.rpc(name="hgrid_chat_plan", arguments=dict(action="show", plan_id=card["plan_id"]), _meta=meta)["structuredContent"]
        self.assertEqual(show["plan_id"], card["plan_id"])
        self.assertTrue(self.has_card("desktop-native"))
        stages = [row["stage_id"] for row in card["roster"]]
        args = dict(plan_id=card["plan_id"], pinned_routes=dict.fromkeys(stages, self.ids[0]), fallback_routes={stage: [] for stage in stages})
        result = self.rpc(name="hgrid_ui_execute_plan", arguments=args, _meta=meta)["structuredContent"]
        self.assertIn("task_id", result, result)
        self.join_mock_worker(self.server, result["task_id"])
        self.assertTrue(self.calls)

    @patch.dict("os.environ", {"CODEX_THREAD_ID": "env-thread"})
    def test_host_thread_and_stale_card(self):
        self.reconnect()
        self.assertTrue(self.mode(mode="chat")["ok"])
        self.reconnect()
        self.assertFalse(self.has_card("env-thread"))
        self.assertTrue(self.has_card("other-thread"))
        stale = self.server.handle_message(dict(id=1, method="tools/call",
            params=dict(name="hgrid_ui_execute_plan", arguments={})))
        self.assertEqual(stale["error"]["code"], -32601)
        self.assertFalse(self.calls)

    @patch.dict("os.environ", {"CODEX_THREAD_ID": ""})
    def test_connection_fallback_and_metadata(self):
        self.reconnect()
        self.assertEqual(self.mode(mode="chat")["scope"], "connection")
        self.assertFalse(self.has_card())
        self.reconnect()
        self.assertTrue(self.has_card())
        for key, value in (("platform", "Android"), ("cardVisible", False), ("uiSupported", False)):
            self.rpc("tools/list", _meta={"threadId": key, key: value})
            self.assertFalse(self.has_card(key))
        self.assertTrue(self.has_card())
        for path in self.server.interaction.directory.glob("*.json"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("Android", path.read_text())

    def test_text_rpc(self):
        self.server.ui_enabled = False
        def rpc(method, **params):
            return self.server.handle_message(dict(id=1, method=method, params=params))
        caps = rpc("initialize", clientInfo={"name": "unknown"}, capabilities={})["result"]["capabilities"]
        self.assertNotIn("resources", caps)
        names = [t["name"] for t in rpc("tools/list")["result"]["tools"]]
        self.assertIn("hgrid_chat_plan", names)
        self.assertFalse(any(n.startswith("hgrid_ui_") for n in names))
        self.assertIn("error", rpc("tools/call", name="hgrid_ui_execute_plan"))
        result = rpc("tools/call", name="hgrid_plan", arguments=dict(goal="测试", workspace_path=str(self.work)))
        self.assertIn("尚未执行", result["result"]["content"][0]["text"])
        self.assertFalse(self.calls)

    def test_invisible_card_switch_cancel(self):
        card = self.call("hgrid_plan", dict(goal="接力实现", workspace_path=str(self.work), workflow_mode="relay"))
        view = self.chat(card, "show")
        self.assertIn("串行接力", view["user_message"])
        edited = self.chat(view, "edit", workflow_mode="council")
        self.assertIn("并行议会", edited["user_message"])
        self.assertEqual(self.chat(view, "confirm")["error"], "stale_chat_preview")
        self.assertEqual(self.chat(edited, "cancel")["status"], "cancelled")
        self.assertEqual(self.chat(edited, "confirm")["error"], "plan_cancelled")
        self.assertFalse(self.call("hgrid_ui_execute_plan", {"plan_id": card["plan_id"]})["ok"])
        self.assertFalse(self.calls)

    def test_approved_subscription_edit_can_confirm_once(self):
        view = self.text_plan()
        sid = view["roster"][0]["stage_id"]
        edited = self.chat(view, "edit", pinned_routes={sid: self.ids[0]}, fallback_routes={sid: []})
        projected = self.server._project_llm_text_payload("hgrid_chat_plan", edited)
        self.assertEqual(projected["seat_routes"][sid], [self.ids[0]])
        self.assertFalse(edited["requires_metered_approval"])
        self.assertFalse(self.calls)
        self.assertEqual(self.chat(view, "confirm")["error"], "stale_chat_preview")
        result = self.chat(edited, "confirm")
        self.join_mock_worker(self.server, result["task_id"])
        self.assertTrue(self.calls)
        self.assertTrue(self.chat(edited, "confirm")["replayed"])

    def test_chat_edit_billing(self):
        view = self.text_plan()
        sid = view["roster"][0]["stage_id"]
        for extra in [dict(pinned_routes={sid:"invalid"}), dict(fallback_routes={sid:[self.ids[0]]}),
                      dict(fallback_routes={sid:"invalid"}), dict(pinned_routes={"bad":self.ids[1]})]:
            self.assertFalse(self.chat(view, "edit", **extra)["ok"])
        edit = self.chat(view, "edit", pinned_routes={sid:self.ids[1]}, fallback_routes={sid:[self.ids[0]]})
        self.assertEqual(edit["seat_routes"][sid], [self.ids[1], self.ids[0]])
        self.assertIn("按量计费", edit["user_message"])
        self.assertEqual(self.chat(edit, "confirm")["error"], "metered_approval_required")
        self.assertFalse(self.chat(edit, "confirm", approve_metered="true")["ok"])
        self.assertFalse(self.calls)

    def test_chat_confirm_replay(self):
        view = self.text_plan()
        self.assertEqual(self.call("hgrid_run", {})["error"], "plan_confirmation_required")
        self.assertEqual(self.chat({"plan_id":view["plan_id"]}, "confirm")["error"], "stale_chat_preview")
        self.assertFalse(self.chat(view, "confirm", pinned_routes={})["ok"])
        result = self.chat(view, "confirm")
        self.assertIn("task_id", result, result)
        self.join_mock_worker(self.server, result["task_id"])
        self.assertTrue(self.calls)
        again = self.chat(view, "confirm")
        self.assertTrue(again.get("replayed"), again)
        self.assertEqual(again["task_id"], result["task_id"])
        self.assertFalse(self.chat(view, "cancel")["ok"])

    def test_chat_invalidated_plan(self):
        from unittest.mock import patch
        from harnessgrid.security import atomic_write_json
        view = self.text_plan()
        ctl = self.server.control
        with patch.object(ctl, "_compute_config_digest", return_value="changed"):
            self.assertEqual(self.chat(view, "confirm")["error"], "config_mismatch")
        plan = ctl.load_plan(view["plan_id"])
        plan["expires_at"] = "2001-01-01T00:00:00+00:00"
        atomic_write_json(ctl.engine.runs_dir / "_plans" / (view["plan_id"] + ".json"), plan)
        self.assertEqual(self.chat(view, "show")["error"], "plan_expired")
        self.assertFalse(self.calls)

    def test_metered_backup_requires_consent(self):
        view = self.text_plan()
        stage = view["roster"][0]["stage_id"]
        edit = self.chat(view, "edit", fallback_routes={stage:[self.ids[1]]})
        self.assertEqual(self.chat(edit, "confirm")["error"], "metered_approval_required")
        clean = self.chat(edit, "edit", fallback_routes={stage:[]})
        self.assertFalse(clean["requires_metered_approval"])
        self.assertFalse(self.calls)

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
        self.join_mock_worker(self.server, result["task_id"])
        status = self.call("hgrid_status", {"task_id": result["task_id"]})
        return status

    def test_relay(self):
        status = self.execute(workflow_mode="relay")
        self.assertEqual(status["status"], "ready_to_apply", str(status)[:500])
        self.assertEqual([r.stage_id for r in self.calls], ["ui_design", "arch_design", "implement", "verify"])
        self.assertIn("result-implement", self.calls[-1].prompt)
        # Subtracting monotonic timestamps can leave a fractional rounding error.
        for request, expected in zip(self.calls, (600, 600, 1800, 600), strict=True):
            self.assertAlmostEqual(request.timeout_seconds, expected, delta=1e-6)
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
        self.join_mock_worker(self.server, result["task_id"])
        status = self.call("hgrid_status", {"task_id": result["task_id"]})
        self.assertIn(status.get("status"), {"completed", "ready_to_apply"}, str(status)[:300])

        html = load_app_html()
        self.assertIn('localText("渠道","Channel")', html)
        self.assertIn("const routes = () => (state.data.available_models || []);", html)
        self.assertIn("已包含按量计费渠道", html)
        self.assertIn('councilTitle: "并行决策"', html)
        self.assertIn('devFlowTitle: "接力实现"', html)
        self.assertIn("window._setRosterTab('council')", html)
        self.assertIn("window._setRosterTab('relay')", html)

    def test_unknown_model_and_generic_cli_failure_failover_to_backup(self):
        from harnessgrid.contracts import FailureBucket
        from harnessgrid.router.classifier import classify_failure

        c_model = classify_failure(
            exit_code=1,
            stderr='Error: Couldn\'t set model \'claude-opus-5-5\': Invalid params: "unknown model id".',
        )
        self.assertEqual(c_model.bucket, FailureBucket.FAILOVER_ROUTE)
        self.assertEqual(c_model.code, "model_unavailable")

        c_auth = classify_failure(exit_code=1, stderr="You are not authenticated.")
        self.assertEqual(c_auth.bucket, FailureBucket.FAILOVER_ROUTE)
        self.assertEqual(c_auth.code, "auth_invalid")

        from harnessgrid.harnesses.base import run_subprocess_isolated
        rc, _, err, _, timed_out = run_subprocess_isolated(["/dev/null"], cwd=self.work, env={})
        self.assertEqual(rc, 126)
        self.assertFalse(timed_out)
        c_launch = classify_failure(exit_code=rc, stderr=err)
        self.assertEqual(c_launch.bucket, FailureBucket.FAILOVER_ROUTE)
        self.assertEqual(c_launch.code, "binary_missing")

        # End-to-end failover: primary fails with unknown error, backup succeeds
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            cfg_path = root / "config.toml"
            cfg_path.write_text('version = 1\n[routing]\nauto_discover_harnesses = false\ncouncil_roster_policy = "legacy"\n')
            cfg = load_config(cfg_path)
            db = StateDB(root / "state")
            primary_a = RouteSpec("local", "mock", "acc_a", "xai", "bad-model-a", cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                                  capabilities=("reasoning", "architecture", "backend_code", "verification"))
            primary_b = RouteSpec("local", "mock", "acc_a2", "xai", "bad-model-b", cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                                  capabilities=("reasoning", "architecture", "backend_code", "verification"))
            backup = RouteSpec("local", "mock", "acc_b", "gemini", "good-model", cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                               capabilities=("reasoning", "architecture", "backend_code", "verification"))
            db.upsert_route(primary_a)
            db.upsert_route(primary_b)
            db.upsert_route(backup)
            seen = []

            def invoke(req, attempt):
                seen.append((req.stage_id, req.route.route_id))
                if req.route.route_id == backup.route_id and req.stage_id.startswith("analyst"):
                    self.assertLess(req.timeout_seconds, cfg.routing.review_timeout_seconds)
                if req.route.route_id == primary_a.route_id:
                    return HarnessResponse(exit_code=1, stdout="", stderr="unexpected CLI crash", requested_model=req.route.model)
                if req.route.route_id == primary_b.route_id:
                    raise PermissionError("not executable")
                return HarnessResponse(exit_code=0, stdout="Detailed recommendation and plan.\nVERDICT:PASS", stderr="", requested_model=req.route.model)

            eng = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(invoke)})
            srv = HarnessGridMCPServer(cfg, db, engine=eng, config_path=cfg_path, ui_enabled=True)
            call = srv._call_tool
            plan = call("hgrid_plan", dict(goal="评估方案", workspace_path=str(work), workflow_mode="council"))
            res = call("hgrid_ui_execute_plan", dict(
                plan_id=plan["plan_id"],
                pinned_routes={"analyst_a": primary_a.route_id, "analyst_b": primary_b.route_id, "analyst_c": "__skip__", "decision": backup.route_id},
                fallback_routes={"analyst_a": [backup.route_id], "analyst_b": [backup.route_id], "analyst_c": [], "decision": []},
            ))
            self.assertIn("task_id", res, res)
            self.join_mock_worker(srv, res["task_id"])
            st = call("hgrid_status", {"task_id": res["task_id"]})
            self.assertIn(st.get("status"), {"completed", "ready_to_apply"}, str(st)[:400])
            self.assertIn(("analyst_a", primary_a.route_id), seen)
            self.assertIn(("analyst_a", backup.route_id), seen)
            self.assertIn(("analyst_b", primary_b.route_id), seen)
            self.assertIn(("analyst_b", backup.route_id), seen)
            self.assertEqual(len(st["timings"]["attempts"]), 5)
            self.assertEqual(len(st["timings"]["waits"]), 2)

    def test_sync_channel_models_filters_stale_models_on_authoritative_live_probe(self):
        from unittest.mock import patch
        from harnessgrid.config import AccountConfig, GridConfig, RoutingConfig
        from harnessgrid.control import ControlService

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = GridConfig(
                accounts={
                    "grok_build": AccountConfig(
                        account_id="grok_build",
                        kind="subscription_oauth",
                        family="xai",
                        harness="grok",
                        models=("grok-4.7", "claude-opus-5-5", "gemini-4-carbon"),
                        enabled=True,
                    ),
                    "gemini_sub": AccountConfig(
                        account_id="gemini_sub",
                        kind="subscription_oauth",
                        family="gemini",
                        harness="antigravity",
                        models=("gemini-4-carbon", "custom-model"),
                        enabled=True,
                    ),
                },
                routing=RoutingConfig(auto_discover_harnesses=False),
            )
            db = StateDB(root / "state.db")
            svc = ControlService(cfg, db, engine=WorkflowEngine(cfg, db), config_path=root / "config.toml")

            with patch(
                "harnessgrid.control.discover_live_models",
                return_value={"supported": True, "ok": True, "source": "cli_live", "models": ["grok-4.7", "grok-4.6"], "error": None},
            ):
                res = svc.sync_channel_models(account_id="grok_build")
            self.assertTrue(res["ok"])
            self.assertEqual(res["discovered_models"], ["grok-4.7", "grok-4.6"])
            self.assertEqual(res["new_models"], ["grok-4.6"])
            self.assertEqual(res["removed_models"], ["claude-opus-5-5", "gemini-4-carbon"])

            with patch(
                "harnessgrid.control.discover_live_models",
                return_value={"supported": True, "ok": True, "source": "cli_live", "models": [], "error": None},
            ):
                res_empty = svc.sync_channel_models(account_id="grok_build")
            self.assertEqual(res_empty["discovered_models"], [])
            self.assertEqual(res_empty["removed_models"], ["grok-4.7", "claude-opus-5-5", "gemini-4-carbon"])

            with patch(
                "harnessgrid.control.discover_live_models",
                return_value={"supported": False, "ok": True, "source": "builtin_fallback", "models": ["gemini-4-carbon", "gemini-4-neon"], "error": None},
            ):
                res_fb = svc.sync_channel_models(account_id="gemini_sub")
            self.assertEqual(res_fb["discovered_models"], ["gemini-4-carbon", "gemini-4-neon", "custom-model"])
            self.assertEqual(res_fb["removed_models"], [])

    def test_failed_status_includes_blocker_summary_in_llm_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            cfg_path = root / "config.toml"
            cfg_path.write_text('version = 1\n[routing]\nauto_discover_harnesses = false\ncouncil_roster_policy = "legacy"\n')
            cfg = load_config(cfg_path)
            db = StateDB(root / "state")
            route = RouteSpec("local", "mock", "acc_a", "openai", "m1", cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                              capabilities=("reasoning", "architecture", "backend_code", "verification"))
            db.upsert_route(route)

            def invoke(req, attempt):
                return HarnessResponse(exit_code=1, stdout="", stderr="fatal model failure", requested_model=req.route.model)

            eng = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(invoke)})
            srv = HarnessGridMCPServer(cfg, db, engine=eng, config_path=cfg_path, ui_enabled=True)
            plan = srv._call_tool("hgrid_plan", dict(goal="评估", workspace_path=str(work), workflow_mode="council"))
            res = srv._call_tool("hgrid_ui_execute_plan", dict(
                plan_id=plan["plan_id"],
                pinned_routes={"analyst_a": route.route_id, "analyst_b": route.route_id, "analyst_c": "__skip__", "decision": route.route_id},
                fallback_routes={"analyst_a": [], "analyst_b": [], "analyst_c": [], "decision": []},
            ))
            self.join_mock_worker(srv, res["task_id"])
            st = srv._call_tool("hgrid_status", {"task_id": res["task_id"]})
            self.assertEqual(st.get("status"), "failed")
            llm_view = srv._project_llm_text_payload("hgrid_status", st)
            self.assertNotIn("events", llm_view)
            self.assertIn("blocker", llm_view)
            self.assertTrue(llm_view["blocker"].get("user_message") or llm_view["blocker"].get("detail_excerpt"))
            self.assertIn("fatal model failure", llm_view["blocker"].get("detail_excerpt") or "")
