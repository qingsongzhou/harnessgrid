"""Tests for Stage 1 (SmartPlanner flow & stage pruning) and Stage 2 (Auto-sensed quota abundance)."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from _env import IsolatedEnvTestCase
except ImportError:
    from tests._env import IsolatedEnvTestCase

from harnessgrid.config import parse_config_mapping
from harnessgrid.contracts import CostMode, ModelTier, QuotaTier, StageRequirement
from harnessgrid.control import ControlService
from harnessgrid.mcp_server import workflow_options
from harnessgrid.router.discovery import (
    build_routes_from_config,
    infer_quota_tier,
    parse_agy_usage_json,
    refresh_official_quota_profiles,
    sync_discovered_routes,
)
from harnessgrid.router.selector import SmartSelector
from harnessgrid.router.state_db import StateDB
from harnessgrid.workflow.planner import recommend_relay_stages


SAMPLE_AGY_USAGE_JSON = json.dumps(
    {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "description": "Models within this group: Gemini Neon, Gemini Carbon, Gemini Hydrogen",
                        "buckets": [
                            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.61, "reset_time": "2026-12-30T02:31:53Z"},
                            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.42, "reset_time": "2026-12-26T15:00:00Z"},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5",
                        "buckets": [
                            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.40, "reset_time": "2027-01-02T00:00:00Z"},
                            {"id": "3p-5h", "window": "5h", "remaining_fraction": 0.12, "reset_time": "2026-12-26T16:00:00Z"},
                        ],
                    },
                ]
            },
        },
    }
)


class SmartPlannerAndQuotaTests(IsolatedEnvTestCase):
    def test_stage1_mode_detection_and_four_relay_profiles(self) -> None:
        # 1. Explicit user mode overrides
        self.assertEqual(
            workflow_options({"goal": "并行评估这套路由重构方案的利弊"}),
            {"workflow_mode": "council"},
        )
        self.assertEqual(
            workflow_options({"goal": "接力实现登录鉴权优化方案"}),
            {"workflow_mode": "relay"},
        )

        # 2. 2-stage fast_impl: bugfix or frozen design_context
        fast_bug = recommend_relay_stages("修复 SQLite 并发写超时报错 bug")
        self.assertEqual(fast_bug["profile"], "fast_impl")
        self.assertEqual(fast_bug["active_stages"], ["implement", "verify"])
        self.assertTrue(fast_bug["auto_pruned"])

        fast_frozen = recommend_relay_stages("按设计实现完整用户中心界面与后端存储", design_context="Frozen spec v1")
        self.assertEqual(fast_frozen["profile"], "fast_impl")
        self.assertEqual(fast_frozen["active_stages"], ["implement", "verify"])

        # 3. 3-stage ui_impl: UI/layout task without backend architecture
        ui_only = recommend_relay_stages("优化选择卡片按钮布局与深色模式主题配色样式")
        self.assertEqual(ui_only["profile"], "ui_impl")
        self.assertEqual(ui_only["active_stages"], ["ui_design", "implement", "verify"])

        # 4. 3-stage arch_impl: backend/router/protocol task without UI
        arch_only = recommend_relay_stages("重构 SmartSelector 路由评分引擎与 SQLite 配额账本协议")
        self.assertEqual(arch_only["profile"], "arch_impl")
        self.assertEqual(arch_only["active_stages"], ["arch_design", "implement", "verify"])

        # 5. 4-stage full_relay: both UI and backend architecture, or generic bare trigger
        full_stack = recommend_relay_stages("开发实时监控卡片前端界面交互与后端守护进程 SQLite 状态机协议")
        self.assertEqual(full_stack["profile"], "full_relay")
        self.assertEqual(full_stack["active_stages"], ["ui_design", "arch_design", "implement", "verify"])
        self.assertFalse(full_stack["auto_pruned"])

        generic = recommend_relay_stages("接力实现")
        self.assertEqual(generic["profile"], "full_relay")
        self.assertEqual(generic["active_stages"], ["ui_design", "arch_design", "implement", "verify"])

        # 6. Explicit pinned_routes never get pruned
        pinned_keep = recommend_relay_stages(
            "重构后端路由选择器逻辑",
            pinned_routes={"ui_design": "local:antigravity:g:gemini-4-carbon"},
        )
        self.assertIn("ui_design", pinned_keep["active_stages"])

    def test_stage2_auto_sensing_channel_affinity_docs_and_agy_live_usage(self) -> None:
        # 1. Parse live `agy usage --json`
        parsed_usage = parse_agy_usage_json(SAMPLE_AGY_USAGE_JSON)
        self.assertAlmostEqual(parsed_usage["gemini"]["min_remaining"], 0.42)
        self.assertAlmostEqual(parsed_usage["third_party"]["min_remaining"], 0.12)

        # 2. Refresh official quota docs via mocked stdlib fetcher (offline-safe)
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            fake_md = (
                "Paid Google AI Pro includes Frontier Gemini models within your shared Gemini quota, "
                "plus paid-tier third-party models (Claude Opus 5.5, Claude Sonnet 5.5). Run `agy usage` (`--json`)."
            )
            doc_res = refresh_official_quota_profiles(
                state_dir,
                fetcher=lambda _url, _timeout: fake_md,
            )
            self.assertIn("antigravity", doc_res["profiles"])
            prof = doc_res["profiles"]["antigravity"]
            self.assertEqual(prof["native_abundant_families"], ["gemini"])
            self.assertIn("anthropic", prof["partner_scarce_families"])
            self.assertTrue(prof["supports_live_usage_cli"])

            # 3. Auto-sensing routes across mixed subscription accounts without manual quota tables
            cfg = parse_config_mapping(
                {
                    "version": 1,
                    "routing": {
                        "mode": "auto",
                        "strategy": "balanced",
                        "auto_discover_harnesses": False,
                        "enforce_cross_family_review": True,
                    },
                    "accounts": {
                        "gemini_sub": {
                            "kind": "subscription_oauth",
                            "family": "gemini",
                            "harness": "antigravity",
                            "models": ["gemini-4-carbon", "gemini-4-neon", "claude-opus-5-5", "claude-sonnet-5-5"],
                        },
                        "codex_plus": {
                            "kind": "subscription_oauth",
                            "family": "openai",
                            "harness": "codex",
                            "models": ["gpt-6.3-astra", "gpt-6.2-sol"],
                        },
                        "grok_build": {
                            "kind": "subscription_oauth",
                            "family": "xai",
                            "harness": "grok",
                            "models": ["grok-4.7"],
                        },
                    },
                }
            )
            routes = {r.model: r for r in build_routes_from_config(cfg)}
            self.assertEqual(routes["gemini-4-carbon"].quota_tier, QuotaTier.ABUNDANT)
            self.assertEqual(routes["gemini-4-neon"].quota_tier, QuotaTier.ABUNDANT)
            self.assertEqual(routes["claude-opus-5-5"].quota_tier, QuotaTier.SCARCE)
            self.assertEqual(routes["claude-sonnet-5-5"].quota_tier, QuotaTier.SCARCE)
            self.assertEqual(routes["gpt-6.2-sol"].quota_tier, QuotaTier.ABUNDANT)
            self.assertEqual(routes["gpt-6.3-astra"].quota_tier, QuotaTier.STANDARD)
            self.assertEqual(routes["grok-4.7"].quota_tier, QuotaTier.ABUNDANT)

            # Live low-quota telemetry (<15%) dynamically downgrades native abundant pool to scarce
            low_gemini = infer_quota_tier(
                harness="antigravity",
                account_family="gemini",
                model_name="gemini-4-neon",
                model_family="gemini",
                model_tier=ModelTier.BALANCED,
                cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                live_quota={"antigravity": {"gemini": {"min_remaining": 0.10}}},
            )
            self.assertEqual(low_gemini, QuotaTier.SCARCE)

            # 4. SmartSelector protects scarce Claude sub-quota on implementation,
            #    but exempts it on cross-family verification when other diverse channels are on cooldown!
            db = StateDB(state_dir)
            sync_discovered_routes(cfg, db, probe_report={})
            selector = SmartSelector(cfg, db)

            impl_stage = StageRequirement(
                stage_id="implement",
                role_type="implementer",
                write_mode="sandbox_write",
                required_capabilities=("frontend_ui", "backend_code"),
            )
            impl_decision = selector.select_routes(impl_stage)
            ranked_impl = impl_decision.ranked
            self.assertIn(ranked_impl[0].route.model, {"gemini-4-neon", "gemini-4-carbon"})
            # P0-3 hard filter: scarce Claude models MUST be hard-excluded when healthy non-scarce primary exists
            impl_models = [item.route.model for item in ranked_impl]
            self.assertNotIn("claude-sonnet-5-5", impl_models)
            self.assertNotIn("claude-opus-5-5", impl_models)
            excluded_by_model = {ex.route_id.split(":")[-1]: ex.reason for ex in impl_decision.excluded}
            self.assertEqual(excluded_by_model.get("claude-sonnet-5-5"), "scarce_excluded_healthy_primary_available")

            verify_stage = StageRequirement(
                stage_id="verify",
                role_type="verifier",
                write_mode="read_only",
                required_capabilities=("verification",),
                exclude_families=("gemini",),
            )
            # While Codex & Grok are healthy, non-scarce diverse routes take priority over scarce Claude
            ranked_verify_healthy = selector.rank_routes(verify_stage)
            self.assertIn(ranked_verify_healthy[0].route.family, {"openai", "xai"})

            # Put Codex & Grok accounts on cooldown -> Claude gets high-leverage exemption and takes verify!
            reset_iso = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(timespec="seconds")
            db.set_cooldown("account:codex_plus", failure_class="rate_limit_429", reason="429", reset_at=reset_iso)
            db.set_cooldown("account:grok_build", failure_class="rate_limit_429", reason="429", reset_at=reset_iso)
            ranked_verify_failover = selector.rank_routes(verify_stage)
            self.assertEqual(ranked_verify_failover[0].route.family, "anthropic")
            self.assertEqual(ranked_verify_failover[0].breakdown["quota_affinity"], 0.0)

            # 5. ControlService.plan_task integrates stage pruning + full_relay_roster + quota_tier metadata
            work = Path(tmp) / "repo"
            work.mkdir()
            ctl = ControlService(cfg, db)
            plan = ctl.plan_task(
                goal="修复路由器在高并发下的状态锁死 bug",
                workspace_path=str(work),
                playbook_id="app_builder",
                workflow={"workflow_mode": "relay"},
            )
            self.assertEqual([r["stage_id"] for r in plan["roster"]], ["implement", "verify"])
            self.assertEqual(plan["recommendation"]["profile"], "fast_impl")
            self.assertEqual(len(plan["full_relay_roster"]), 4)
            avail_by_model = {m["model"]: m for m in plan["available_models"]}
            self.assertEqual(avail_by_model["gemini-4-neon"]["quota_tier"], "abundant")
            self.assertEqual(avail_by_model["claude-opus-5-5"]["quota_tier"], "scarce")


if __name__ == "__main__":
    unittest.main()
