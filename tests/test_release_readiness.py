"""Offline fault injection and launch contract tests."""

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

try:
    from _env import IsolatedEnvTestCase
except ImportError:
    from tests._env import IsolatedEnvTestCase

from harnessgrid.config import AccountConfig, GridConfig, RoutingConfig
from harnessgrid.contracts import CostMode, HarnessRequest, HarnessResponse, RouteSpec, SandboxInfo, StageRequirement
from harnessgrid.harnesses.codex import CodexAdapter
from harnessgrid.workflow.workspace import _run_check
from harnessgrid.harnesses.mock import MockHarnessAdapter
from harnessgrid.mcp_server import HarnessGridMCPServer
from harnessgrid.router.state_db import StateDB
from harnessgrid.workflow.engine import WorkflowEngine


class ReleaseTests(IsolatedEnvTestCase):
    def setUp(self):
        super().setUp()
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

    def smoke(self, permission):
        server = HarnessGridMCPServer(self.cfg, self.db, engine=self.engine, ui_enabled=True,
                                      config_path=self.root / "config.toml")
        route = RouteSpec("local", "mock", "billing", "test", "probe", cost_mode=CostMode.METERED_API)
        with patch("harnessgrid.control.probe_local_harnesses", return_value={}), \
             patch("harnessgrid.control.sync_discovered_routes", return_value=[route]):
            return server._call_tool("hgrid_ui_run_smoke", {"scope": "all", "allow_metered_cost": permission})

    def test_smoke_requires_boolean_and_budget(self):
        for value in ("false", "true", 1, False):
            self.smoke(value)
        self.assertEqual(len(self.adapter.calls), 0)
        self.smoke(True)
        self.smoke(True)
        self.assertEqual(len(self.adapter.calls), 1)
        self.assertEqual(self.db.get_daily_spend_summary("billing")["settled"], 1)

    def test_smoke_accounts_for_failure(self):
        with patch.object(self.adapter, "invoke", side_effect=RuntimeError("failed")):
            with self.assertRaises(RuntimeError):
                self.smoke(True)
        self.assertEqual(self.db.get_daily_spend_summary("billing")["settled"], 1)

    def test_smoke_known_charge(self):
        with patch.object(self.adapter, "invoke", return_value=HarnessResponse(
                exit_code=0, stdout="OK", stderr="", requested_model="probe", actual_cost=0.25)):
            self.smoke(True)
        self.assertEqual(self.db.get_daily_spend_summary("billing")["settled"], 0.25)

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
        argv = run.call_args.args[0]
        self.assertIn('approval_policy="never"', argv)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertNotIn(prompt, argv)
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

    def test_plan_first_and_explicit_defaults(self):
        cfg = GridConfig(routing=RoutingConfig(auto_discover_harnesses=False))
        engine = WorkflowEngine(cfg, self.db, adapters={"mock": self.adapter})
        server = HarnessGridMCPServer(cfg, self.db, engine=engine, ui_enabled=True,
                                      config_path=self.root / "config.toml")
        for model in ("one", "two", "three", "four"):
            self.db.upsert_route(RouteSpec("local", "mock", "sub", "test", model,
                                           capabilities=("reasoning", "architecture")))
        args = dict(goal="评估插件，比较竞品，包括“按默认配置执行”这个选项",
                    workspace_path=str(self.work), playbook="council_decision")
        def plan(**extra):
            return server._call_tool("hgrid_plan", {**args, **extra})
        with patch.object(engine, "run_task") as run:
            self.assertEqual(plan()["view"], "plan")
            self.assertEqual(plan(execute_defaults=False)["view"], "plan")
            for check in (None, [], [" "], "python", [None]):
                for launch_now in (False, True):
                    result = plan(playbook="code_strict", goal="Implement add",
                                  check_command=check, execute_defaults=launch_now, request_id="invalid")
                    self.assertEqual(result["error"], "check_command_required")
            self.assertFalse(plan(execute_defaults=True)["ok"])
            for override in ({"pinned_routes": {}}, {"fallback_routes": {}},
                             {"strategy": "speed_first"}, {"execute_defaults": "true"}):
                self.assertFalse(plan(**{"execute_defaults": True, "request_id": "test", **override})["ok"])
            run.assert_not_called()
            primary = next(r for r in self.db.list_routes() if r.cost_mode == CostMode.SUBSCRIPTION_QUOTA)
            paid = next(r for r in self.db.list_routes() if r.cost_mode == CostMode.METERED_API)
            with patch.object(server.control, "plan_task", return_value={
                "ok": True, "roster": [{"stage_id": "decision", "route_id": primary.route_id,
                                        "fallback_route_ids": [paid.route_id]}]
            }):
                self.assertFalse(plan(execute_defaults=True, request_id="unsafe")["ok"])
            run.assert_not_called()
            launch = dict(execute_defaults=True, request_id="approved")
            result = plan(**launch)
            self.assertEqual(result["view"], "run")
            self.assertTrue(server._project_llm_text_payload("hgrid_plan", result)["defaults_started"])
            self.assertEqual(plan(**launch)["task_id"], result["task_id"])
            self.assertEqual(plan(**launch, goal="changed")["error"], "request_id_conflict")
            run.assert_called_once()
            self.assertTrue(run.call_args.kwargs["confirmed_routes"])
            server.ui_enabled = False
            manifest = next(t for t in server._tools_for_client() if t["name"] == "hgrid_plan")
            self.assertFalse(manifest["inputSchema"]["properties"]["execute_defaults"]["default"])
            self.assertEqual(plan(**launch)["task_id"], result["task_id"])
            run.assert_called_once()
            text_run = plan(execute_defaults=True, request_id="text-approved")
            self.assertTrue(text_run.get("defaults_started"), text_run)
            self.assertEqual(run.call_count, 2)

    def test_plan_skips_version_processes(self):
        cfg = GridConfig(routing=RoutingConfig(auto_discover_harnesses=True))
        server = HarnessGridMCPServer(cfg, self.db, ui_enabled=True, config_path=self.root / "config.toml")
        with patch("harnessgrid.router.discovery.shutil.which", return_value="/mock/bin"), \
             patch("harnessgrid.router.discovery.GLOBAL_QUOTA_PROBE_MANAGER.schedule_probe") as schedule, \
             patch("harnessgrid.router.discovery.subprocess.run") as spawn:
            result = server._call_tool("hgrid_plan", dict(goal="compare", workspace_path=str(self.work),
                                                          playbook="council_decision"))
            self.assertEqual(result["view"], "plan")
            self.assertEqual([c.args for c in schedule.call_args_list],
                             [(name, self.db.state_dir) for name in ("antigravity", "codex", "grok")])
            spawn.assert_not_called()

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

    def test_declining_confirmation_launches_zero_subprocesses(self):
        cfg = GridConfig(routing=RoutingConfig(auto_discover_harnesses=False))
        adapter = MockHarnessAdapter()
        engine = WorkflowEngine(cfg, self.db, adapters={"mock": adapter})
        server = HarnessGridMCPServer(cfg, self.db, engine=engine, ui_enabled=True,
                                      config_path=self.root / "config.toml")
        for model in ("m1", "m2", "m3"):
            self.db.upsert_route(RouteSpec("local", "mock", "sub", "test", model,
                                           capabilities=("reasoning", "architecture")))
        with patch("subprocess.Popen") as popen:
            plan = server._call_tool("hgrid_plan", dict(
                goal="Audit release checklist", workspace_path=str(self.work), playbook="council_decision"))
            self.assertEqual(plan["view"], "plan")
            # Invalid or rejected confirmation also launches zero subprocesses
            rejected = server._call_tool("hgrid_ui_execute_plan", dict(
                plan_id=plan["plan_id"], pinned_routes={"analyst_a": "local:mock:missing:test:nope"}))
            self.assertFalse(rejected["ok"])
            self.assertEqual(len(adapter.calls), 0)
            popen.assert_not_called()

    def test_unauthorized_metered_billing_never_invokes_metered_route(self):
        sub_acc = AccountConfig("sub", "subscription_oauth", "gemini", "mock")
        metered_acc = AccountConfig("paid", "metered_api", "deepseek", "mock", daily_budget=5.0, attempt_reserve=0.5)
        cfg = GridConfig(
            accounts={"sub": sub_acc, "paid": metered_acc},
            routing=RoutingConfig(auto_discover_harnesses=False, prefer_subscription_over_metered=True,
                                  council_roster_policy="legacy"),
        )
        invoked_routes: list[str] = []

        def handler(req: HarnessRequest, _attempt: int) -> HarnessResponse:
            invoked_routes.append(req.route.route_id)
            return HarnessResponse(exit_code=0, stdout="Detailed review analysis.\nVERDICT:PASS",
                                   stderr="", requested_model=req.route.model)

        adapter = MockHarnessAdapter(handler)
        db = StateDB(self.root / "state_unauth")
        sub_route = RouteSpec("local", "mock", "sub", "gemini", "sub-model",
                              cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                              capabilities=("reasoning", "architecture", "backend_code", "verification"))
        paid_route = RouteSpec("local", "mock", "paid", "deepseek", "paid-model",
                               cost_mode=CostMode.METERED_API,
                               capabilities=("reasoning", "architecture", "backend_code", "verification"))
        db.upsert_route(sub_route)
        db.upsert_route(paid_route)

        engine = WorkflowEngine(cfg, db, adapters={"mock": adapter})
        server = HarnessGridMCPServer(cfg, db, engine=engine, ui_enabled=True,
                                      config_path=self.root / "config_unauth.toml")
        plan = server._call_tool("hgrid_plan", dict(
            goal="Evaluate release", workspace_path=str(self.work), playbook="council_decision"))
        # Default roster must stay strictly on subscription routes
        self.assertTrue(all(
            item["route_id"] == sub_route.route_id
            for item in plan["roster"] if not item.get("skipped")
        ))
        # Mutating a planned subscription route into metered before execute must be rejected with 0 calls
        db.upsert_route(RouteSpec("local", "mock", "sub", "gemini", "sub-model",
                                  cost_mode=CostMode.METERED_API,
                                  capabilities=("reasoning", "architecture", "backend_code", "verification")))
        with self.assertRaisesRegex(ValueError, "billing mode"):
            server._call_tool("hgrid_ui_execute_plan", dict(
                plan_id=plan["plan_id"],
                pinned_routes={"analyst_a": sub_route.route_id, "analyst_b": sub_route.route_id,
                               "analyst_c": "__skip__", "decision": sub_route.route_id},
                fallback_routes={"analyst_a": [], "analyst_b": [], "analyst_c": [], "decision": []},
            ))
        self.assertEqual(invoked_routes, [])
        self.assertEqual(db.get_daily_spend_summary("paid")["committed"], 0)

    def test_failover_stays_within_approved_scope_and_corrupt_ledger_blocks_spend(self):
        from harnessgrid.router.state_db import StateStoreUnavailableError

        sub_acc = AccountConfig("sub", "subscription_oauth", "gemini", "mock")
        paid_acc = AccountConfig("paid", "metered_api", "deepseek", "mock", daily_budget=5.0, attempt_reserve=1.0)
        cfg = GridConfig(
            accounts={"sub": sub_acc, "paid": paid_acc},
            routing=RoutingConfig(auto_discover_harnesses=False),
        )
        invoked: list[str] = []

        def handler(req: HarnessRequest, _attempt: int) -> HarnessResponse:
            invoked.append(req.route.route_id)
            if req.route.account_id == "sub":
                return HarnessResponse(exit_code=1, stdout="", stderr="429 RESOURCE_EXHAUSTED",
                                       requested_model=req.route.model)
            return HarnessResponse(exit_code=0, stdout="Should never run", stderr="",
                                   requested_model=req.route.model)

        adapter = MockHarnessAdapter(handler)
        db = StateDB(self.root / "state_scope")
        r_primary = RouteSpec("local", "mock", "sub", "gemini", "primary",
                              cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                              capabilities=("reasoning", "architecture", "backend_code", "verification"))
        r_backup = RouteSpec("local", "mock", "sub", "gemini", "backup",
                             cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                             capabilities=("reasoning", "architecture", "backend_code", "verification"))
        r_unapproved_paid = RouteSpec("local", "mock", "paid", "deepseek", "unapproved-paid",
                                      cost_mode=CostMode.METERED_API,
                                      capabilities=("reasoning", "architecture", "backend_code", "verification"))
        for r in (r_primary, r_backup, r_unapproved_paid):
            db.upsert_route(r)

        engine = WorkflowEngine(cfg, db, adapters={"mock": adapter})
        result = engine.run_task(
            goal="Review scope boundary",
            workspace_path=str(self.work),
            playbook_id="council_decision",
            pinned_routes={"analyst_a": r_primary.route_id, "analyst_b": r_primary.route_id,
                           "analyst_c": "__skip__", "decision": r_primary.route_id},
            confirmed_routes={
                "analyst_a": [r_primary.route_id, r_backup.route_id],
                "analyst_b": [r_primary.route_id, r_backup.route_id],
                "decision": [r_primary.route_id, r_backup.route_id],
            },
        )
        self.assertEqual(result["status"], "waiting_quota")
        self.assertNotIn(r_unapproved_paid.route_id, invoked)
        self.assertEqual(db.get_daily_spend_summary("paid")["committed"], 0)

        # Corrupt ledger MUST fail closed and block metered invocation completely
        corrupt_dir = self.root / "state_corrupt"
        corrupt_db = StateDB(corrupt_dir)
        corrupt_db.upsert_route(r_unapproved_paid)
        corrupt_db.create_task(task_id="corrupt_t", idempotency_key="corrupt_t", title="t", goal="g",
                               playbook_id="council_decision", workspace_driver="read_only_ref",
                               source_path=str(self.work), plan_sha256="x")
        corrupt_adapter = MockHarnessAdapter()
        corrupt_engine = WorkflowEngine(cfg, corrupt_db, adapters={"mock": corrupt_adapter})
        (corrupt_engine.runs_dir / "corrupt_t").mkdir(exist_ok=True)
        with patch.object(corrupt_db, "reserve_budget", side_effect=StateStoreUnavailableError("corrupt db")):
            with self.assertRaises(StateStoreUnavailableError):
                corrupt_engine._invoke_stage_with_failover(
                    task_id="corrupt_t",
                    stage=StageRequirement("review", "architect", pinned_route_id=r_unapproved_paid.route_id),
                    prompt="test",
                    sandbox=SandboxInfo("read_only_ref", self.work, self.work, "base"),
                    strategy_override=None,
                    routes_used=[],
                    failovers=[],
                )
        self.assertEqual(len(corrupt_adapter.calls), 0)

    def test_cli_crash_empty_report_and_quota_exhaustion_never_false_succeed_or_mutate_repo(self):
        import subprocess
        import sys

        repo = self.root / "repo"
        repo.mkdir()
        (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (repo / "test_app.py").write_text(
            "import unittest\nfrom app import VALUE\n"
            "class T(unittest.TestCase):\n"
            "    def test_v(self):\n        self.assertEqual(VALUE, 1)\n",
            encoding="utf-8",
        )
        for cmd in (
            ["git", "init"],
            ["git", "config", "user.email", "ci@example.com"],
            ["git", "config", "user.name", "CI"],
            ["git", "add", "."],
            ["git", "commit", "-m", "init"],
        ):
            subprocess.run(cmd, cwd=repo, check=True, capture_output=True)
        initial_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

        def run_case(label: str, response: HarnessResponse) -> dict:
            db = StateDB(self.root / f"state_{label}")
            route = RouteSpec("local", "mock", "sub", "openai", "m1",
                              cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                              capabilities=("reasoning", "architecture", "backend_code", "verification"))
            db.upsert_route(route)
            cfg = GridConfig(routing=RoutingConfig(auto_discover_harnesses=False))
            adapter = MockHarnessAdapter(lambda _req, _att: response)
            engine = WorkflowEngine(cfg, db, adapters={"mock": adapter})
            return engine.run_task(
                goal=f"Modify app ({label})",
                workspace_path=str(repo),
                playbook_id="code_strict",
                check_command=[sys.executable, "-m", "unittest"],
            )

        res_crash = run_case("crash", HarnessResponse(exit_code=1, stdout="", stderr="segfault", requested_model="m1"))
        self.assertNotIn(res_crash["status"], {"completed", "ready_to_apply"})
        res_quota = run_case("quota", HarnessResponse(exit_code=1, stdout="", stderr="429 rate limit", requested_model="m1"))
        self.assertEqual(res_quota["status"], "waiting_quota")

        # Original repo must be completely clean and untouched
        self.assertEqual(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip(), initial_head)
        self.assertEqual(subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True).strip(), "")
        self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")

        # Empty council reports must never falsely succeed or fabricate decision.md
        db_empty = StateDB(self.root / "state_empty_council")
        r_c = RouteSpec("local", "mock", "sub", "openai", "m1",
                        cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                        capabilities=("reasoning", "architecture"))
        db_empty.upsert_route(r_c)
        cfg_empty = GridConfig(routing=RoutingConfig(auto_discover_harnesses=False))
        eng_empty = WorkflowEngine(
            cfg_empty, db_empty,
            adapters={"mock": MockHarnessAdapter(lambda _req, _att: HarnessResponse(
                exit_code=0, stdout="   \n", stderr="", requested_model="m1"))},
        )
        res_empty = eng_empty.run_task(goal="Council empty", workspace_path=str(repo), playbook_id="council_decision")
        self.assertNotIn(res_empty["status"], {"completed", "ready_to_apply"})
        self.assertFalse((eng_empty.runs_dir / res_empty["task_id"] / "council" / "decision.md").exists())

    def test_docs_links_demo_assets_and_security_disclosures_are_consistent(self):
        import re

        repo_root = Path(__file__).resolve().parents[1]
        # Demo assets exist and are packaged in MANIFEST.in (not ignored by .gitignore)
        self.assertTrue((repo_root / "docs" / "demo.cast").is_file())
        self.assertTrue((repo_root / "docs" / "harnessgrid.mp4").is_file())
        manifest_text = (repo_root / "MANIFEST.in").read_text(encoding="utf-8")
        gitignore_text = (repo_root / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("docs/harnessgrid.mp4", manifest_text)
        self.assertIn("*.cast", manifest_text)
        self.assertNotIn("demo.cast", gitignore_text)
        self.assertNotIn("*.cast", gitignore_text)

        # Every local relative link in primary bilingual docs resolves to an existing file
        link_re = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
        for rel in ("README.md", "README.zh-CN.md", "SECURITY.md", "docs/hosts.md", "docs/release.md"):
            doc_path = repo_root / rel
            content = doc_path.read_text(encoding="utf-8")
            for target in link_re.findall(content):
                if target.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                clean_target = target.split("#", 1)[0].strip()
                if not clean_target:
                    continue
                resolved = (doc_path.parent / clean_target).resolve()
                self.assertTrue(resolved.exists(), f"Broken relative link '{target}' in {rel}")

        # Honest permission & DSH disclosures present across README.md, README.zh-CN.md, and SECURITY.md
        for rel in ("README.md", "README.zh-CN.md", "SECURITY.md"):
            text = (repo_root / rel).read_text(encoding="utf-8")
            self.assertIn("--dangerously-skip-permissions", text, msg=f"missing agy flag disclosure in {rel}")
            self.assertIn("--approval-policy never", text, msg=f"missing dsh flag disclosure in {rel}")
            self.assertIn("profile-default", text, msg=f"missing dsh profile-default disclosure in {rel}")
            self.assertNotIn("deepseek-v4-flash", text, msg=f"unfulfillable dsh model reference in {rel}")
