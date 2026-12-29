"""M6 unit tests: v0.2 ControlService, Surgical TOML Patcher, SEP-1865 MCP App & Antigravity Plugin."""

from __future__ import annotations

import json
import stat
import tempfile
import unittest

try:
    from _env import IsolatedEnvTestCase
except ImportError:
    from tests._env import IsolatedEnvTestCase
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from harnessgrid.config import GridConfig, RoutingConfig, load_config
from harnessgrid.connect import connect_local_hosts
from harnessgrid.control import ControlService, SurgicalTomlPatcher, enforce_response_size_guard
from harnessgrid.contracts import CostMode, HarnessRequest, HarnessResponse, ModelTier, RouteSpec
from harnessgrid.harnesses.mock import MockHarnessAdapter
from harnessgrid.mcp_server import HarnessGridMCPServer
from harnessgrid.router.state_db import StateDB
from harnessgrid.ui_assets import APP_HTML_MIME, APP_HTML_URI
from harnessgrid.workflow.engine import WorkflowEngine


class TestM6PluginMCPApp(IsolatedEnvTestCase):
    def test_desktop_plugin_pins_only_installed_release_runtime(self):
        from harnessgrid.connect import mcp_config_snippet

        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"PYTHONPATH": "unrelated"}):
            root = Path(tmp).resolve()
            for folder in (root / "release-example" / "runtime", root / "src"):
                with patch("harnessgrid.connect.__file__", str(folder / "harnessgrid" / "connect.py")):
                    server = mcp_config_snippet(include_plugin_tools=True)["mcpServers"]["harnessgrid"]
                    self.assertEqual(server["env"]["HGRID_MCP_UI"], "auto")
                    self.assertEqual(server["env"].get("PYTHONPATH"), str(folder) if folder.name == "runtime" else None)

    def test_explicit_delivery_and_status_detail(self):
        from harnessgrid.control import decision_summary

        report = (
            "OUTCOME: SYNTHESIZE\n关键依据：报告A和报告B" + "证据" * 1300
            + "\n## 结论\n- **最终交付（限定三句话）**：\n"
            + "  1. `unittest` 内置。\n  2. **pytest** 可以使用函数。\n  3. 两者可共存。\n"
            + "- **额外建议**：请继续阅读。\n## 关键依据\n更多内容"
        )
        summary = decision_summary(report)
        generic = "OUTCOME: DEFER\n关键依据：尚缺记录。\n下一步：请核对`原文`。"
        self.assertTrue(decision_summary(generic).startswith("OUTCOME: DEFER\n下一步：请核对原文。"))
        self.assertEqual(decision_summary(generic, 28), "OUTCOME: DEFER\n下一步：请核对原文。\n…")
        self.assertEqual(
            decision_summary("## 最终交付\n请参考[官方文档](https://example.com/docs)。"),
            "请参考官方文档。",
        )
        self.assertEqual(summary, "1. unittest 内置。\n2. pytest 可以使用函数。\n3. 两者可共存。")
        self.assertEqual(decision_summary("## 最终交付\n第一句。" + "长" * 60, 20), "第一句。\n…")
        with tempfile.TemporaryDirectory() as tmp:
            server = HarnessGridMCPServer(GridConfig(), StateDB(Path(tmp)), ui_enabled=True)
            plan = server._project_llm_text_payload("hgrid_plan", {"risk_notices": ["同家族"]})
            self.assertIn("请在卡片", plan["user_message"])
            self.assertEqual(plan["risk_notices"], ["同家族"])
            payload = {"status": "completed", "council_decision_markdown": report,
                       "council_decision_summary": summary, "council_progress": {"switched": ["decision"]}}
            slim = server._project_llm_text_payload("hgrid_status", payload)
            self.assertEqual(slim["outcome"], "SYNTHESIZE")
            self.assertEqual(slim["council_progress"]["switched"], ["decision"])
            self.assertNotIn("council_decision_markdown", slim)
            full = server._project_llm_text_payload("hgrid_status", payload, include_report=True)
            self.assertEqual(full["council_decision_markdown"], report)
            self.assertNotIn("council_decision_summary", full)

    def test_token_efficiency_p0_p1_p2_overhaul(self) -> None:
        from dataclasses import replace
        from threading import Event

        from harnessgrid.contracts import StageRequirement
        from harnessgrid.harnesses import build_clean_subprocess_env, default_adapter_registry
        from harnessgrid.mcp_server import INTERACTIVE_CORE_TOOLS
        from harnessgrid.ui_assets import load_app_html
        from harnessgrid.workflow.engine import _cap_tail

        html = load_app_html()
        self.assertIn('reportOnce(res.task_id + "/start"', html)
        self.assertIn('sendMessage(t("completeChat"', html)
        self.assertIn("state.notifyChatTaskId === taskId", html)
        self.assertIn("window._planApplyLightPreset =", html)
        self.assertEqual(INTERACTIVE_CORE_TOOLS, ("hgrid_plan", "hgrid_status"))
        self.assertTrue(_cap_tail("x" * 15000 + "error").endswith("x" * 11995 + "error"))
        self.assertLess(len(_cap_tail("x" * 15000)), 12100)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "ws"
            work.mkdir()
            path = root / "config.toml"
            path.write_text('version = 1\n[routing]\nauto_discover_harnesses = false\ncouncil_roster_policy = "legacy"\n')
            cfg = load_config(path)
            db = StateDB(root / "state")
            a = RouteSpec("local", "mock", "a", "alpha", "one", capabilities=("reasoning", "architecture"))
            b = replace(a, account_id="b", family="beta", model="two")
            api = replace(b, account_id="api", cost_mode=CostMode.METERED_API)
            db.upsert_route(a)
            db.upsert_route(b)
            srv = HarnessGridMCPServer(cfg, db, config_path=path, ui_enabled=True)
            stage = StageRequirement("decision", "architect", avoid_accounts=("a",))
            rank = srv.engine.selector.rank_routes
            ranked = rank(stage, [a, b, api])
            self.assertEqual([x.route for x in ranked], [b, a, api])
            self.assertEqual(ranked[1].breakdown["account_spread"], -6.0)
            self.assertEqual(rank(stage, [a, api])[0].breakdown["account_spread"], 0.0)

            adapters = default_adapter_registry()
            self.assertEqual(adapters["grok"].command_template[-3:], ("--no-subagents", "-p", "{prompt}"))
            with patch("harnessgrid.harnesses.codex.run_subprocess_isolated", return_value=(0, "", "", 1, False)) as run:
                adapters["codex"].invoke(HarnessRequest("task", "stage", a, "prompt", work))
                self.assertEqual(run.call_args.args[0][2:4], ["-c", "mcp_servers={}"])
            self.assertEqual(build_clean_subprocess_env()["HGRID_CHILD_WORKER"], "1")
            with patch.dict("os.environ", HGRID_CHILD_WORKER="1"):
                self.assertEqual(srv._tools_for_client(), [])

            entered = Event()
            release = Event()
            requests = {}

            def invoke(req, _adapter):
                requests[req.stage_id] = req
                entered.set()
                release.wait(5)
                return HarnessResponse(exit_code=0, stdout=f"analysis:{req.stage_id}", stderr="", requested_model=req.route.model)

            srv.engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(invoke)})
            srv.control.engine = srv.engine

            def call(name, **args):
                return srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                           "params": {"name": name, "arguments": args}})["result"]

            plan = call("hgrid_plan", goal="Review the design", workspace_path=str(work), playbook="council_decision")
            full = plan["structuredContent"]
            self.assertTrue(full["available_models"])
            summary = plan["content"][0]["text"]
            self.assertLess(len(summary.encode()), 600)
            self.assertNotIn("available_models", summary)
            self.assertIn("one short confirmation sentence", full["host_instruction"])
            self.assertIn("Do not repeat", summary)
            from harnessgrid.mcp_server import TOOLS_MANIFEST
            tool = next(t for t in TOOLS_MANIFEST if t["name"] == "hgrid_plan")
            self.assertIn(full["host_instruction"], tool["description"])
            pid = full["plan_id"]
            started = call("hgrid_ui_execute_plan", plan_id=pid, pinned_routes={"analyst_c": "__skip__"})
            tid = started["structuredContent"]["task_id"]
            worker = srv._launches[tid]
            try:
                self.assertTrue(entered.wait(3))
                running = call("hgrid_status", task_id=tid)
                summary = running["content"][0]["text"]
                self.assertEqual(json.loads(summary)["status"], "running")
                self.assertLess(len(summary.encode()), 500)
                self.assertNotIn("events", summary)
                self.assertIn("events", running["structuredContent"])
                self.assertTrue(call("hgrid_wait", task_id=pid, timeout_seconds=0.05)["structuredContent"]["timed_out"])
            finally:
                release.set()
            done = call("hgrid_wait", task_id=pid, timeout_seconds=5, poll_interval_ms=20)
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            result = done["structuredContent"]
            self.assertFalse(result["timed_out"])
            self.assertEqual(result["status"], "completed", result)
            self.assertNotIn("events", json.loads(done["content"][0]["text"]))
            self.assertTrue(requests["decision"].pure_reasoning)
            self.assertEqual(requests["decision"].cwd.name, "_synthesis_cwd")
            self.assertFalse(requests["analyst_a"].pure_reasoning)
            self.assertIn("1,800 words", requests["analyst_a"].prompt)

    def test_surgical_toml_patcher_preserves_comments_enforces_whitelist_etag_and_backups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                "# User custom header comment\n"
                "version = 1\n\n"
                "[routing]\n"
                "mode = \"auto\"\n"
                "strategy = \"balanced\"\n"
                "prefer_subscription_over_metered = true # keep my inline comment\n"
                "preferred_families = [\"gemini\", \"openai\"]\n\n"
                "[accounts.deepseek_direct]\n"
                "kind = \"metered_api\"\n"
                "family = \"deepseek\"\n"
                "harness = \"dsh\"\n"
                "secret_uri = \"env://DEEPSEEK_API_KEY\"\n"
                "daily_budget = 30.0\n"
                "enabled = true\n",
                encoding="utf-8",
            )
            patcher = SurgicalTomlPatcher(cfg_path)
            etag1 = patcher.compute_etag()

            # 1. Reject non-whitelisted keys (e.g. secret_uri tampering)
            bad = patcher.apply_patch(expected_etag=etag1, patch={"secret_uri": "env://HACKED"})
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["error"], "non_whitelisted_patch_keys")

            # 2. Reject stale etag
            stale = patcher.apply_patch(
                expected_etag="wrong_etag",
                patch={"prefer_subscription_over_metered": False},
            )
            self.assertFalse(stale["ok"])
            self.assertEqual(stale["error"], "etag_conflict")

            # 3. Valid whitelist patch preserves comments, updates values, adds chains, creates 0600 backup
            ok = patcher.apply_patch(
                expected_etag=etag1,
                patch={
                    "prefer_subscription_over_metered": False,
                    "preferred_families": ["openai", "gemini"],
                    "account_enabled": {"deepseek_direct": False},
                    "council_chains": {"analyst_a": ["gemini-4-carbon", "claude-opus-5-5"]},
                },
            )
            self.assertTrue(ok["ok"], msg=ok)
            self.assertNotEqual(ok["new_etag"], etag1)
            self.assertIsNotNone(ok["backup_id"])

            updated_text = cfg_path.read_text(encoding="utf-8")
            self.assertIn("# User custom header comment", updated_text)
            self.assertIn("# keep my inline comment", updated_text)
            loaded = load_config(cfg_path)
            self.assertFalse(loaded.routing.prefer_subscription_over_metered)
            self.assertEqual(loaded.routing.preferred_families, ("openai", "gemini"))
            self.assertFalse(loaded.accounts["deepseek_direct"].enabled)
            self.assertEqual(
                loaded.routing.council_chains["analyst_a"],
                ("gemini-4-carbon", "claude-opus-5-5"),
            )

            # Verify 0600 rolling backup & redacted read
            bfile = cfg_path.parent / "backups" / ok["backup_id"]
            self.assertTrue(bfile.is_file())
            self.assertEqual(stat.S_IMODE(bfile.stat().st_mode), 0o600)
            redacted = patcher.read_redacted_text()
            self.assertNotIn("env://DEEPSEEK_API_KEY", redacted)
            self.assertIn("[REDACTED_SECRET_URI]", redacted)

    @patch.dict("os.environ", {"CODEX_THREAD_ID": ""})  # Independent clients, no shared conversation.
    def test_mcp_sep1865_resources_dynamic_tool_filtering_and_app_only_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = StateDB(root / "state")
            cfg_path = root / "config.toml"
            cfg_path.write_text("version = 1\n\n[routing]\nmode = \"auto\"\n", encoding="utf-8")
            cfg = load_config(cfg_path)

            # Pure-text hosts also support blocking waits.
            plain_mcp = HarnessGridMCPServer(cfg, db, config_path=cfg_path, ui_enabled=False)
            plain_mcp.handle_message(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "codex-cli"}}}
            )
            plain_tools = plain_mcp.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
            self.assertEqual(len(plain_tools), 8)
            self.assertTrue(all(not t["name"].startswith("hgrid_ui_") for t in plain_tools))

            # UI-capable hosts also see app tools and resources.
            ui_mcp = HarnessGridMCPServer(cfg, db, config_path=cfg_path)
            init_resp = ui_mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {"name": "antigravity"},
                        "capabilities": {"experimental": {"mcp-app-ui": {}}},
                    },
                }
            )
            self.assertIn("resources", init_resp["result"]["capabilities"])
            ui_tools = ui_mcp.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
            self.assertEqual(len(ui_tools), 16)
            by_name = {t["name"]: t for t in ui_tools}
            self.assertNotIn("_meta", by_name["hgrid_status"])
            self.assertNotIn("hgrid_start_council", by_name)
            self.assertEqual(by_name["hgrid_plan"]["_meta"]["ui"]["resourceUri"], APP_HTML_URI)
            self.assertNotIn("hgrid_run", by_name)
            self.assertEqual(by_name["hgrid_ui_execute_plan"]["_meta"]["ui"]["visibility"], ["app"])
            self.assertEqual(by_name["hgrid_ui_patch_config"]["_meta"]["ui"]["visibility"], ["app"])
            self.assertEqual(
                by_name["hgrid_ui_open_console"]["_meta"]["com.google.antigravity/ui"]["entrypoints"][0]["type"],
                "global",
            )

            # 3. resources/list & resources/read return single-file HTML < 10 MiB
            res_list = ui_mcp.handle_message({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})["result"]["resources"]
            self.assertEqual(res_list[0]["uri"], APP_HTML_URI)
            self.assertEqual(res_list[0]["mimeType"], APP_HTML_MIME)
            res_read = ui_mcp.handle_message(
                {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": APP_HTML_URI}}
            )["result"]["contents"][0]
            self.assertIn("ui/initialize", res_read["text"])
            self.assertLess(len(res_read["text"].encode("utf-8")), 10 * 1024 * 1024)

            # Codex advertises the standard extension and reads the OpenAI display preference.
            codex_mcp = HarnessGridMCPServer(cfg, db, config_path=cfg_path)
            codex_mcp.handle_message(
                {
                    "id": 1, "method": "initialize",
                    "params": {
                        "clientInfo": {"name": "codex-cli"},
                        "capabilities": {"extensions": {"io.modelcontextprotocol/ui": {}}},
                    },
                }
            )
            codex_tools = codex_mcp.handle_message({"id": 2, "method": "tools/list"})["result"]["tools"]
            codex_by_name = {tool["name"]: tool for tool in codex_tools}
            plan_meta = codex_by_name["hgrid_plan"]["_meta"]
            self.assertEqual(plan_meta["ui"]["resourceUri"], res_read["uri"])
            self.assertEqual(plan_meta["openai/ui"]["preferredModelDisplayMode"], "inline")
            for name in ("hgrid_ui_execute_plan", "hgrid_ui_poll_events"):
                self.assertEqual(codex_by_name[name]["_meta"]["ui"]["visibility"], ["app"])

            # 4. Entrypoint `{}` empty-arg launch succeeds cleanly
            console_resp = ui_mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "hgrid_ui_open_console", "arguments": {}},
                }
            )["result"]
            self.assertFalse(console_resp["isError"])
            self.assertEqual(console_resp["structuredContent"]["view"], "console")

            # 5. ResponseSizeGuard enforces 512 KiB hard ceiling
            huge = enforce_response_size_guard({"blob": "x" * (600 * 1024)})
            self.assertFalse(huge["ok"])
            self.assertEqual(huge["error"], "response_payload_too_large")

    def test_chunked_artifact_reader_and_antigravity_plugin_connect_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "ws"
            work.mkdir()
            db = StateDB(root / "state")
            route = RouteSpec(
                node="local",
                harness="mock",
                account_id="sub1",
                family="gemini",
                model="gemini-4-carbon",
                tier=ModelTier.FLAGSHIP,
                capabilities=("reasoning", "architecture"),
                cost_mode=CostMode.SUBSCRIPTION_QUOTA,
            )
            db.upsert_route(route)
            cfg = GridConfig(routing=RoutingConfig(mode="auto", council_roster_policy="legacy"))

            big_text = "SECTION_START\n" + ("B" * 4000) + "\nSECTION_END"
            engine = WorkflowEngine(
                cfg,
                db,
                adapters={
                    "mock": MockHarnessAdapter(
                        lambda req, _a: HarnessResponse(
                            exit_code=0,
                            stdout=big_text,
                            stderr="",
                            requested_model=req.route.model,
                        )
                    )
                },
            )
            res = engine.run_task(goal="Big council", workspace_path=work, playbook_id="council_decision")
            self.assertEqual(res["status"], "completed")

            ctrl = ControlService(cfg, db, engine=engine, config_path=root / "config.toml")
            c1 = ctrl.read_artifact(task_id=res["task_id"], artifact="decision", offset_bytes=0, max_bytes=2048)
            self.assertTrue(c1["ok"])
            self.assertFalse(c1["eof"])
            c2 = ctrl.read_artifact(
                task_id=res["task_id"], artifact="decision", offset_bytes=c1["next_offset"], max_bytes=4096
            )
            self.assertTrue(c2["ok"])
            self.assertTrue(c2["eof"])
            self.assertIn("SECTION_END", c1["chunk_utf8"] + c2["chunk_utf8"])

            # Antigravity plugin install & clean uninstall
            fake_home = root / "home"
            fake_home.mkdir()
            inst = connect_local_hosts(home_dir=fake_home, target="antigravity-plugin")
            self.assertTrue(inst["ok"])
            pdir = fake_home / ".gemini" / "config" / "plugins" / "harnessgrid"
            self.assertTrue((pdir / "plugin.json").is_file())
            self.assertTrue((pdir / "mcp_config.json").is_file())
            self.assertTrue((pdir / "skills" / "harnessgrid" / "SKILL.md").is_file())
            self.assertTrue((pdir / "assets" / "logo.svg").is_file())

            uninst = connect_local_hosts(home_dir=fake_home, target="antigravity-plugin", uninstall=True)
            self.assertTrue(uninst["ok"])
            self.assertFalse(pdir.exists())

    def test_plugin_preserves_files_and_recovers_after_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()

            def connect(**options):
                return connect_local_hosts(home_dir=home, target="antigravity-plugin", **options)["actions"][0]

            plugin = Path(connect()["path"])
            extra = plugin / "skills/notes.txt"
            extra.write_text("keep")
            (plugin / "plugin.json").write_text("custom")
            universal = home / ".agents/skills/harnessgrid/SKILL.md"
            universal.parent.mkdir(parents=True)
            universal.write_text("external")
            with patch("harnessgrid.connect._write_atomic", side_effect=OSError("interrupted")):
                with self.assertRaises(OSError):
                    connect()
            self.assertEqual((plugin / "plugin.json").read_text(encoding="utf-8"), "custom")

            from harnessgrid.connect import _write_atomic as real_write_atomic

            calls = {"n": 0}

            def fail_on_second(path, text):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError("mid-update failure")
                return real_write_atomic(path, text)

            with patch("harnessgrid.connect._write_atomic", side_effect=fail_on_second):
                with self.assertRaises(OSError):
                    connect()
            # First file written before mid-update failure must be rolled back to prior state
            self.assertEqual((plugin / "plugin.json").read_text(encoding="utf-8"), "custom")

            backup = Path(connect()["backup"])
            self.assertEqual((backup / "plugin.json").read_text(encoding="utf-8"), "custom")
            self.assertFalse((plugin / "skills/harnessgrid/SKILL.md").exists())
            self.assertEqual(extra.read_text(encoding="utf-8"), "keep")
            with patch.object(Path, "unlink", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    connect(uninstall=True)
            connect(uninstall=True)
            self.assertEqual(extra.read_text(encoding="utf-8"), "keep")
            self.assertEqual(connect(uninstall=True)["action"], "skip_unmanaged")

    def test_standalone_console_requires_token(self):
        import threading
        import urllib.error
        import urllib.request
        from harnessgrid.server.console import create_console_server

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = GridConfig(routing=RoutingConfig(auto_discover_harnesses=False))
            db = StateDB(root / "state")
            control = ControlService(cfg, db, config_path=root / "config.toml")
            server, origin, token = create_console_server(control, 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with self.assertRaises(urllib.error.HTTPError) as no_tok:
                    urllib.request.urlopen(f"{origin}/")
                self.assertEqual(no_tok.exception.code, 403)
                no_tok.exception.close()

                with urllib.request.urlopen(f"{origin}/?token={token}") as resp:
                    body = resp.read().decode("utf-8")
                    self.assertEqual(resp.status, 200)
                    self.assertIn(f'data-console-token="{token}"', body)

                req_no_tok = urllib.request.Request(
                    f"{origin}/hgrid_ui_open_console",
                    data=b"{}",
                    headers={"Content-Type": "application/json", "Origin": origin},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as post_no_tok:
                    urllib.request.urlopen(req_no_tok)
                self.assertEqual(post_no_tok.exception.code, 403)
                post_no_tok.exception.close()

                req_ok = urllib.request.Request(
                    f"{origin}/hgrid_ui_open_console",
                    data=b"{}",
                    headers={
                        "Content-Type": "application/json",
                        "Origin": origin,
                        "X-HGrid-Token": token,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req_ok) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(resp.status, 200)
                    self.assertTrue(payload["ok"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_dual_host_tool_contracts_versions_and_universal_skill_sync(self) -> None:
        import re
        import tomllib
        from harnessgrid import __version__
        from harnessgrid.connect import MANAGED_MARKER, mcp_config_snippet
        from harnessgrid.mcp_server import INTERACTIVE_LAZY_UI_TOOLS, HarnessGridMCPServer
        from harnessgrid.ui_assets import load_app_html

        root = Path(__file__).resolve().parents[1]
        pyproject_ver = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
        self.assertEqual(pyproject_ver, __version__)
        html = load_app_html()
        self.assertIn(__version__, html)
        self.assertFalse(re.search(r"0\.2\.[0-9]+(?:a|b|rc)[0-9]+", html.replace(__version__, "")))

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            cfg = GridConfig(routing=RoutingConfig(auto_discover_harnesses=False))
            db = StateDB(home / "state")

            # 1. Layered tool contract: eager subset of model-visible UI tools; diff == explicit lazy UI tools
            ui_srv = HarnessGridMCPServer(cfg, db, config_path=home / "config.toml", ui_enabled=True)
            ui_tools = ui_srv._tools_for_client()
            model_visible = {
                t["name"] for t in ui_tools
                if (t.get("_meta") or {}).get("ui", {}).get("visibility") != ["app"]
            }
            eager_tools = set(mcp_config_snippet(include_plugin_tools=True)["mcpServers"]["harnessgrid"]["tools"].keys())
            self.assertTrue(eager_tools.issubset(model_visible))
            self.assertEqual(model_visible - eager_tools, set(INTERACTIVE_LAZY_UI_TOOLS))
            self.assertNotIn("hgrid_run", model_visible)
            self.assertNotIn("hgrid_start_council", model_visible)

            # 2. Pure terminal client (antigravity-cli) must stay in text mode and expose hgrid_run
            with patch.dict("os.environ", {"HGRID_MCP_UI": "auto"}):
                cli_srv = HarnessGridMCPServer(cfg, db, config_path=home / "config.toml")
                cli_srv.handle_message({
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"clientInfo": {"name": "antigravity-cli"}},
                })
                self.assertFalse(cli_srv.ui_enabled)
                cli_names = {t["name"] for t in cli_srv._tools_for_client()}
                self.assertIn("hgrid_run", cli_names)

            # 3. Stale managed universal skill is auto-synced; stale unmanaged universal skill warns
            univ_dir = home / ".agents/skills/harnessgrid"
            univ_dir.mkdir(parents=True)
            univ_skill = univ_dir / "SKILL.md"
            univ_skill.write_text("stale unmanaged content", encoding="utf-8")
            res_warn = connect_local_hosts(home_dir=home, target="antigravity-plugin")["actions"][0]
            self.assertIn("warning", res_warn)
            self.assertEqual(univ_skill.read_text(encoding="utf-8"), "stale unmanaged content")

            (univ_dir / MANAGED_MARKER).write_text("managed_by=harnessgrid\ninstalled_at=20260101\n", encoding="utf-8")
            res_sync = connect_local_hosts(home_dir=home, target="antigravity-plugin")["actions"][0]
            self.assertEqual(res_sync.get("universal_skill_sync"), "updated")
            self.assertNotIn("warning", res_sync)
            self.assertIn("hgrid_plan", univ_skill.read_text(encoding="utf-8"))

    def test_cross_family_verifier_security_regressions(self) -> None:
        """Regression tests for array-of-tables boundary, strict UI ext matching, wire-size cap & error redaction."""
        from harnessgrid.control import MAX_MCP_PAYLOAD_BYTES, _patch_section_key
        from harnessgrid.mcp_server import _client_supports_ui
        import tomllib

        # 1. [[plugins]] array-of-tables must terminate [routing] section cleanly
        sample = '[routing]\nmode = "auto"\n[[plugins]]\nname = "demo"\n'
        patched = _patch_section_key(sample, "routing", "enforce_cross_family_review", "true")
        parsed = tomllib.loads(patched)
        self.assertTrue(parsed["routing"]["enforce_cross_family_review"])
        self.assertNotIn("enforce_cross_family_review", parsed["plugins"][0])

        # 2. Unrelated extension containing substring "ui" (like "example/build") must NOT enable UI
        self.assertFalse(_client_supports_ui({"capabilities": {"extensions": {"example/build": {}}}}))
        self.assertTrue(_client_supports_ui({"capabilities": {"extensions": {"io.modelcontextprotocol/ui": {}}}}))

        # 3. 300 KiB payload in both content + structuredContent stays strictly <= 512 KiB wire cap; errors redacted
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = StateDB(root / "state")
            cfg = GridConfig(routing=RoutingConfig(mode="auto"))
            srv = HarnessGridMCPServer(cfg, db, ui_enabled=True)
            srv._call_tool = lambda *_a, **_kw: {"ok": True, "view": "run", "blob": "x" * (300 * 1024)}  # type: ignore[method-assign]
            resp = srv.handle_message({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "hgrid_status", "arguments": {}}})
            wire_bytes = len((json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
            self.assertLessEqual(wire_bytes, MAX_MCP_PAYLOAD_BYTES)

            def _boom(*_a: object, **_kw: object) -> dict:
                raise RuntimeError("Upstream failed with key sk-secret1234567890abcdef123456")

            srv._call_tool = _boom  # type: ignore[method-assign]
            err_resp = srv.handle_message({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "hgrid_status", "arguments": {}}})
            err_text = err_resp["result"]["content"][0]["text"]
            self.assertNotIn("sk-secret1234567890abcdef123456", err_text)

    def test_plan_card_and_zero_token_execute_plan_with_single_run_override(self) -> None:
        """hgrid_plan -> hgrid_ui_execute_plan applies single-run pinned_routes without mutating config.toml."""
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "ws"
            work.mkdir()
            db = StateDB(root / "state")
            cfg_path = root / "config.toml"
            original_toml = 'version = 1\n\n[routing]\nmode = "auto"\ncouncil_roster_policy = "legacy"\n'
            cfg_path.write_text(original_toml, encoding="utf-8")
            cfg = load_config(cfg_path)

            r_gem = RouteSpec(
                node="local",
                harness="mock",
                account_id="sub_gem",
                family="gemini",
                model="gemini-4-carbon",
                tier=ModelTier.FLAGSHIP,
                capabilities=("reasoning", "architecture"),
                cost_mode=CostMode.SUBSCRIPTION_QUOTA,
            )
            r_oai = RouteSpec(
                node="local",
                harness="mock",
                account_id="sub_oai",
                family="openai",
                model="gpt-6.2-sol",
                tier=ModelTier.FLAGSHIP,
                capabilities=("reasoning", "architecture"),
                cost_mode=CostMode.SUBSCRIPTION_QUOTA,
            )
            db.upsert_route(r_gem)
            db.upsert_route(r_oai)

            seen_models: dict[str, str] = {}

            def _mock_exec(req: HarnessRequest, _a: object) -> HarnessResponse:
                seen_models[req.stage_id] = req.route.model
                return HarnessResponse(exit_code=0, stdout=f"ok:{req.route.model}", stderr="", requested_model=req.route.model)

            engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(_mock_exec)})
            srv = HarnessGridMCPServer(cfg, db, config_path=cfg_path, ui_enabled=True)
            srv.engine = engine
            srv.control.engine = engine

            # 1. hgrid_plan returns view="plan" with plan_id & proposed roster
            plan_resp = srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "hgrid_plan",
                        "arguments": {
                            "goal": "Compare SQLite vs DuckDB",
                            "workspace_path": str(work),
                            "playbook": "council_decision",
                        },
                    },
                }
            )["result"]
            self.assertFalse(plan_resp["isError"])
            sc = plan_resp["structuredContent"]
            self.assertEqual(sc["view"], "plan")
            self.assertTrue(sc["plan_id"].startswith("pln_"))
            self.assertEqual(len(sc["roster"]), 4)

            # 2. hgrid_ui_execute_plan overrides decision route for THIS run only
            exec_resp = srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "hgrid_ui_execute_plan",
                        "arguments": {
                            "plan_id": sc["plan_id"],
                            "pinned_routes": {"decision": r_oai.route_id},
                            "save_as_global_default": False,
                        },
                    },
                }
            )["result"]
            self.assertFalse(exec_resp["isError"])
            run_sc = exec_resp["structuredContent"]
            self.assertEqual(run_sc["view"], "run")
            task_id = run_sc["task_id"]

            self.join_mock_worker(srv, task_id)
            t = db.get_task(task_id)
            self.assertIsNotNone(t)
            self.assertEqual(t["status"], "completed")
            self.assertEqual(seen_models.get("decision"), "gpt-6.2-sol")

            progress = srv.handle_message(
                {
                    "id": 3, "method": "tools/call",
                    "params": {
                        "name": "hgrid_ui_poll_events",
                        "arguments": {"task_id": task_id, "after_seq": 0, "limit": 50},
                    },
                }
            )["result"]["structuredContent"]
            self.assertEqual(progress["status"], "completed")
            self.assertTrue(progress["events"])
            self.assertGreater(progress["next_seq"], 0)

            # Global config.toml must remain completely untouched
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), original_toml)

    def test_release_readiness_confirmed_order_and_valid_reviews_on_both_hosts(self) -> None:
        """Both UI hosts share the confirmation, ordered failover and review quorum."""

        for host in ("codex", "antigravity"):
            with self.subTest(host=host), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                workspace = root / "workspace"
                workspace.mkdir()
                db = StateDB(root / "state")
                cfg = GridConfig(routing=RoutingConfig(auto_discover_harnesses=False, council_roster_policy="legacy"))
                models = ("primary", "backup-one", "backup-two", "outside-plan", "review-b", "review-c", "decision")
                routes = {}
                for model in models:
                    route = RouteSpec(
                        node="local", harness="mock", account_id=model, family=model, model=model,
                        tier=ModelTier.FLAGSHIP, capabilities=("reasoning", "architecture"),
                        cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                    )
                    db.upsert_route(route)
                    routes[model] = route.route_id
                calls = []

                def invoke(req: HarnessRequest, _account: object) -> HarnessResponse:
                    model = req.route.model
                    calls.append((req.stage_id, model))
                    if req.stage_id.startswith("analyst_"):
                        self.assertIn("A 看安装，B 看运行，C 看交付", req.prompt)
                        self.assertIn("follow your assigned scope", req.prompt)
                        self.assertIn(f"Your seat is {req.stage_id}", req.prompt)
                    if model in ("primary", "backup-two"):
                        error = ("You've hit your usage limit: Switch to a different model."
                                 if model == "primary" else "429 rate limit")
                        return HarnessResponse(exit_code=1, stdout="", stderr=error, requested_model=model)
                    if model == "decision":
                        self.assertIn("wheel 安装验收", req.prompt)
                        self.assertIn("发布前历史审查", req.prompt)
                        self.assertNotIn('"stage_id": "analyst_c", "report"', req.prompt)
                    report = {
                        "backup-one": "暂缓公开，先完成 wheel 安装验收。",
                        "review-b": "补齐发布前历史审查。",
                        "review-c": " \n ",
                        "decision": (
                            "# 开源发布准备评估\n"
                            "## 发布判断\n暂缓公开\n"
                            "## 主要原因\n- 缺少干净环境 wheel 安装验收\n- 需补齐发布前 Git 历史审查\n"
                            "## 下一步\n1. 跑通干净环境安装盲测\n2. 完成历史审计后再公开发布"
                        ),
                    }[model]
                    return HarnessResponse(exit_code=0, stdout=report, stderr="", requested_model=model)

                engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(invoke)})
                server = HarnessGridMCPServer(cfg, db, engine=engine, config_path=root / "config.toml")
                server.handle_message({
                    "id": 1, "method": "initialize",
                    "params": {"clientInfo": {"name": host}, "capabilities": {
                        "extensions": {"io.modelcontextprotocol/ui": {}},
                    }},
                })
                args = {
                    "goal": "评估 HarnessGrid 开源发布准备，A 看安装，B 看运行，C 看交付",
                    "workspace_path": str(workspace),
                    "playbook": "council_decision",
                    "pinned_routes": {
                        "analyst_a": routes["primary"], "analyst_b": routes["review-b"],
                        "analyst_c": routes["review-c"], "decision": routes["decision"],
                    },
                }
                plan = server._call_tool("hgrid_plan", args)
                self.assertEqual(server._call_tool("hgrid_run", args)["error"], "plan_confirmation_required")
                with db.read_conn() as conn:
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
                self.assertEqual(calls, [])

                confirm = {"plan_id": plan["plan_id"], "fallback_routes": {
                    "analyst_a": [routes["backup-two"], routes["backup-one"]],
                }}
                with ThreadPoolExecutor(max_workers=2) as pool:
                    starts = list(pool.map(lambda _: server._call_tool("hgrid_ui_execute_plan", confirm), range(2)))
                task_id = starts[0]["task_id"]
                self.assertEqual(starts[1]["task_id"], task_id)

                worker = server._launches[task_id]
                worker.join(timeout=15)
                self.assertFalse(worker.is_alive())
                replay = server._call_tool("hgrid_ui_execute_plan", confirm)
                self.assertTrue(replay["replayed"])
                self.assertEqual(replay["task_id"], task_id)
                progress = server.control.poll_events(task_id=task_id)["council_progress"]
                self.assertEqual(db.get_task(task_id)["status"], "completed")
                self.assertEqual(
                    [model for seat, model in calls if seat == "analyst_a"],
                    ["primary", "backup-two", "backup-one"],
                )
                self.assertEqual(calls.count(("decision", "decision")), 1)
                self.assertEqual((progress["completed_reviews"], progress["total_reviews"]), (2, 3))
                self.assertEqual(progress["models"]["analyst_a"], "backup-one")
                self.assertEqual(progress["switched"], ["analyst_a"])
                self.assertEqual(progress["assignments"]["analyst_a"]["priority"], 2)
                self.assertEqual(progress["assignments"]["analyst_a"]["channel"], "mock")
                self.assertIn({"stage_id": "analyst_c", "state": "invalid"}, progress["seats"])
                self.assertIn("暂缓公开", progress["summary"])
                self.assertIn("主要原因", progress["summary"])
                self.assertIn("下一步", progress["summary"])
                run = engine.runs_dir / task_id
                self.assertFalse((run / "council" / "analyst_c.md").exists())
                frozen = json.loads((run / "plan.json").read_text())
                self.assertEqual(frozen["confirmed_routes"]["analyst_a"], [
                    routes["primary"], routes["backup-two"], routes["backup-one"],
                ])

    def test_preamble_only_review_rejected_and_exhausted_confirmed_backups_wait_without_leaving_scope(self) -> None:
        """Preamble-only reviews are excluded from quorum; exhausted confirmed backups pause and never touch unconfirmed routes."""
        import time
        from harnessgrid.workflow.engine import council_prompt_goal, validate_parallel_review
        from harnessgrid.ui_assets import load_app_html

        # Unit checks on validate_parallel_review
        self.assertIn("评估是否展示排班卡", council_prompt_goal("评估是否展示排班卡。"))
        self.assertNotIn("排班卡", council_prompt_goal("做评审。请先展示排班卡，等待我确认，不要直接执行。"))
        self.assertEqual(validate_parallel_review("   \n\t "), (False, "empty_review"))
        self.assertEqual(
            validate_parallel_review("好的，我先来查看仓库结构并评估开源发布准备情况。"),
            (False, "preamble_only_review"),
        )
        self.assertEqual(
            validate_parallel_review("Sure, let me inspect the repository and review the codebase."),
            (False, "preamble_only_review"),
        )
        self.assertEqual(validate_parallel_review("补齐发布前历史审查。"), (True, None))
        for pending in ("**排班预览（未开评，待确认）**", "已排入预览。待你确认后，独立评估成本。",
                        "当前仅预览排班，等待用户确认。", "Waiting for your confirmation."):
            self.assertEqual(validate_parallel_review(pending), (False, "pending_roster_review"))
        self.assertEqual(validate_parallel_review("建议保留排班预览，降低误操作风险。"), (True, None))
        self.assertEqual(validate_parallel_review("我先核对版本，发现发布包缺失。"), (True, None))
        self.assertEqual(validate_parallel_review("I will assess risks.\nLet me check the build."), (False, "preamble_only_review"))
        self.assertEqual(validate_parallel_review("暂缓公开，先完成 wheel 安装验收。"), (True, None))

        # Scenario: analyst_a is locked to primary-only (hits 429 -> waiting_quota), analyst_b succeeds,
        # analyst_c returns only an opening preamble (invalid), and outside-plan is healthy but MUST NOT be called.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            workspace.mkdir()
            db = StateDB(root / "state")
            cfg = GridConfig(routing=RoutingConfig(auto_discover_harnesses=False))
            routes = {}
            for model in ("primary", "outside-plan", "review-b", "review-c", "decision"):
                route = RouteSpec(
                    node="local", harness="mock", account_id=model, family=model, model=model,
                    tier=ModelTier.FLAGSHIP, capabilities=("reasoning", "architecture"),
                    cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                )
                db.upsert_route(route)
                routes[model] = route.route_id
            calls = []

            def invoke(req: HarnessRequest, _account: object) -> HarnessResponse:
                model = req.route.model
                calls.append((req.stage_id, model))
                if model == "primary":
                    return HarnessResponse(exit_code=1, stdout="", stderr="429 rate limit", requested_model=model)
                if model == "review-b":
                    return HarnessResponse(
                        exit_code=0,
                        stdout="发布判断：暂缓公开。\n主要原因：缺少干净环境 wheel 安装验收。\n下一步：补齐干净环境测试。",
                        stderr="",
                        requested_model=model,
                    )
                if model == "review-c":
                    return HarnessResponse(
                        exit_code=0,
                        stdout="好的，我先查看当前仓库文件和提交记录。",
                        stderr="",
                        requested_model=model,
                    )
                raise AssertionError(f"Unexpected call to unconfirmed or blocked route: {model}")

            engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(invoke)})
            server = HarnessGridMCPServer(cfg, db, engine=engine, config_path=root / "config.toml")
            server.handle_message({
                "id": 1, "method": "initialize",
                "params": {"clientInfo": {"name": "codex"}, "capabilities": {
                    "extensions": {"io.modelcontextprotocol/ui": {}},
                }},
            })
            plan = server._call_tool("hgrid_plan", {
                "goal": "评估 HarnessGrid 开源发布准备",
                "workspace_path": str(workspace),
                "playbook": "council_decision",
                "pinned_routes": {
                    "analyst_a": routes["primary"],
                    "analyst_b": routes["review-b"],
                    "analyst_c": routes["review-c"],
                    "decision": routes["decision"],
                },
            })
            started = server._call_tool("hgrid_ui_execute_plan", {
                "plan_id": plan["plan_id"],
                "fallback_routes": {"analyst_a": [], "analyst_c": []},
            })
            task_id = started["task_id"]
            self.join_mock_worker(server, task_id)
            task = db.get_task(task_id)
            self.assertEqual(task["status"], "waiting_quota")
            # Outside-plan route must NEVER be invoked
            self.assertNotIn("outside-plan", [m for _, m in calls])
            self.assertEqual([m for s, m in calls if s == "analyst_a"], ["primary"])
            # Valid review B is preserved; preamble-only review C is rejected and not persisted
            run_dir = engine.runs_dir / task_id
            self.assertTrue((run_dir / "council" / "analyst_b.md").is_file())
            self.assertFalse((run_dir / "council" / "analyst_c.md").exists())
            progress = server.control.poll_events(task_id=task_id)["council_progress"]
            self.assertEqual((progress["completed_reviews"], progress["total_reviews"]), (1, 3))
            self.assertIn({"stage_id": "analyst_a", "state": "waiting"}, progress["seats"])
            self.assertIn({"stage_id": "analyst_b", "state": "complete"}, progress["seats"])
            self.assertIn({"stage_id": "analyst_c", "state": "invalid"}, progress["seats"])
            self.assertTrue(progress["next_wakeup_at"])

            # Verify multi-section summary isn't truncated to 3 lines
            html = load_app_html()
            self.assertIn("seat-backup", html)
            self.assertIn("_planPrimaryOnly", html)
            self.assertIn("council-summary", html)

    def test_p0_channel_labels_mixed_family_pin_validation_and_size_reporting(self) -> None:
        """P0 regressions: display_name, mixed-family discovery, strict pin validation, and SEP-1865 size-changed."""
        from harnessgrid.router.discovery import profile_model
        from harnessgrid.ui_assets import load_app_html

        # 1. Mixed-family account (e.g. grok_build with account_family='xai' serving Claude & GPT)
        fam_claude, _, _ = profile_model("claude-opus-5-5", account_family="xai")
        fam_gpt, _, _ = profile_model("gpt-6.2-sol", account_family="xai")
        fam_grok, _, _ = profile_model("grok-4.7", account_family="xai")
        fam_custom, _, _ = profile_model("acme-internal-v1", account_family="acme")
        self.assertEqual(fam_claude, "anthropic")
        self.assertEqual(fam_gpt, "openai")
        self.assertEqual(fam_grok, "xai")
        self.assertEqual(fam_custom, "acme")

        # 2. Account display_name flows into plan_task available_models & roster; invalid pin rejected fail-closed
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "ws"
            work.mkdir()
            db = StateDB(root / "state")
            cfg_path = root / "config.toml"
            cfg_path.write_text(
                'version = 1\n\n'
                '[routing]\nmode = "auto"\nauto_discover_harnesses = false\n\n'
                '[accounts.grok_build]\n'
                'kind = "subscription_plan"\n'
                'family = "xai"\n'
                'harness = "mock"\n'
                'display_name = "Grok Build 套餐"\n'
                'models = ["grok-4.7", "gpt-6.2-sol"]\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.accounts["grok_build"].display_name, "Grok Build 套餐")

            r_gpt = RouteSpec(
                node="local",
                harness="mock",
                account_id="grok_build",
                family="openai",
                model="gpt-6.2-sol",
                tier=ModelTier.BALANCED,
                capabilities=("reasoning", "architecture"),
                cost_mode=CostMode.SUBSCRIPTION_QUOTA,
            )
            db.upsert_route(r_gpt)
            engine = WorkflowEngine(
                cfg,
                db,
                adapters={"mock": MockHarnessAdapter(lambda req, _a: HarnessResponse(exit_code=0, stdout="ok", stderr=""))},
            )
            srv = HarnessGridMCPServer(cfg, db, config_path=cfg_path, ui_enabled=True)
            srv.engine = engine
            srv.control.engine = engine

            plan_sc = srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "hgrid_plan",
                        "arguments": {"goal": "Test channel labels", "workspace_path": str(work), "playbook": "council_decision"},
                    },
                }
            )["result"]["structuredContent"]
            self.assertTrue(plan_sc["ok"])
            self.assertEqual(plan_sc["available_models"][0]["account_id"], "grok_build")
            self.assertEqual(plan_sc["available_models"][0]["channel_label"], "Grok Build 套餐")
            self.assertEqual(plan_sc["roster"][0]["channel_label"], "Grok Build 套餐")
            self.assertEqual(plan_sc["roster"][0]["selection_mode"], "auto")

            # Reject unavailable pinned route instead of silent fallback
            bad_exec = srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "hgrid_ui_execute_plan",
                        "arguments": {
                            "plan_id": plan_sc["plan_id"],
                            "pinned_routes": {"decision": "local:codex:codex_plus:nonexistent-model"},
                        },
                    },
                }
            )["result"]["structuredContent"]
            self.assertFalse(bad_exec["ok"])
            self.assertIn("route_unavailable:", bad_exec["error"])

        # 3. app.html carries SEP-1865 size-changed + ResizeObserver + v3 topology & channel pills (no model-name bug)
        html = load_app_html()
        self.assertIn("ui/notifications/size-changed", html)
        self.assertIn("ResizeObserver", html)
        self.assertIn("ch-pill", html)
        self.assertIn("parallel-grid", html)
        self.assertIn("__skip__", html)
        self.assertIn("去掉该评审", html)
        self.assertNotIn("curEff.model === m.model", html)
        self.assertNotIn("跨家族 ✓", html)
        self.assertNotIn("¥0", html)

    def test_optional_skip_analyst_c_two_seat_council_and_required_seat_guard(self) -> None:
        """Skipping analyst_c via __skip__ runs 2-seat A+B -> D; skipping required seats is rejected."""
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "ws"
            work.mkdir()
            db = StateDB(root / "state")
            cfg_path = root / "config.toml"
            cfg_path.write_text('version = 1\n\n[routing]\nmode = "auto"\nauto_discover_harnesses = false\ncouncil_roster_policy = "legacy"\n', encoding="utf-8")
            cfg = load_config(cfg_path)

            r_a = RouteSpec(
                node="local", harness="mock", account_id="sub_gem", family="gemini",
                model="gemini-4-carbon", tier=ModelTier.FLAGSHIP,
                capabilities=("reasoning", "architecture"), cost_mode=CostMode.SUBSCRIPTION_QUOTA,
            )
            r_b = RouteSpec(
                node="local", harness="mock", account_id="sub_oai", family="openai",
                model="gpt-6.2-astra", tier=ModelTier.FLAGSHIP,
                capabilities=("reasoning", "architecture"), cost_mode=CostMode.SUBSCRIPTION_QUOTA,
            )
            db.upsert_route(r_a)
            db.upsert_route(r_b)

            invoked_stages: list[str] = []

            def _mock_exec(req: HarnessRequest, _a: object) -> HarnessResponse:
                invoked_stages.append(req.stage_id)
                output = f"analysis:{req.stage_id}"
                prompts[req.stage_id] = req.prompt
                if req.stage_id == "decision" and invalid_d:
                    output = "## 排班预览｜待确认\n当前尚未启动评审，未形成决策。"
                if req.stage_id == "analyst_a" and invalid_a:
                    output = "我先按产品竞争力这一席做独立评审：核对定位。\n\n评审范围限定在产品竞争力。我先核对版本声明，再对照同类工具。"
                return HarnessResponse(exit_code=0, stdout=output, stderr="", requested_model=req.route.model)

            invalid_a = False
            invalid_d = False
            prompts = {}

            engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(_mock_exec)})
            srv = HarnessGridMCPServer(cfg, db, config_path=cfg_path, ui_enabled=True)
            srv.engine = engine
            srv.control.engine = engine

            plan_sc = srv.handle_message(
                {
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {
                        "name": "hgrid_plan",
                        "arguments": {"goal": "Two-seat council test。禁止联网。当前仅预览排班，等待用户确认。", "workspace_path": str(work), "playbook": "council_decision"},
                    },
                }
            )["result"]["structuredContent"]

            # 1. Required seats (analyst_a) cannot be skipped
            bad = srv.handle_message(
                {
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {
                        "name": "hgrid_ui_execute_plan",
                        "arguments": {"plan_id": plan_sc["plan_id"], "pinned_routes": {"analyst_a": "__skip__"}},
                    },
                }
            )["result"]["structuredContent"]
            self.assertFalse(bad["ok"])
            self.assertIn("stage_not_skippable:", bad["error"])

            # 2. Skipping analyst_c succeeds and runs only analyst_a, analyst_b, decision
            ok_exec = srv.handle_message(
                {
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {
                        "name": "hgrid_ui_execute_plan",
                        "arguments": {"plan_id": plan_sc["plan_id"], "pinned_routes": {"analyst_c": "__skip__"}},
                    },
                }
            )["result"]["structuredContent"]
            task_id = ok_exec["task_id"]
            self.join_mock_worker(srv, task_id)
            t = db.get_task(task_id)
            self.assertEqual(t["status"], "completed")
            self.assertIn("analyst_a", invoked_stages)
            self.assertIn("analyst_b", invoked_stages)
            self.assertIn("decision", invoked_stages)
            self.assertNotIn("analyst_c", invoked_stages)
            for stage in ("analyst_a", "analyst_b", "decision"):
                self.assertIn("禁止联网", prompts[stage])
                self.assertNotIn("等待用户确认", prompts[stage])
                self.assertIn("Roster confirmed", prompts[stage])
            status = srv._call_tool("hgrid_status", {"task_id": plan_sc["plan_id"]})
            self.assertEqual(status["task_id"], task_id)
            invalid_a = True
            invoked_stages.clear()
            plan = srv._call_tool("hgrid_plan", {
                "goal": "Reject progress only", "workspace_path": str(work), "playbook": "council_decision",
            })
            launched = srv._call_tool("hgrid_ui_execute_plan", {
                "plan_id": plan["plan_id"], "pinned_routes": {"analyst_c": "__skip__"},
            })
            self.join_mock_worker(srv, launched["task_id"])
            status = srv._call_tool("hgrid_status", {"task_id": launched["task_id"]})
            self.assertEqual(status["status"], "failed")
            # Invalid A gets one repair and its confirmed backup. B is never rerun.
            self.assertCountEqual(invoked_stages, ["analyst_a"] * 3 + ["analyst_b"])
            self.assertIn("route_failover", [e["event_type"] for e in status["events"]])
            self.assertIn("stage_invalid_report", [e["event_type"] for e in status["events"]])
            invalid_a, invalid_d = False, True
            plan = srv._call_tool("hgrid_plan", {
                "goal": "Reject pending synthesis", "workspace_path": str(work), "playbook": "council_decision",
            })
            launched = srv._call_tool("hgrid_ui_execute_plan", {
                "plan_id": plan["plan_id"], "pinned_routes": {"analyst_c": "__skip__"},
            })
            self.join_mock_worker(srv, launched["task_id"])
            status = srv._call_tool("hgrid_status", {"task_id": launched["task_id"]})
            self.assertEqual(status["status"], "failed")
            self.assertFalse(status.get("council_decision_summary"))
            self.assertTrue(any(e["stage_id"] == "decision" and e["event_type"] == "stage_invalid_report"
                                for e in status["events"]))

    def test_bilingual_en_zh_humanizer_and_ui_i18n(self) -> None:
        """Both English and Chinese locales work cleanly in backend events and MCP App UI."""
        import os
        import re
        from harnessgrid.router.classifier import classify_failure
        from harnessgrid.server.humanizer import (
            humanize_applied,
            humanize_council_fanout,
            humanize_execution_plan,
            humanize_failover,
            humanize_failure,
            humanize_quorum_degraded,
            humanize_repair,
            humanize_rolled_back,
            humanize_stage_completed,
            humanize_stage_failed,
            humanize_stage_start,
            humanize_task_headline,
            humanize_task_ready,
            resolve_locale,
        )
        from harnessgrid.ui_assets import load_app_html

        zh_re = re.compile(r"[\u4e00-\u9fff]")
        roster = [
            {"stage_id": "analyst_a", "role_type": "architect", "parallel_group": "analysts", "model": "gemini-4-carbon", "harness": "antigravity", "skipped": False},
            {"stage_id": "decision", "role_type": "implementer", "collect_from_group": "analysts", "model": "gpt-6.2-astra", "harness": "codex", "skipped": False},
        ]
        fail = classify_failure(exit_code=1, stderr="429 RESOURCE_EXHAUSTED")

        # 1. Explicit English locale produces 0 Chinese characters across all event humanizers
        en_samples = [
            humanize_execution_plan("council_decision", "Council", roster, locale="en"),
            humanize_council_fanout(2, ["a=gemini", "b=gpt"], locale="en"),
            humanize_stage_start("analyst_a", "architect", "gemini-4-carbon", "gemini", locale="en"),
            humanize_stage_completed("analyst_a", "gemini-4-carbon", "gemini", 1200, locale="en"),
            humanize_stage_failed("analyst_a", "gemini-4-carbon", "gemini", "timeout", locale="en"),
            humanize_quorum_degraded(["analyst_a", "analyst_b"], [{"stage_id": "analyst_c", "model": "grok", "error_code": "timeout"}], locale="en"),
            humanize_failover("r1", "r2", fail, locale="en"),
            humanize_repair("implement", 1, 2, "pytest failed", locale="en"),
            humanize_failure(fail, locale="en"),
            humanize_task_ready(humanize_task_headline("Build feature", locale="en"), locale="en"),
            humanize_applied(locale="en"),
            humanize_rolled_back(locale="en"),
        ]
        for msg in en_samples:
            self.assertIsNone(zh_re.search(msg), msg=f"Unexpected Chinese in EN output: {msg}")

        # 2. Explicit Chinese locale produces Chinese text
        self.assertIn("协作排班", humanize_execution_plan("council_decision", "Council", roster, locale="zh"))
        self.assertIn("已通过时光机一键撤回", humanize_rolled_back(locale="zh"))

        # 3. HGRID_LANG env var controls resolve_locale()
        prev = os.environ.get("HGRID_LANG")
        try:
            os.environ["HGRID_LANG"] = "en"
            self.assertEqual(resolve_locale(), "en")
            os.environ["HGRID_LANG"] = "zh-CN"
            self.assertEqual(resolve_locale(), "zh")
        finally:
            if prev is None:
                os.environ.pop("HGRID_LANG", None)
            else:
                os.environ["HGRID_LANG"] = prev

        # 4. app.html carries complete bilingual I18N (zh + en) and 1-click toggle
        html = load_app_html()
        self.assertIn("const I18N = {", html)
        self.assertIn("window._toggleLang", html)
        self.assertIn("Pre-run Roster", html)
        self.assertIn("确认本次排班", html)
        self.assertIn("Skip Seat C (Use A+B)", html)

    def test_channel_model_sync_parser_multiline_toml_patch_and_fable_profiling(self) -> None:
        """grok models parser, claude-fable flagship profiling, multi-line account_models patch, and sync tool."""
        from harnessgrid.router.discovery import parse_grok_models_output, profile_model
        from harnessgrid.ui_assets import load_app_html

        # 1. Parse `grok models` output cleanly (skip 'default', strip '(default)', dedupe)
        sample_out = (
            "You are logged in.\n\nAvailable models:\n"
            "  - default\n"
            "  * grok-4.7 (default)\n"
            "  - claude-fable-5-2\n"
            "  - claude-opus-5-5\n"
            "  - gpt-6.2-sol\n"
        )
        parsed = parse_grok_models_output(sample_out)
        self.assertEqual(parsed, ["grok-4.7", "claude-fable-5-2", "claude-opus-5-5", "gpt-6.2-sol"])

        # 2. claude-fable-5-2 on grok account profiles as anthropic flagship
        fam, tier, caps = profile_model("claude-fable-5-2", account_family="xai")
        self.assertEqual(fam, "anthropic")
        self.assertEqual(tier, ModelTier.FLAGSHIP)
        self.assertIn("reasoning", caps)

        # 3. SurgicalTomlPatcher replaces multi-line models array cleanly while preserving comments
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                "# keep header\nversion = 1\n\n"
                "[accounts.grok_build]\n"
                'kind = "subscription_oauth"\n'
                'family = "xai"\n'
                'harness = "grok"\n'
                "models = [\n"
                '  "grok-4.7",\n'
                '  "claude-opus-5-5",\n'
                "]\n"
                "enabled = true\n",
                encoding="utf-8",
            )
            patcher = SurgicalTomlPatcher(cfg_path)
            res = patcher.apply_patch(
                expected_etag=patcher.compute_etag(),
                patch={"account_models": {"grok_build": ["grok-4.7", "claude-fable-5-2", "gpt-6.2-sol"]}},
            )
            self.assertTrue(res["ok"], msg=res)
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.accounts["grok_build"].models, ("grok-4.7", "claude-fable-5-2", "gpt-6.2-sol"))
            self.assertIn("# keep header", cfg_path.read_text(encoding="utf-8"))

        # 4. app.html wires hgrid_ui_sync_models
        html = load_app_html()
        self.assertIn("hgrid_ui_sync_models", html)
        self.assertIn("window._syncChannelModels", html)

    def test_server_backed_chat_notification_ledger_survives_iframe_unmount_and_blocks_cross_session_hijack(self) -> None:
        """Server SQLite notification ledger authorizes only matching plan_id and persists start/terminal acks."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            db = StateDB(root / "state")
            cfg = GridConfig(routing=RoutingConfig(auto_discover_harnesses=False, council_roster_policy="legacy"))
            for idx, fam in enumerate(("gemini", "xai", "openai"), start=1):
                db.upsert_route(
                    RouteSpec(
                        node="local",
                        harness="mock",
                        account_id=f"sub{idx}",
                        family=fam,
                        model=f"model-{idx}",
                        tier=ModelTier.FLAGSHIP,
                        capabilities=("reasoning", "architecture", "backend_code"),
                        cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                    )
                )
            adapter = MockHarnessAdapter(
                lambda req, _att: HarnessResponse(
                    exit_code=0,
                    stdout=f"## Analysis by {req.stage_id}\nSolid structured recommendation.\n",
                    stderr="",
                    requested_model=req.route.model,
                )
            )
            engine = WorkflowEngine(cfg, db, adapters={"mock": adapter})
            srv = HarnessGridMCPServer(cfg, db, engine=engine, config_path=root / "config.toml", ui_enabled=True)

            plan = srv._call_tool(
                "hgrid_plan",
                {"goal": "Optimize Personal Context long-form article plan", "workspace_path": str(ws), "playbook": "council_decision"},
            )
            plan_id = plan["plan_id"]
            pins = {r["stage_id"]: ("__skip__" if r.get("skipped") else r["route_id"]) for r in plan["roster"]}
            backups = {r["stage_id"]: [] for r in plan["roster"] if not r.get("skipped")}

            launched = srv._call_tool(
                "hgrid_ui_execute_plan",
                {"plan_id": plan_id, "pinned_routes": pins, "fallback_routes": backups},
            )
            task_id = launched["task_id"]
            self.assertEqual(launched["plan_id"], plan_id)
            self.assertTrue(launched["chat_notify"]["authorized"])
            self.assertTrue(launched["chat_notify"]["notify_pending"])

            done = srv._call_tool("hgrid_wait", {"task_id": task_id, "timeout_seconds": 10})
            self.join_mock_worker(srv, task_id)
            self.assertEqual(done["status"], "completed")

            # 1. Monitor / foreign session without matching plan_id cannot read or mutate notification ownership
            unauth = srv._call_tool(
                "hgrid_ui_poll_events",
                {
                    "task_id": task_id,
                    "after_seq": 0,
                    "ack_keys": [f"{task_id}/start"],
                    "ack_terminal": "completed",
                },
            )
            self.assertTrue(unauth["ok"])
            self.assertFalse(unauth["chat_notify"]["authorized"])
            self.assertFalse(unauth["chat_notify"]["notify_pending"])

            wrong_plan = srv._call_tool(
                "hgrid_ui_poll_events",
                {"task_id": task_id, "plan_id": "pln_0000000000", "after_seq": 0, "ack_terminal": "completed"},
            )
            self.assertFalse(wrong_plan["chat_notify"]["authorized"])

            # 2. Original card remounting in a brand-new iframe presents its plan_id and reconciles pending state
            reconciled = srv._call_tool(
                "hgrid_ui_poll_events",
                {"task_id": task_id, "plan_id": plan_id, "after_seq": 0},
            )
            self.assertTrue(reconciled["ok"])
            self.assertEqual(reconciled["playbook_id"], "council_decision")
            self.assertTrue(reconciled["chat_notify"]["authorized"])
            self.assertTrue(reconciled["chat_notify"]["notify_pending"])
            self.assertIsNone(reconciled["chat_notify"]["terminal_acked_status"])

            # 3. Persisting start + terminal delivery marks notify_pending=False across future remounts
            acked = srv._call_tool(
                "hgrid_ui_poll_events",
                {
                    "task_id": task_id,
                    "plan_id": plan_id,
                    "after_seq": reconciled["next_seq"],
                    "ack_keys": [f"{task_id}/start"],
                    "ack_terminal": "completed",
                },
            )
            self.assertTrue(acked["chat_notify"]["authorized"])
            self.assertFalse(acked["chat_notify"]["notify_pending"])
            self.assertIn(f"{task_id}/start", acked["chat_notify"]["acked_keys"])
            self.assertEqual(acked["chat_notify"]["terminal_acked_status"], "completed")

            # Re-open from disk with a brand-new StateDB / MCPServer instance (simulating MCP server restart + iframe remount)
            restarted_srv = HarnessGridMCPServer(
                cfg, StateDB(root / "state"), config_path=root / "config.toml", ui_enabled=True
            )
            after_restart = restarted_srv._call_tool(
                "hgrid_ui_poll_events",
                {"task_id": task_id, "plan_id": plan_id, "after_seq": 0},
            )
            self.assertTrue(after_restart["chat_notify"]["authorized"])
            self.assertFalse(after_restart["chat_notify"]["notify_pending"])
            self.assertEqual(after_restart["chat_notify"]["terminal_acked_status"], "completed")


if __name__ == "__main__":
    unittest.main()
