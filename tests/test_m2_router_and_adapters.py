"""M2 unit tests: dynamic discovery, unknown future model profiling, four-signal SmartSelector,
cross-family verification diversity, failure classification, and isolated harness adapters.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from _env import IsolatedEnvTestCase
except ImportError:
    from tests._env import IsolatedEnvTestCase

from harnessgrid.config import AccountConfig, GridConfig, RoutingConfig
from harnessgrid.contracts import CostMode, FailureBucket, HarnessRequest, ModelTier, RouteSpec, StageRequirement
from harnessgrid.harnesses import GenericCLIAdapter, MockHarnessAdapter, build_clean_subprocess_env
from harnessgrid.router.classifier import classify_failure, extract_reset_at
from harnessgrid.router.discovery import build_routes_from_config, discover_live_models, profile_model
from harnessgrid.router.selector import SmartSelector
from harnessgrid.router.state_db import StateDB


class TestM2RouterAndAdapters(IsolatedEnvTestCase):
    def test_native_cli_needs_final_message(self):
        from harnessgrid.harnesses.codex import CodexAdapter
        from harnessgrid.harnesses.claude_code import ClaudeCodeAdapter
        route = RouteSpec("local", "mock", "fake", "test", "test-model",
                          cost_mode=CostMode.SUBSCRIPTION_QUOTA)
        req = HarnessRequest("example", "review", route, "test", Path.cwd())
        for adapter, payload, expected in [
            (CodexAdapter(), '{"type":"thread.started"}', 65),
            (CodexAdapter(), '{"type":"turn.failed","error":"failed"}', 1),
            (CodexAdapter(), '{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}', 0),
            (CodexAdapter(), '{"type":"item.completed","item":{"type":"agent_message","phase":"commentary","text":"working..."}}', 65),
            (CodexAdapter(), '{"type":"item.completed","item":{"type":"agent_message","phase":"partial_answer","text":"draft..."}}', 65),
            (CodexAdapter(), '{"type":"item.completed","item":{"type":"agent_message","phase":"PARTIAL_ANSWER","text":"draft..."}}', 65),
            (
                CodexAdapter(),
                '{"type":"item.completed","item":{"type":"agent_message","phase":"Commentary","text":"reading..."}}\n'
                '{"type":"item.completed","item":{"type":"agent_message","phase":"FINAL_ANSWER","text":"ok"}}\n'
                '{"type":"item.completed","item":{"type":"agent_message","phase":"partial_answer","text":"trailing draft"}}',
                0,
            ),
            (ClaudeCodeAdapter(), 'invalid', 65),
            (ClaudeCodeAdapter(), '{"result":"error","is_error":true}', 1),
            (ClaudeCodeAdapter(), '{"result":"ok"}', 0),
        ]:
            with patch(type(adapter).__module__ + ".run_subprocess_isolated",
                       return_value=(0, payload, "", 5, False)):
                reply = adapter.invoke(req)
                self.assertEqual(reply.exit_code, expected)
                if not expected:
                    self.assertEqual(reply.stdout, "ok")

    def test_codex_cache_filters_hidden_and_recovers_from_invalid_json(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"CODEX_HOME": home}):
            cache = Path(home) / "models_cache.json"
            fallback = discover_live_models("codex")
            cache.write_text(json.dumps({"models": [
                {"slug": "gpt-future", "visibility": "list"},
                {"slug": "gpt-private", "visibility": "hide"},
                {"slug": "gpt-future"}, None, {"slug": "  "},
            ]}))
            self.assertEqual(discover_live_models("codex")["models"], ["gpt-future"])
            cache.write_text("{")
            self.assertEqual(discover_live_models("codex"), fallback)

    def test_unknown_future_model_auto_profiles_without_code_changes(self) -> None:
        """AC-01: Unseen future model `gemini-9-ultra` enters pool with inferred family & balanced fallback."""
        fam, tier, caps = profile_model("gemini-9-ultra")
        self.assertEqual(fam, "gemini")
        self.assertEqual(tier, ModelTier.BALANCED)
        self.assertIn("backend_code", caps)
        self.assertIn("verification", caps)

        cfg = GridConfig(
            routing=RoutingConfig(auto_discover_harnesses=False),
            accounts={
                "future_gemini": AccountConfig(
                    account_id="future_gemini",
                    kind="subscription_oauth",
                    family="gemini",
                    harness="antigravity",
                    models=("gemini-9-ultra",),
                )
            },
        )
        routes = build_routes_from_config(cfg, probe_report={})
        self.assertEqual(len(routes), 1)
        self.assertEqual(routes[0].model, "gemini-9-ultra")
        self.assertTrue(routes[0].usable)

    def test_cross_family_verification_enforced_and_fallback_honestly_flagged(self) -> None:
        """AC-02: Verifier stage MUST pick non-openai route when implementer used openai."""
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(tmp)
            cfg = GridConfig(
                routing=RoutingConfig(
                    mode="auto",
                    strategy="quality_first",
                    enforce_cross_family_review=True,
                    preferred_families=("openai", "gemini", "deepseek"),
                )
            )
            r_openai = RouteSpec(
                node="local",
                harness="codex",
                account_id="openai_plus",
                family="openai",
                model="gpt-6.2-astra",
                tier=ModelTier.FLAGSHIP,
                capabilities=("reasoning", "backend_code", "verification"),
                cost_mode=CostMode.SUBSCRIPTION_QUOTA,
            )
            r_gemini = RouteSpec(
                node="local",
                harness="antigravity",
                account_id="gemini_sub",
                family="gemini",
                model="gemini-4-neon",
                tier=ModelTier.BALANCED,
                capabilities=("frontend_ui", "backend_code", "verification"),
                cost_mode=CostMode.SUBSCRIPTION_QUOTA,
            )
            r_deepseek = RouteSpec(
                node="local",
                harness="dsh",
                account_id="ds_api",
                family="deepseek",
                model="deepseek-v4-flash",
                tier=ModelTier.ECONOMY_FAST,
                capabilities=("fast_edit", "backend_code", "verification"),
                cost_mode=CostMode.METERED_API,
            )
            for r in (r_openai, r_gemini, r_deepseek):
                db.upsert_route(r)

            selector = SmartSelector(cfg, db)
            verify_stage = StageRequirement(
                stage_id="verify",
                role_type="verifier",
                required_capabilities=("verification",),
                exclude_families=("openai",),
            )
            ranked = selector.rank_routes(verify_stage)
            self.assertEqual(len(ranked), 3)
            # Even though openai is flagship & first preferred_family, non-openai MUST rank ahead!
            self.assertNotEqual(ranked[0].route.family, "openai")
            self.assertNotEqual(ranked[1].route.family, "openai")
            self.assertEqual(ranked[2].route.family, "openai")
            self.assertFalse(ranked[0].single_family_fallback)

            # If only openai remains (others in cooldown), fallback is allowed & flagged honestly
            db.set_cooldown(f"route:{r_gemini.route_id}", failure_class="rate_limit_429", reason="429")
            db.set_cooldown(f"route:{r_deepseek.route_id}", failure_class="rate_limit_429", reason="429")
            ranked_only = selector.rank_routes(verify_stage)
            self.assertEqual(len(ranked_only), 1)
            self.assertEqual(ranked_only[0].route.family, "openai")
            self.assertTrue(ranked_only[0].single_family_fallback)

    def test_model_usage_limit_allows_failover_without_blocking_sibling_models(self) -> None:
        message = "Error: You've hit your usage limit: Switch to a different model or set a Spend Limit."
        failure = classify_failure(exit_code=1, stderr=message)
        self.assertEqual(failure.bucket, FailureBucket.FAILOVER_ROUTE)
        self.assertEqual(failure.code, "rate_limit_429")
        self.assertEqual(failure.scope, "route")
        self.assertEqual(classify_failure(exit_code=1, stderr=message, check_failed=True).bucket,
                         FailureBucket.REPAIR_STAGE)

    def test_classifier_strictly_separates_failover_repair_and_fail_closed(self) -> None:
        """AC-03 & AC-04: 429 fails over; pytest failure triggers REPAIR_STAGE (never failover); security halts."""
        f_429 = classify_failure(
            exit_code=1,
            stderr="Error 429 RESOURCE_EXHAUSTED resets_at=2026-12-06T18:00:00Z",
        )
        self.assertEqual(f_429.bucket, FailureBucket.FAILOVER_ROUTE)
        self.assertEqual(f_429.code, "rate_limit_429")
        self.assertEqual(f_429.reset_at, "2026-12-06T18:00:00Z")
        self.assertEqual(extract_reset_at("resets_at: 2026-12-06T18:00:00+08:00"), "2026-12-06T18:00:00+08:00")

        f_sub = classify_failure(exit_code=1, stderr="InvalidSubscription: plan expired")
        self.assertEqual(f_sub.bucket, FailureBucket.FAILOVER_ROUTE)
        self.assertEqual(f_sub.scope, "account")

        f_test = classify_failure(exit_code=1, stderr="FAILED tests/test_math.py::test_add", check_failed=True)
        self.assertEqual(f_test.bucket, FailureBucket.REPAIR_STAGE)
        self.assertEqual(f_test.code, "acceptance_test_failed")

        f_sec = classify_failure(exit_code=0, security_violation="unauthorized_git_commit")
        self.assertEqual(f_sec.bucket, FailureBucket.FAIL_CLOSED)

    def test_generic_cli_adapter_and_env_isolation(self) -> None:
        os.environ["OP_SERVICE_ACCOUNT_TOKEN"] = "should-be-stripped"
        try:
            clean_env = build_clean_subprocess_env({"HGRID_TEST_FLAG": "1"})
            self.assertNotIn("OP_SERVICE_ACCOUNT_TOKEN", clean_env)
            self.assertEqual(clean_env["HGRID_TEST_FLAG"], "1")
        finally:
            os.environ.pop("OP_SERVICE_ACCOUNT_TOKEN", None)

        adapter = GenericCLIAdapter(
            "py-echo",
            [sys.executable, "-c", "import sys; print('MODEL=' + sys.argv[1])", "{model}"],
        )
        route = RouteSpec(
            node="local",
            harness="py-echo",
            account_id="acc",
            family="generic",
            model="demo-model-1",
        )
        with tempfile.TemporaryDirectory() as tmp:
            resp = adapter.invoke(
                HarnessRequest(task_id="t1", stage_id="s1", route=route, prompt="hi", cwd=Path(tmp))
            )
            self.assertEqual(resp.exit_code, 0)
            self.assertIn("MODEL=demo-model-1", resp.stdout)

        mock = MockHarnessAdapter()
        with tempfile.TemporaryDirectory() as tmp:
            mresp = mock.invoke(
                HarnessRequest(task_id="t1", stage_id="s1", route=route, prompt="hi", cwd=Path(tmp))
            )
            self.assertEqual(mresp.exit_code, 0)
            self.assertEqual(len(mock.calls), 1)

    def test_cli_doctor_and_routes_json(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as state_tmp:
            proc = subprocess.run(
                [sys.executable, "-m", "harnessgrid", "--state-dir", state_tmp, "doctor", "--json"],
                env={"PYTHONPATH": str(repo_root / "src"), "PATH": os.environ.get("PATH", "")},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertIn("harnesses", payload)

    def test_subscription_strictly_outranks_metered_api_until_exhausted(self) -> None:
        """Subscription-First, Metered-API-Last: healthy subscriptions always beat metered APIs in balanced/speed_first."""
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp))
            sub_route = RouteSpec(
                node="local",
                harness="codex",
                account_id="codex_sub",
                family="openai",
                model="gpt-6.2-sol",
                tier=ModelTier.BALANCED,
                capabilities=("backend_code", "fast_edit"),
                cost_mode=CostMode.SUBSCRIPTION_QUOTA,
            )
            metered_fast = RouteSpec(
                node="local",
                harness="dsh",
                account_id="deepseek_api",
                family="deepseek",
                model="deepseek-v4-flash",
                tier=ModelTier.ECONOMY_FAST,
                capabilities=("backend_code", "fast_edit"),
                cost_mode=CostMode.METERED_API,
            )
            db.upsert_route(sub_route)
            db.upsert_route(metered_fast)

            cfg = GridConfig(
                routing=RoutingConfig(
                    mode="auto",
                    strategy="balanced",
                    prefer_subscription_over_metered=True,
                    preferred_families=("deepseek", "openai"),
                )
            )
            selector = SmartSelector(cfg, db)
            stage = StageRequirement(
                stage_id="implement",
                role_type="implementer",
                required_capabilities=("backend_code",),
            )
            # Even when preferred_families puts deepseek first and strategy is speed_first, subscription still wins!
            for strat in ("balanced", "speed_first", "quota_saver"):
                ranked = selector.rank_routes(stage, strategy_override=strat)
                self.assertEqual(ranked[0].route.route_id, sub_route.route_id, msg=f"failed for {strat}")
                self.assertEqual(ranked[1].route.route_id, metered_fast.route_id)

            # Once the subscription is in cooldown, metered API seamlessly steps in as backup
            db.set_cooldown(
                f"account:{sub_route.account_id}",
                failure_class="rate_limit_429",
                reason="quota exhausted",
                reset_at="2099-01-01T00:00:00+00:00",
            )
            ranked_after = selector.rank_routes(stage, strategy_override="balanced")
            self.assertEqual(len(ranked_after), 1)
            self.assertEqual(ranked_after[0].route.route_id, metered_fast.route_id)

    def test_dsh_adapter_discovery_control_and_ui_honestly_report_model_selection_limit(self) -> None:
        """P0-1: dsh CLI has no --model flag; adapter, discovery, control plane & UI expose profile-default honestly."""
        from harnessgrid.control import ControlService
        from harnessgrid.harnesses import default_adapter_registry
        from harnessgrid.router.discovery import harness_supports_model_selection
        from harnessgrid.ui_assets import load_app_html

        adapters = default_adapter_registry()
        dsh = adapters["dsh"]
        agy = adapters["antigravity"]

        self.assertFalse(dsh.supports_model_selection)
        self.assertFalse(harness_supports_model_selection("dsh"))
        self.assertTrue(agy.supports_model_selection)
        self.assertTrue(harness_supports_model_selection("antigravity"))
        self.assertEqual(dsh.default_models, ("profile-default",))
        self.assertFalse(any("{model}" in part for part in dsh.command_template))
        self.assertIn("--approval-policy", dsh.command_template)
        self.assertIn("never", dsh.command_template)

        # Verify actual argv passed by dsh (no --model) and agy (read_only vs sandbox_write)
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            dsh_route = RouteSpec("local", "dsh", "ds_acc", "deepseek", "profile-default")
            with patch("harnessgrid.harnesses.generic_cli.run_subprocess_isolated", return_value=(0, "OK", "", 5, False)) as run:
                resp = dsh.invoke(HarnessRequest("t1", "s1", dsh_route, "hello", cwd, write_mode="read_only"))
            self.assertEqual(run.call_args.args[0], ["dsh", "--profile", "headless", "--approval-policy", "never", "hello"])
            self.assertNotIn("--model", run.call_args.args[0])
            self.assertEqual(resp.evidence_level, "profile_default")
            self.assertIsNone(resp.observed_model)

            agy_route = RouteSpec("local", "antigravity", "agy_acc", "gemini", "gemini-4-carbon")
            with patch("harnessgrid.harnesses.generic_cli.run_subprocess_isolated", return_value=(0, "OK", "", 5, False)) as run:
                agy.invoke(HarnessRequest("t1", "s1", agy_route, "hello", cwd, write_mode="read_only"))
            self.assertNotIn("--dangerously-skip-permissions", run.call_args.args[0])
            self.assertIn("--model", run.call_args.args[0])

            with patch("harnessgrid.harnesses.generic_cli.run_subprocess_isolated", return_value=(0, "OK", "", 5, False)) as run:
                agy.invoke(HarnessRequest("t1", "s2", agy_route, "edit", cwd, write_mode="sandbox_write"))
            self.assertIn("--dangerously-skip-permissions", run.call_args.args[0])

        # Discovery collapses legacy DSH model lists to profile-default
        live = discover_live_models("dsh")
        self.assertFalse(live["supported"])
        self.assertFalse(live["supports_model_selection"])
        self.assertEqual(live["source"], "cli_profile_default")
        self.assertEqual(live["models"], ["profile-default"])

        cfg = GridConfig(
            routing=RoutingConfig(auto_discover_harnesses=False),
            accounts={
                "deepseek_direct": AccountConfig(
                    account_id="deepseek_direct",
                    kind="metered_api",
                    family="deepseek",
                    harness="dsh",
                    models=("deepseek-v4-flash", "deepseek-v4-pro"),
                ),
                "codex_sub": AccountConfig(
                    account_id="codex_sub",
                    kind="subscription_oauth",
                    family="openai",
                    harness="codex",
                    models=("gpt-6.2-sol",),
                ),
            },
        )
        routes = build_routes_from_config(cfg, probe_report={})
        dsh_routes = [r for r in routes if r.harness == "dsh"]
        self.assertEqual([r.model for r in dsh_routes], ["profile-default"])

        # ControlService snapshot, plan, and sync_channel_models report supports_model_selection accurately
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = StateDB(root / "state")
            svc = ControlService(cfg, db, config_path=root / "config.toml")
            fake_probe = {
                "dsh": {"installed": True, "binary": "/usr/bin/dsh", "version": "0.2", "harness": "dsh", "models": ["profile-default"], "supports_model_selection": False},
                "codex": {"installed": True, "binary": "/usr/bin/codex", "version": "1.0", "harness": "codex", "models": ["gpt-6.2-sol"], "supports_model_selection": True},
            }
            with patch("harnessgrid.control.probe_local_harnesses", return_value=fake_probe):
                snap = svc.get_console_snapshot()
                plan = svc.plan_task(goal="review", workspace_path=str(root), playbook_id="council_decision")
            acc_by_id = {a["account_id"]: a for a in snap["accounts"]}
            self.assertFalse(acc_by_id["deepseek_direct"]["supports_model_selection"])
            self.assertEqual(acc_by_id["deepseek_direct"]["models"], ["profile-default"])
            self.assertTrue(acc_by_id["codex_sub"]["supports_model_selection"])

            avail_by_harness = {m["harness"]: m for m in plan["available_models"]}
            self.assertFalse(avail_by_harness["dsh"]["supports_model_selection"])
            self.assertEqual(avail_by_harness["dsh"]["model"], "profile-default")
            self.assertTrue(avail_by_harness["codex"]["supports_model_selection"])

            sync_res = svc.sync_channel_models(account_id="deepseek_direct")
            self.assertFalse(sync_res["supports_model_selection"])
            self.assertEqual(sync_res["discovered_models"], ["profile-default"])
            self.assertEqual(sync_res["removed_models"], ["deepseek-v4-flash", "deepseek-v4-pro"])

        html = load_app_html()
        self.assertIn("function _supportsModelSelection(", html)
        self.assertIn("supports_model_selection !== false", html)
        self.assertIn("该 CLI 不支持 --model 参数", html)
        self.assertIn("This CLI has no --model flag", html)


if __name__ == "__main__":
    unittest.main()
