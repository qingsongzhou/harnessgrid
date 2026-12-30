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
from harnessgrid.contracts import CostMode, ModelTier, QuotaTier, RouteSpec, StageRequirement
from harnessgrid.control import ControlService
from harnessgrid.mcp_server import workflow_options
from harnessgrid.router.discovery import (
    build_routes_from_config,
    evaluate_quota_snapshot,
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
    def test_short_pool_keys_never_leak_between_subscriptions(self):
        from harnessgrid.router.discovery import build_routes_from_config

        def routes(accounts, buckets):
            config = parse_config_mapping({
                "version": 1, "routing": {"auto_discover_harnesses": False},
                "accounts": {key: {"kind": "subscription_oauth", "family": "gemini",
                                   "harness": "antigravity", "models": ["gemini-4-carbon"]}
                             for key in accounts},
            })
            return {r.account_id: r for r in build_routes_from_config(
                config, probe_report={}, live_quota={"antigravity": buckets},
            )}

        buckets = {"gemini": {"min_remaining": 0, "freshness": "fresh"}}
        single = routes(["first"], buckets)["first"]
        self.assertEqual(single.remaining_fraction, 0)
        buckets[single.quota_pool_id] = {"min_remaining": .75, "freshness": "fresh"}
        both = routes(["first", "second"], buckets)
        self.assertEqual(both["first"].remaining_fraction, .75)
        self.assertIsNone(both["second"].remaining_fraction)

    def test_headroom_and_exhaustion_across_selection_modes(self):
        from dataclasses import replace
        from harnessgrid.router.council_scheduler import _fresh_quota_tiebreak

        with tempfile.TemporaryDirectory() as tmp:
            selector = SmartSelector(parse_config_mapping({"version": 1}), StateDB(Path(tmp)))
            stage = StageRequirement("review", "verifier")
            routes = [
                RouteSpec("local", "mock", "sub", "family", model, quota_pool_id=model,
                          quota_freshness="fresh", remaining_fraction=left)
                for model, left in (("a", .03), ("b", .19), ("c", .55), ("d", .95))
            ]
            decision = selector.select_routes(stage, candidates=routes)
            self.assertEqual([r.route.model for r in decision.ranked], ["d", "c", "b", "a"])
            scores = [_fresh_quota_tiebreak(r, QuotaTier.STANDARD) for r in routes]
            self.assertTrue(all(a < b for a, b in zip(scores, scores[1:])))
            stale = [replace(r, quota_freshness="stale") for r in routes]
            self.assertEqual({r.breakdown["quota_affinity"] for r in
                              selector.select_routes(stage, candidates=stale).ranked}, {0.0})
            sibling = replace(routes[0], quota_pool_id="d", remaining_fraction=0, quota_freshness="unknown")
            primary = routes[-1].route_id
            for req in (replace(stage, pinned_route_id=primary),
                        replace(stage, confirmed_route_ids=(primary, routes[1].route_id))):
                result = selector.select_routes(req, candidates=[sibling, *routes[1:]])
                self.assertNotIn(primary, [r.route.route_id for r in result.ranked])
                self.assertIn("quota_exhausted", [item.reason for item in result.excluded])

    def test_shared_pool_filtered_before_scoring_and_low_quota_deprioritized(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            selector = SmartSelector(parse_config_mapping({"version": 1}), StateDB(Path(tmp)))
            routes = [
                RouteSpec("local", "mock", "sub", "family", model, quota_pool_id=pool,
                          quota_freshness="fresh", remaining_fraction=left)
                for model, pool, left in (("limited", "shared", 0), ("sibling", "shared", None),
                                          ("low", "second", .1), ("normal", "third", .4))
            ]
            stage = StageRequirement("review", "verifier", required_capabilities=("backend_code",))
            with patch.object(selector, "_score_capability", wraps=selector._score_capability) as score:
                decision = selector.select_routes(stage, candidates=routes)
            self.assertEqual([r.route.model for r in decision.ranked], ["normal", "low"])
            self.assertTrue(all(call.args[0].quota_pool_id != "shared" for call in score.call_args_list))
            self.assertEqual([e.reason for e in decision.excluded], ["quota_exhausted"] * 2)

    def test_preinvoke_rechecks_sibling_without_pool_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp))
            selector = SmartSelector(parse_config_mapping({"version": 1}), db)
            def route(model, left):
                return RouteSpec("local", "mock", "sub", "family", model, quota_pool_id="shared",
                                 quota_freshness="fresh", remaining_fraction=left)
            primary = route("a", .8)
            db.upsert_routes_batch([primary, route("b", .7)])
            self.assertTrue(selector._is_eligible(primary)[0])
            db.upsert_routes_batch([route("b", 0)])
            self.assertFalse(db.list_quota_pool_states())
            self.assertEqual(selector._is_eligible(primary), (False, "quota_exhausted"))

    def test_historical_hold_does_not_mislabel_the_new_reading(self):
        now = datetime.now(timezone.utc)
        snap = evaluate_quota_snapshot(
            quota_pool_id="shared", static_tier=QuotaTier.STANDARD, static_source="static_rule",
            cost_mode=CostMode.SUBSCRIPTION_QUOTA, now_dt=now,
            prior_pool_state={"exhausted": True, "observed_at": (now - timedelta(days=1)).isoformat(),
                              "reset_at": (now + timedelta(hours=1)).isoformat()},
            live_bucket={"observed_at": now.isoformat(), "min_remaining": .88})
        self.assertTrue(snap.exhausted)
        self.assertEqual(snap.freshness, "unknown")
        self.assertEqual(snap.latest_reading["remaining_fraction"], .88)
        self.assertEqual(snap.latest_reading["hold_reason"], "awaiting_reset")
        self.assertEqual(snap.latest_reading["freshness"], "fresh")

    def test_complete_fresh_windows_clear_prior_exhaustion_before_old_reset(self):
        now = datetime.now(timezone.utc)
        snap = evaluate_quota_snapshot(
            quota_pool_id="antigravity:gemini_sub:gemini", static_tier=QuotaTier.ABUNDANT, static_source="static_rule",
            cost_mode=CostMode.SUBSCRIPTION_QUOTA, now_dt=now,
            prior_pool_state={
                "exhausted": True,
                "observed_at": (now - timedelta(hours=16)).isoformat(),
                "reset_at": (now + timedelta(hours=24)).isoformat(),
                "windows_json": json.dumps([
                    {"window": "weekly", "remaining_fraction": 0.0, "reset_time": (now + timedelta(hours=24)).isoformat()},
                    {"window": "5h", "remaining_fraction": 1.0, "reset_time": None},
                ]),
            },
            live_bucket={
                "observed_at": now.isoformat(),
                "windows": [
                    {"window": "weekly", "remaining_fraction": 0.986, "reset_time": (now + timedelta(hours=24)).isoformat()},
                    {"window": "5h", "remaining_fraction": 0.975, "reset_time": (now + timedelta(hours=4)).isoformat()},
                ],
            },
        )
        self.assertFalse(snap.exhausted)
        self.assertEqual(snap.freshness, "fresh")
        self.assertAlmostEqual(snap.remaining_fraction, 0.975, places=3)
        self.assertIsNone(snap.latest_reading)

    def test_plan_task_clears_stale_pool_cooldown_after_fresh_recovery(self):
        cfg = parse_config_mapping({
            "version": 1,
            "routing": {"auto_discover_harnesses": False},
            "accounts": {
                "gemini_sub": {
                    "kind": "subscription_oauth",
                    "family": "gemini",
                    "harness": "antigravity",
                    "models": ["gemini-4-neon", "gemini-4-carbon", "claude-sonnet-5-5"],
                }
            },
        })
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp))
            now = datetime.now(timezone.utc).replace(microsecond=0)
            future_reset = (now + timedelta(hours=24)).isoformat()
            cache = db.state_dir / "live_quota_usage.json"
            cache.write_text(json.dumps({
                "observed_at": (now - timedelta(hours=12)).isoformat(),
                "harnesses": {
                    "antigravity": {
                        "gemini": {
                            "windows": [
                                {"window": "weekly", "remaining_fraction": 0.0, "reset_time": future_reset},
                                {"window": "5h", "remaining_fraction": 1.0, "reset_time": None},
                            ]
                        },
                        "third_party": {
                            "windows": [
                                {"window": "weekly", "remaining_fraction": 0.31, "reset_time": future_reset},
                            ]
                        },
                    }
                },
            }))
            # First sync records exhausted state and writes pool:antigravity:gemini_sub:gemini cooldown
            sync_discovered_routes(
                cfg,
                db,
                probe_report={"antigravity": {"installed": True}},
                allow_live_exec=False,
                now_dt=now - timedelta(hours=12),
            )
            self.assertIsNotNone(db.get_active_cooldown("pool:antigravity:gemini_sub:gemini", now_dt=now))
            # Now fresh full-window reading arrives showing Gemini recovered
            cache.write_text(json.dumps({
                "observed_at": now.isoformat(),
                "harnesses": {
                    "antigravity": {
                        "gemini": {
                            "windows": [
                                {"window": "weekly", "remaining_fraction": 0.98, "reset_time": future_reset},
                                {"window": "5h", "remaining_fraction": 0.95, "reset_time": (now + timedelta(hours=4)).isoformat()},
                            ]
                        },
                        "third_party": {
                            "windows": [
                                {"window": "weekly", "remaining_fraction": 0.31, "reset_time": future_reset},
                            ]
                        },
                    }
                },
            }))
            ctl = ControlService(cfg, db, config_path=Path(tmp) / "config.toml")
            from unittest.mock import patch
            with patch("harnessgrid.control.probe_local_harnesses", return_value={"antigravity": {"installed": True}}):
                plan = ctl.plan_task(
                    goal="评估产品描述并给出建议",
                    workspace_path=tmp,
                    playbook_id="council_decision",
                    now_dt=now,
                    persist_decision=False,
                )
            self.assertIsNone(db.get_active_cooldown("pool:antigravity:gemini_sub:gemini", now_dt=now))
            models = [m["model"] for m in plan["available_models"] if m["harness"] == "antigravity"]
            self.assertIn("gemini-4-neon", models)
            self.assertIn("gemini-4-carbon", models)
            self.assertIn("claude-sonnet-5-5", models)

    def test_partial_unnamed_windows_cannot_clear_exhaustion(self):
        now = datetime.now(timezone.utc)
        for key in ("—", "daily"):
            def window(left):
                return {"window": key, "remaining_fraction": left}
            for values, expected in [([.7], True), ([.7, .4], False)]:
                snap = evaluate_quota_snapshot(
                    quota_pool_id="shared", static_tier=QuotaTier.STANDARD, static_source="static_rule",
                    cost_mode=CostMode.SUBSCRIPTION_QUOTA, now_dt=now,
                    prior_pool_state={"exhausted": True, "windows_json": json.dumps([window(0), window(.7)])},
                    live_bucket={"observed_at": now.isoformat(), "windows": [window(v) for v in values]})
                self.assertEqual(snap.exhausted, expected)

    def test_expired_codex_pool_first_roster_before_async_probe(self):
        cfg = parse_config_mapping({
            "version": 1, "routing": {"auto_discover_harnesses": False},
            "accounts": {"sub": {"kind": "subscription_oauth", "family": "openai",
                                 "harness": "codex", "models": ["one", "two", "three"]}},
        })
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp))
            cache = db.state_dir / "live_quota_usage.json"
            now = datetime.now(timezone.utc).replace(microsecond=0)
            old = now - timedelta(hours=3)
            reset = now - timedelta(hours=2)
            def write(observed, fraction, end):
                cache.write_text(json.dumps({
                    "observed_at": observed.isoformat(),
                    "harnesses": {"codex": {"default": {"windows": [
                        {"window": "5h", "remaining_fraction": fraction, "reset_time": end.isoformat()},
                        {"window": "weekly", "remaining_fraction": .9},
                    ]}}},
                }))

            write(old, 0, reset)
            routes = sync_discovered_routes(cfg, db, now_dt=old)
            self.assertEqual(len(routes), 3)
            pool = routes[0].effective_quota_pool_id
            self.assertTrue(db.list_quota_pool_states()[pool]["exhausted"])
            # Even if a newer STALE (6-minute-old) positive probe exists before async refresh completes,
            # the closed prior window (>15m old, reset passed) must not keep the pool blocked.
            stale_snap = {}
            write(now - timedelta(minutes=6), .84, now + timedelta(hours=5))
            sync_discovered_routes(cfg, db, now_dt=now, out_snapshot=stale_snap, persist=False)
            self.assertNotIn("pool:" + pool, stale_snap["cooldowns"])
            self.assertFalse(stale_snap["pool_states"][pool]["exhausted"])
            write(old, 0, reset)
            before = {}
            sync_discovered_routes(cfg, db, now_dt=now, out_snapshot=before, persist=False)
            self.assertNotIn("pool:" + pool, before["cooldowns"])
            self.assertFalse(before["pool_states"][pool]["exhausted"])
            self.assertTrue(db.list_quota_pool_states()[pool]["exhausted"])
            routes = sync_discovered_routes(cfg, db, now_dt=now)
            self.assertTrue(all(r.remaining_fraction is None for r in routes))
            self.assertFalse(db.list_quota_pool_states()[pool]["exhausted"])
            selector = SmartSelector(cfg, db)
            self.assertTrue(all(selector._is_eligible(r)[0] for r in routes))
            write(now, .82, now + timedelta(hours=5))
            self.assertTrue(all(r.remaining_fraction == .82 for r in sync_discovered_routes(cfg, db, now_dt=now)))

    def test_quota_reset_does_not_clear_unproven_or_other_window_exhaustion(self):
        now = datetime.now(timezone.utc)
        old = (now - timedelta(hours=3)).isoformat()
        reset = (now - timedelta(hours=2)).isoformat()
        for observed, other in ((None, reset), (old, None), (old, (now + timedelta(days=1)).isoformat())):
            snapshot = evaluate_quota_snapshot(
                quota_pool_id="shared", static_tier=QuotaTier.ABUNDANT, static_source="static_rule",
                cost_mode=CostMode.SUBSCRIPTION_QUOTA, now_dt=now,
                prior_pool_state={"exhausted": True, "observed_at": observed, "reset_at": reset,
                                  "windows_json": json.dumps([
                                      {"window": "weekly", "remaining_fraction": 0, "reset_time": other},
                                  ])},
            )
            self.assertTrue(snapshot.exhausted)

    def test_window_exhaustion_and_confirmed_recovery(self):
        cfg = parse_config_mapping({
            "version": 1, "routing": {"auto_discover_harnesses": False},
            "accounts": {"sub": {"kind": "subscription_oauth", "family": "gemini",
                                 "harness": "antigravity",
                                 "models": ["gemini-4-neon", "gemini-4-carbon", "claude-sonnet-5-5"]}},
        })
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp))
            cache = db.state_dir / "live_quota_usage.json"
            now = datetime.now(timezone.utc).replace(microsecond=0)
            reset = now - timedelta(seconds=5)
            weekly = {"window": "weekly", "remaining_fraction": .8, "remaining_tokens": 123}
            short = {"window": "5h", "remaining_fraction": 0, "reset_time": reset.isoformat()}

            def write(offset, windows):
                cache.write_text(json.dumps({
                    "observed_at": (now + timedelta(seconds=offset)).isoformat(),
                    "harnesses": {"antigravity": {"gemini": {"windows": windows}}},
                }))

            write(-10, [weekly, short])
            ctl = ControlService(cfg, db, config_path=Path(tmp) / "config.toml")
            pools = ctl.get_console_snapshot()["accounts"][0]["quota_pools"]
            self.assertEqual(pools[0]["windows"][0]["remaining_tokens"], 123)
            self.assertIsNone(pools[0]["windows"][1]["remaining_tokens"])
            self.assertEqual(pools[0]["remaining_fraction"], 0)
            self.assertIsNone(pools[1]["remaining_fraction"])
            routes = db.list_routes()
            shared = [r for r in routes if r.family == "gemini"]
            self.assertEqual(len(shared), 2)
            selector = SmartSelector(cfg, db)
            stage = StageRequirement("review", "verifier", confirmed_route_ids=tuple(r.route_id for r in routes))
            self.assertEqual(len(selector.select_routes(stage).ranked), 1)
            pin = StageRequirement("review", "verifier", pinned_route_id=shared[1].route_id)
            cache.write_text("{")
            sync_discovered_routes(cfg, db)
            self.assertFalse(selector.select_routes(pin).ranked)
            write(-2, [weekly])
            ctl.engine._refresh_cached_quota(waiting=True)
            self.assertFalse(selector.select_routes(pin).ranked)
            write(0, [weekly, dict(short, remaining_fraction=.7)])
            ctl.engine._refresh_cached_quota()
            self.assertTrue(selector.select_routes(pin).ranked)

    def test_quota_parser_does_not_invent_percentages(self):
        data = json.loads(SAMPLE_AGY_USAGE_JSON)
        buckets = data["command"]["data"]["groups"][0]["buckets"]
        buckets[:] = [{"window": "weekly", "remaining_fraction": -1},
                      {"window": "5h", "remaining_tokens": 19}]
        result = parse_agy_usage_json(json.dumps(data))["gemini"]
        self.assertIsNone(result["min_remaining"])
        self.assertEqual(result["windows"][1]["remaining_tokens"], 19)
        buckets[1]["remaining_tokens"] = 0
        self.assertEqual(parse_agy_usage_json(json.dumps(data))["gemini"]["min_remaining"], 0)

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

            # Preliminary read-only scan step inside a relay implementation goal must not trigger read_only_conflict.
            from harnessgrid.workflow.planner import requires_read_only
            relay_with_scan = (
                "严格按照方案执行个人 Skills 落地迁移：\n"
                "1. 全盘只读扫描与核查先行；\n"
                "2. 初始化私有 Git 仓并编写 link.sh 完成迁移。"
            )
            self.assertFalse(requires_read_only(relay_with_scan))
            self.assertFalse(requires_read_only("Run a read-only scan first, then implement the fix."))
            self.assertTrue(requires_read_only("只读评审这个方案，禁止修改任何文件"))
            self.assertTrue(requires_read_only("read-only review of this PR"))
            scan_plan = ctl.plan_task(
                goal=relay_with_scan,
                workspace_path=str(work),
                playbook_id="code_strict",
            )
            self.assertTrue(scan_plan.get("ok"), scan_plan)
            self.assertEqual(scan_plan.get("view"), "plan")
            self.assertTrue(scan_plan.get("available_models"))


if __name__ == "__main__":
    unittest.main()
