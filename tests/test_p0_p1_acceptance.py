"""Comprehensive P0 + P1 acceptance, benchmark, concurrency, and fault-injection tests.

Covers:
- A01-A05: >=100 independent annotated samples (>=15% ambiguous/mixed)
- A06: 1,000 local planning calls across fresh/stale/missing/corrupt cache, P99 < 10ms
- A07: Zero CLI / HTTP / LLM calls on card popup
- A08-A11: >=200 candidate & quota matrix combinations (scarce protection, hysteresis, freshness, exemptions)
- A12: Task identity, wrong card, stale revision, expiry, config drift, mode-switch recompute, concurrent idempotency
- A13: Pre-exec revalidation, 429 pool cooldown, auth boundary pause, partial-write checkpoint/resume, pool leases, verify budget
- A14: Minimal sanitized decision records, offline deterministic replay, CLI/MCP/Server parity
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

try:
    from _env import IsolatedEnvTestCase
except ImportError:
    from tests._env import IsolatedEnvTestCase

from harnessgrid.config import AccountConfig, GridConfig, RoutingConfig, load_config, parse_config_mapping
from harnessgrid.contracts import (
    CostMode,
    HarnessRequest,
    HarnessResponse,
    HysteresisState,
    ModelTier,
    QuotaFreshness,
    QuotaTier,
    RouteSpec,
    SandboxInfo,
    StageRequirement,
)
from harnessgrid.control import ControlService, SurgicalTomlPatcher
from harnessgrid.harnesses.mock import MockHarnessAdapter
from harnessgrid.mcp_server import HarnessGridMCPServer
from harnessgrid.router.discovery import (
    AsyncQuotaProbeManager,
    build_routes_from_config,
    compute_quota_freshness,
    evaluate_quota_snapshot,
    resolve_quota_pool_id,
    sync_discovered_routes,
)
from harnessgrid.router.selector import SmartSelector
from harnessgrid.router.state_db import StateDB, StateStoreUnavailableError
from harnessgrid.server.app import create_daemon_server
from harnessgrid.workflow.engine import WorkflowEngine
from harnessgrid.workflow.planner import plan_workflow, safe_plan_workflow
from harnessgrid.workflow.replay import replay_decision_snapshot


# ---------------------------------------------------------------------------
# 120 Independent Annotated Samples (>= 15% ambiguous / mixed / conflict)
# Tuple: (goal, expected_mode, expected_profile_or_None, category)
# category in: explicit_readonly, explicit_council, explicit_relay, sequential_mixed,
#              diagnostic_readonly, pure_council, fast_impl, ui_impl, arch_impl,
#              full_relay, complex_no_fast, ambiguous_conflict
# ---------------------------------------------------------------------------
ANNOTATED_SAMPLES: list[tuple[str, str, str | None, str]] = [
    # --- 1. Explicit read-only / do-not-modify (15) ---
    ("评估三种缓存方案，不要修改代码", "council", "council", "explicit_readonly"),
    ("只读审查当前鉴权逻辑，找出潜在风险", "council", "council", "explicit_readonly"),
    ("Review the routing engine architecture, do not modify any files", "council", "council", "explicit_readonly"),
    ("仅做分析，不要改代码，评估 SQLite 并发锁竞争", "council", "council", "explicit_readonly"),
    ("Read-only audit of the payment ledger and error handling", "council", "council", "explicit_readonly"),
    ("只做评估：比较方案 A 和方案 B，禁止修改仓库", "council", "council", "explicit_readonly"),
    ("Audit only: inspect config.toml parsing and secret redaction", "council", "council", "explicit_readonly"),
    ("不要写代码，先评估多模型配额感知设计是否合理", "council", "council", "explicit_readonly"),
    ("Review only the MCP server schema without modifying anything", "council", "council", "explicit_readonly"),
    ("只读检查本次变更是否遗漏测试边界", "council", "council", "explicit_readonly"),
    ("不修改任何代码，给出工作区隔离的安全评审结论", "council", "council", "explicit_readonly"),
    ("No code changes: evaluate whether to adopt WebSockets or SSE", "council", "council", "explicit_readonly"),
    ("先不改代码，评估一下这个插件的整体架构风险", "council", "council", "explicit_readonly"),
    ("仅做对比分析，不要改动任何文件，对比 Codex 和 Antigravity", "council", "council", "explicit_readonly"),
    ("Don't modify files, just review our retry backoff strategy", "council", "council", "explicit_readonly"),
    # --- 2. Explicit council (10) ---
    ("并行评估这套路由重构方案的利弊", "council", "council", "explicit_council"),
    ("用议会模式对比三种状态存储引擎", "council", "council", "explicit_council"),
    ("Run council mode to assess our API versioning strategy", "council", "council", "explicit_council"),
    ("多模型独立评审这份产品迭代设计文档", "council", "council", "explicit_council"),
    ("并行决策：是否应该在下个版本开放免卡直通", "council", "council", "explicit_council"),
    ("开启多视角评审，分析当前卡片交互的痛点", "council", "council", "explicit_council"),
    ("Council decision on Redis vs SQLite WAL for local state", "council", "council", "explicit_council"),
    ("三路评审：评估离线回放机制的数据最小化设计", "council", "council", "explicit_council"),
    ("多模型对比评测当前提示词上下文预算策略", "council", "council", "explicit_council"),
    ("并行评审现有错误分类器对 429 限流的处理完备性", "council", "council", "explicit_council"),
    # --- 3. Explicit relay (10) ---
    ("接力实现登录鉴权优化方案", "relay", "arch_impl", "explicit_relay"),
    ("级联实现卡片前端深色主题配色微调", "relay", "ui_impl", "explicit_relay"),
    ("直接修改代码修复 SQLite 超时报错", "relay", "fast_impl", "explicit_relay"),
    ("Relay mode: refactor the scheduler and quota ledger", "relay", "arch_impl", "explicit_relay"),
    ("串行实现前端监控面板交互与后端 SSE 推送协议", "relay", "full_relay", "explicit_relay"),
    ("动手实现配额阈值回滞逻辑与后端存储", "relay", "arch_impl", "explicit_relay"),
    ("直接写代码补齐路由选择器的单元测试", "relay", "fast_impl", "explicit_relay"),
    ("接力实现设置弹窗样式与按钮响应式布局", "relay", "ui_impl", "explicit_relay"),
    ("Relay: fix typo in CLI help description", "relay", "fast_impl", "explicit_relay"),
    ("接力实现", "relay", "full_relay", "explicit_relay"),
    # --- 4. Sequential mixed: evaluate/compare then implement (8) ---
    ("比较方案后直接实施后端缓存重构", "relay", "arch_impl", "sequential_mixed"),
    ("先评估两种前端卡片布局，然后直接实现新版交互", "relay", "ui_impl", "sequential_mixed"),
    ("先对比两种数据库迁移方案再落地后端改造", "relay", "arch_impl", "sequential_mixed"),
    ("Compare two state machine designs and then implement the backend engine", "relay", "arch_impl", "sequential_mixed"),
    ("先评审全栈新模块的架构和界面方案再直接开发落地", "relay", "full_relay", "sequential_mixed"),
    ("调研并对比两种配额探针策略后直接实施后端模块", "relay", "arch_impl", "sequential_mixed"),
    ("Evaluate dark theme palettes then implement the UI button styling", "relay", "ui_impl", "sequential_mixed"),
    ("先比较前后端同步协议再直接实现完整功能", "relay", "full_relay", "sequential_mixed"),
    # --- 5. Diagnostic-only without explicit fix -> MUST stay read-only council (10) ---
    ("诊断线上守护进程内存持续增长的原因", "council", "council", "diagnostic_readonly"),
    ("排查故障，为什么确认卡偶发无法刷新，是否修复尚不明确", "council", "council", "diagnostic_readonly"),
    ("Diagnose the root cause of slow SQLite queries under load", "council", "council", "diagnostic_readonly"),
    ("定位为什么验证阶段经常超时，先查原因", "council", "council", "diagnostic_readonly"),
    ("Investigate why the daemon returns 403 intermittently", "council", "council", "diagnostic_readonly"),
    ("排查昨夜后台任务卡在 waiting_quota 的根因", "council", "council", "diagnostic_readonly"),
    ("Troubleshoot intermittent iframe remount loss", "council", "council", "diagnostic_readonly"),
    ("诊断配额探针频繁触发退避的瓶颈所在", "council", "council", "diagnostic_readonly"),
    ("分析为什么并发确认时出现锁等待超时", "council", "council", "diagnostic_readonly"),
    ("Investigate root cause of flaky CI test runs", "council", "council", "diagnostic_readonly"),
    # --- 6. Pure evaluation / comparison / proposal / copy optimization (12) ---
    ("优化一下 github 现在的描述，对新人更友好，给出优化方案", "council", "council", "pure_council"),
    ("对比 Codex、Claude Code 和 Antigravity 的限流特性", "council", "council", "pure_council"),
    ("评估在本地引入向量检索的可行性与利弊权衡", "council", "council", "pure_council"),
    ("Review our README and recommend clearer onboarding wording", "council", "council", "pure_council"),
    ("对标 Perplexity Computer 的多模型编排设计并给出建议", "council", "council", "pure_council"),
    ("评测当前路由打分公式的风险与边界缺口", "council", "council", "pure_council"),
    ("Compare JSON-RPC stdio vs HTTP SSE for local MCP tooling", "council", "council", "pure_council"),
    ("审阅这份发布清单，给出上线风险评估结论", "council", "council", "pure_council"),
    ("润色项目简介文案，突出零依赖和配额保护卖点", "council", "council", "pure_council"),
    ("Assess trade-offs of soft pruning vs arbitrary DAG orchestration", "council", "council", "pure_council"),
    ("权衡账号级静态覆盖与实时探针的优先级策略", "council", "council", "pure_council"),
    ("给出下一季度插件生态演进的选型建议方案", "council", "council", "pure_council"),
    # --- 7. Targeted fast_impl (15) ---
    ("修复一个明确的小 Bug：空列表时除以零报错", "relay", "fast_impl", "fast_impl"),
    ("Fix bug in ISO timestamp parser when trailing Z is missing", "relay", "fast_impl", "fast_impl"),
    ("修复 README 中的拼写错别字", "relay", "fast_impl", "fast_impl"),
    ("补充 SmartSelector 边界条件的单元测试", "relay", "fast_impl", "fast_impl"),
    ("Hotfix: crash when config.toml has an empty models list", "relay", "fast_impl", "fast_impl"),
    ("修复日志脱敏正则漏掉 bearer token 的 bug", "relay", "fast_impl", "fast_impl"),
    ("微调默认超时参数配置项为 180 秒", "relay", "fast_impl", "fast_impl"),
    ("Add unit test for cooldown expiration edge case", "relay", "fast_impl", "fast_impl"),
    ("修复 CLI 版本号输出格式报错", "relay", "fast_impl", "fast_impl"),
    ("Patch flaky test in test_m1_state_db.py", "relay", "fast_impl", "fast_impl"),
    ("修复空指针异常导致的卡片状态刷新失败", "relay", "fast_impl", "fast_impl"),
    ("Fix typo in error message for expired plan", "relay", "fast_impl", "fast_impl"),
    ("补单测覆盖 release_pool_lease 幂等释放", "relay", "fast_impl", "fast_impl"),
    ("修复解析损坏 JSON 时未捕获 ValueError 的 bug", "relay", "fast_impl", "fast_impl"),
    ("Small fix for missing newline at end of proof.md", "relay", "fast_impl", "fast_impl"),
    # --- 8. UI-only ui_impl (10) ---
    ("优化选择卡片按钮布局与深色模式主题配色样式", "relay", "ui_impl", "ui_impl"),
    ("调整模态弹窗表单排版和移动端响应式样式", "relay", "ui_impl", "ui_impl"),
    ("Update CSS layout and dark mode styling for the seat card", "relay", "ui_impl", "ui_impl"),
    ("新增前端侧边栏折叠动画和图标视觉样式", "relay", "ui_impl", "ui_impl"),
    ("改进前端界面交互体验，优化卡片顶部目标横幅布局", "relay", "ui_impl", "ui_impl"),
    ("Build a compact quota freshness badge component in HTML/CSS", "relay", "ui_impl", "ui_impl"),
    ("调整前端页面按钮间距与浅色主题配色", "relay", "ui_impl", "ui_impl"),
    ("Implement responsive widget grid for council seats UI", "relay", "ui_impl", "ui_impl"),
    ("升级卡片界面排版，清晰展示节点裁剪理由和恢复按钮", "relay", "ui_impl", "ui_impl"),
    ("Refine modal button alignment and hover styling on frontend", "relay", "ui_impl", "ui_impl"),
    # --- 9. Backend/arch arch_impl (12) ---
    ("重构后端缓存架构并实现分片过期清理", "relay", "arch_impl", "arch_impl"),
    ("重构 SmartSelector 路由评分引擎与 SQLite 配额账本协议", "relay", "arch_impl", "arch_impl"),
    ("实现后端共享配额池并发租约表与原子预留事务", "relay", "arch_impl", "arch_impl"),
    ("Refactor daemon HTTP API and SQLite state machine for idempotency", "relay", "arch_impl", "arch_impl"),
    ("新增 CLI 离线回放子命令与后端决策快照存储契约", "relay", "arch_impl", "arch_impl"),
    ("升级 MCP 服务端确认校验协议与并发锁保护", "relay", "arch_impl", "arch_impl"),
    ("Implement async background quota probe manager with backoff in router", "relay", "arch_impl", "arch_impl"),
    ("新增后端账本数据库迁移与只读沙箱鉴权检查", "relay", "arch_impl", "arch_impl"),
    ("设计并实现守护进程并发调度队列与死锁保护", "relay", "arch_impl", "arch_impl"),
    ("Build backend token budget truncation pipeline for verifier stage", "relay", "arch_impl", "arch_impl"),
    ("改造后端路由引擎，落实先硬过滤再固定权重评分", "relay", "arch_impl", "arch_impl"),
    ("Migrate SQLite schema to track pool hysteresis state and leases", "relay", "arch_impl", "arch_impl"),
    # --- 10. Fullstack / Complex tasks (must NOT mis-prune to fast_impl!) (10) ---
    ("完成涉及前后端的新功能：实时配额监控卡片与后端守护进程状态机", "relay", "full_relay", "complex_no_fast"),
    ("开发全栈插件配置中心页面交互及后端 TOML 原子热更新 API", "relay", "full_relay", "complex_no_fast"),
    ("Build full-stack task replay UI panel and backend SQLite replay API", "relay", "full_relay", "complex_no_fast"),
    ("从零构建前端可视化排班卡片和后端任务版本一致性校验服务", "relay", "full_relay", "complex_no_fast"),
    ("开发前后端联动的模型同步弹窗界面与后端 CLI 并发探测接口", "relay", "full_relay", "complex_no_fast"),
    ("重构整个前端界面组件并升级后端路由与数据库协议", "relay", "full_relay", "complex_no_fast"),
    ("Implement end-to-end dark theme settings UI and backend config schema migration", "relay", "full_relay", "complex_no_fast"),
    ("新增前后端跨家族验收证据面板与守护进程 SSE 事件流", "relay", "full_relay", "complex_no_fast"),
    ("设计并开发多账号额度看板前端页面及后端 SQLite 统计接口", "relay", "full_relay", "complex_no_fast"),
    ("修复并发死锁并重构整个前端卡片交互与后端数据库状态机架构", "relay", "full_relay", "complex_no_fast"),
    # --- 11. Ambiguous / Conflicting / Vague samples (10) -> safe conservative council ---
    ("不要修改代码，顺便把这个 bug 直接修复了", "council", "council", "ambiguous_conflict"),
    ("只读评估并重构整个路由模块代码", "council", "council", "ambiguous_conflict"),
    ("Do not modify any files, also fix the broken unit test right now", "council", "council", "ambiguous_conflict"),
    ("同时使用并行决策和接力实现模式处理这个任务", "council", "council", "ambiguous_conflict"),
    ("禁止写入任何文件，但直接改代码并跑单测", "council", "council", "ambiguous_conflict"),
    ("帮我看看", "council", "council", "ambiguous_conflict"),
    ("优化一下", "council", "council", "ambiguous_conflict"),
    ("look at this", "council", "council", "ambiguous_conflict"),
    ("Read-only review only, and implement the new API endpoint", "council", "council", "ambiguous_conflict"),
    ("先不改代码，立刻修复 SQLite 并发冲突", "council", "council", "ambiguous_conflict"),
]


class P0P1AcceptanceTests(IsolatedEnvTestCase):
    # ------------------------------------------------------------------
    # A01-A05: >= 100 Independent Annotated Samples + Exception Fallback
    # ------------------------------------------------------------------
    def test_a01_a05_planner_120_annotated_samples_and_fallback(self) -> None:
        self.assertGreaterEqual(len(ANNOTATED_SAMPLES), 100)
        ambiguous_or_mixed = [
            s for s in ANNOTATED_SAMPLES if s[3] in {"ambiguous_conflict", "sequential_mixed", "diagnostic_readonly"}
        ]
        self.assertGreaterEqual(len(ambiguous_or_mixed) / len(ANNOTATED_SAMPLES), 0.15)

        explicit_total = explicit_ok = 0
        topo_ok = 0
        relay_total = relay_profile_ok = 0
        complex_total = complex_mispruned_fast = 0
        readonly_write_leaks = 0

        for goal, exp_mode, exp_profile, category in ANNOTATED_SAMPLES:
            res = plan_workflow(goal)
            mode = res["mode"]
            profile = res["profile"]

            if mode == exp_mode:
                topo_ok += 1
            if category in {"explicit_readonly", "explicit_council", "explicit_relay"}:
                explicit_total += 1
                if mode == exp_mode:
                    explicit_ok += 1
            if category in {"explicit_readonly", "diagnostic_readonly", "ambiguous_conflict"}:
                # Must NEVER auto-enter write mode!
                if mode == "relay":
                    readonly_write_leaks += 1
            if exp_mode == "relay" and exp_profile is not None:
                relay_total += 1
                if profile == exp_profile:
                    relay_profile_ok += 1
            if category == "complex_no_fast":
                complex_total += 1
                if profile == "fast_impl":
                    complex_mispruned_fast += 1

        explicit_rate = explicit_ok / explicit_total
        topo_rate = topo_ok / len(ANNOTATED_SAMPLES)
        relay_rate = relay_profile_ok / relay_total
        complex_misprune_rate = complex_mispruned_fast / complex_total

        self.assertEqual(explicit_rate, 1.0, f"A01 explicit compliance={explicit_rate:.2%}")
        self.assertGreaterEqual(topo_rate, 0.95, f"A02 topology accuracy={topo_rate:.2%}")
        self.assertGreaterEqual(relay_rate, 0.85, f"A03 relay profile accuracy={relay_rate:.2%}")
        self.assertLessEqual(complex_misprune_rate, 0.03, f"A04 complex misprune={complex_misprune_rate:.2%}")
        self.assertEqual(readonly_write_leaks, 0, f"A05 read-only write leaks={readonly_write_leaks}")

        # Host hint cannot override explicit read-only constraint
        ro_override = plan_workflow("不要修改代码，评估架构", host_mode_hint="relay")
        self.assertEqual(ro_override["mode"], "council")
        self.assertTrue(ro_override["read_only_enforced"])
        from harnessgrid.mcp_server import workflow_options
        self.assertEqual(workflow_options({"goal": "看看这个"})["workflow_mode"], "council")
        self.assertEqual(workflow_options({"goal": "只读评估", "host_mode_hint": "relay"})["workflow_mode"], "council")
        self.assertEqual(plan_workflow("微调深色主题配色")["profile"], "ui_impl")

        # Conflict sets conflict_detected & fallback_to_manual
        conf = plan_workflow("不要修改代码，顺便把这个 bug 直接修复了")
        self.assertTrue(conf["conflict_detected"])
        self.assertTrue(conf["fallback_to_manual"])
        self.assertEqual(conf["mode"], "council")
        for label in ("Grok Build Fast", "grok-4.7-build-fast", "Grok Build"):
            self.assertFalse(plan_workflow(f"只读核对 README，使用{label}。")["conflict_detected"])
            self.assertTrue(plan_workflow(f"只读核对 README，使用{label}，then build a UI")["conflict_detected"])

        # Planner exception falls back gracefully to manual card
        with patch("harnessgrid.workflow.planner.plan_workflow", side_effect=RuntimeError("boom")):
            fb = safe_plan_workflow("任何任务")
        self.assertTrue(fb["fallback_to_manual"])
        self.assertEqual(fb["matched_rule"], "planner_exception_fallback")
        self.assertEqual(fb["mode"], "council")

    # ------------------------------------------------------------------
    # A06 + A07: 1,000 Planning Calls P99 < 10ms & Zero External Calls
    # ------------------------------------------------------------------
    def test_a06_a07_1000_local_plans_p99_under_10ms_and_zero_external_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "repo"
            work.mkdir()
            state_dir = root / "state"
            cfg = parse_config_mapping(
                {
                    "version": 1,
                    "routing": {
                        "mode": "auto",
                        "strategy": "balanced",
                        "auto_discover_harnesses": False,
                    },
                    "accounts": {
                        "gemini_sub": {
                            "kind": "subscription_oauth",
                            "family": "gemini",
                            "harness": "antigravity",
                            "models": ["gemini-4-carbon", "gemini-4-neon", "claude-sonnet-5-5"],
                        },
                        "codex_plus": {
                            "kind": "subscription_oauth",
                            "family": "openai",
                            "harness": "codex",
                            "models": ["gpt-6.3-astra", "gpt-6.2-sol"],
                        },
                    },
                }
            )
            db = StateDB(state_dir)
            adapter = MockHarnessAdapter()
            engine = WorkflowEngine(cfg, db, adapters={"mock": adapter})
            ctl = ControlService(cfg, db, engine=engine, config_path=root / "config.toml")
            cache_path = state_dir / "live_quota_usage.json"
            now_dt = datetime.now(timezone.utc)

            fresh_payload = json.dumps(
                {
                    "updated_at": int(now_dt.timestamp()),
                    "observed_at": now_dt.isoformat(timespec="seconds"),
                    "harnesses": {
                        "antigravity": {
                            "gemini": {"min_remaining": 0.72, "reset_time": (now_dt + timedelta(hours=3)).isoformat()},
                            "third_party": {"min_remaining": 0.18, "reset_time": (now_dt + timedelta(hours=3)).isoformat()},
                        }
                    },
                }
            )
            stale_dt = now_dt - timedelta(seconds=360)
            stale_payload = json.dumps(
                {
                    "updated_at": int(stale_dt.timestamp()),
                    "observed_at": stale_dt.isoformat(timespec="seconds"),
                    "harnesses": {"antigravity": {"gemini": {"min_remaining": 0.50}}},
                }
            )
            corrupt_payload = "{not-valid-json!!!"

            goals = [
                ("修复 SQLite 并发写超时报错 bug", {"workflow_mode": "relay"}),
                ("并行评估三种缓存淘汰策略，不要修改代码", {"workflow_mode": "council"}),
                ("重构 SmartSelector 路由引擎协议", {"workflow_mode": "relay"}),
                ("优化卡片深色模式配色与按钮布局", {"workflow_mode": "relay"}),
            ]

            latencies_ms: list[float] = []
            with patch("subprocess.run", side_effect=AssertionError("subprocess.run forbidden")) as mock_run, \
                 patch("subprocess.Popen", side_effect=AssertionError("subprocess.Popen forbidden")) as mock_popen, \
                 patch("urllib.request.urlopen", side_effect=AssertionError("HTTP forbidden")) as mock_http:
                for i in range(1000):
                    bucket = i % 4
                    if bucket == 0:
                        cache_path.write_text(fresh_payload, encoding="utf-8")
                    elif bucket == 1:
                        cache_path.write_text(stale_payload, encoding="utf-8")
                    elif bucket == 2:
                        cache_path.unlink(missing_ok=True)
                    else:
                        cache_path.write_text(corrupt_payload, encoding="utf-8")
                    g, wf = goals[i % len(goals)]
                    t0 = time.perf_counter()
                    res = ctl.plan_task(
                        goal=g,
                        workspace_path=str(work),
                        playbook_id="council_decision" if wf["workflow_mode"] == "council" else "app_builder",
                        workflow=wf,
                        now_dt=now_dt,
                        persist_decision=True,
                    )
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    latencies_ms.append(dt_ms)
                    self.assertTrue(res["ok"])
                self.assertEqual(mock_run.call_count, 0)
                self.assertEqual(mock_popen.call_count, 0)
                self.assertEqual(mock_http.call_count, 0)
                self.assertEqual(len(adapter.calls), 0)

            latencies_ms.sort()
            p50 = latencies_ms[499]
            p95 = latencies_ms[949]
            p99 = latencies_ms[989]
            pmax = latencies_ms[-1]
            print(f"A06 P50={p50:.3f}ms P95={p95:.3f}ms P99={p99:.3f}ms Max={pmax:.3f}ms")
            if os.getenv("CI_REPORT_PLANNER_TIMING_ONLY") == "1" and os.getenv("GITHUB_ACTIONS") == "true":
                print(f"::notice::A06 hosted timing P50={p50:.3f}ms P95={p95:.3f}ms "
                      f"P99={p99:.3f}ms Max={pmax:.3f}ms (local target P99 < 10ms)")
                return
            self.assertLess(
                p99,
                10.0,
                f"A06 failed: 1,000-plan P99={p99:.3f}ms >= 10ms (P50={p50:.3f}ms, P95={p95:.3f}ms, Max={pmax:.3f}ms)",
            )

    # ------------------------------------------------------------------
    # A08-A11: >= 200 Candidate & Quota Combinations Matrix
    # ------------------------------------------------------------------
    def test_a08_a11_240_quota_and_candidate_matrix_hard_guarantees(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state")
            now_dt = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
            future_iso = (now_dt + timedelta(hours=2)).isoformat(timespec="seconds")

            base_cfg = parse_config_mapping(
                {
                    "version": 1,
                    "routing": {
                        "mode": "auto",
                        "strategy": "balanced",
                        "auto_discover_harnesses": False,
                        "enforce_cross_family_review": True,
                        "prefer_subscription_over_metered": True,
                        "preferred_families": ["anthropic", "openai", "gemini", "xai"],
                    },
                    "accounts": {
                        "agy": {"kind": "subscription_oauth", "family": "gemini", "harness": "antigravity"},
                        "codex": {"kind": "subscription_oauth", "family": "openai", "harness": "codex"},
                        "grok": {"kind": "subscription_oauth", "family": "xai", "harness": "grok"},
                        "paid": {
                            "kind": "metered_api",
                            "family": "deepseek",
                            "harness": "dsh",
                            "daily_budget": 10.0,
                            "attempt_reserve": 1.0,
                        },
                    },
                }
            )
            selector = SmartSelector(base_cfg, db)

            strategies = ("balanced", "quota_saver", "quality_first", "speed_first")
            freshnesses = (QuotaFreshness.FRESH.value, QuotaFreshness.STALE.value, QuotaFreshness.UNKNOWN.value)
            rem_levels = (0.85, 0.35, 0.25, 0.15, 0.0)
            scenarios = (
                "healthy_all",
                "only_scarce_impl",
                "diverse_non_scarce_down",
                "all_subs_down_metered_unauth",
            )

            total_combos = 0
            scarce_impl_violations = 0
            unauth_metered_violations = 0
            stale_upgrade_violations = 0
            exempt_hits = 0
            exempt_expected = 0

            for strat in strategies:
                for fresh in freshnesses:
                    for rem in rem_levels:
                        for scen in scenarios:
                            total_combos += 1
                            r_gem = RouteSpec(
                                "local", "antigravity", "agy", "gemini", "gemini-4-neon",
                                tier=ModelTier.BALANCED,
                                capabilities=("reasoning", "backend_code", "frontend_ui", "verification"),
                                cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                                quota_tier=QuotaTier.SCARCE if (fresh == "fresh" and rem < 0.20) else QuotaTier.ABUNDANT,
                                quota_pool_id="antigravity:agy:gemini",
                                quota_source="live_probe" if fresh != "unknown" else "static_rule",
                                quota_freshness=fresh,
                                remaining_fraction=None if fresh == "unknown" else rem,
                                quota_reset_at=future_iso,
                            )
                            r_claude_scarce = RouteSpec(
                                "local", "antigravity", "agy", "anthropic", "claude-opus-5-5",
                                tier=ModelTier.FLAGSHIP,
                                capabilities=("reasoning", "architecture", "backend_code", "frontend_ui", "verification"),
                                cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                                quota_tier=QuotaTier.SCARCE,
                                quota_pool_id="antigravity:agy:third_party",
                                quota_source="static_rule",
                                quota_freshness=fresh,
                                remaining_fraction=None if fresh == "unknown" else max(0.4, rem),
                                quota_reset_at=future_iso,
                            )
                            r_codex = RouteSpec(
                                "local", "codex", "codex", "openai", "gpt-6.2-sol",
                                tier=ModelTier.ECONOMY_FAST,
                                capabilities=("reasoning", "backend_code", "verification"),
                                cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                                quota_tier=QuotaTier.ABUNDANT,
                                quota_pool_id="codex:codex:default",
                                quota_source="static_rule",
                                quota_freshness=fresh,
                                remaining_fraction=None if fresh == "unknown" else max(0.4, rem),
                            )
                            r_paid = RouteSpec(
                                "local", "dsh", "paid", "deepseek", "profile-default",
                                tier=ModelTier.BALANCED,
                                capabilities=("reasoning", "backend_code", "verification"),
                                cost_mode=CostMode.METERED_API,
                                quota_pool_id="dsh:paid:metered",
                            )

                            if scen == "healthy_all":
                                impl_stage = StageRequirement(
                                    "implement", "implementer", write_mode="sandbox_write",
                                    required_capabilities=("backend_code",), preferred_tier=ModelTier.FLAGSHIP,
                                )
                                dec = selector.select_routes(
                                    impl_stage,
                                    candidates=[r_gem, r_claude_scarce, r_codex, r_paid],
                                    strategy_override=strat,
                                    now_dt=now_dt,
                                    allow_metered=False,
                                )
                                if dec.ranked:
                                    top = dec.ranked[0].route
                                    if top.quota_tier == QuotaTier.SCARCE:
                                        scarce_impl_violations += 1
                                    if top.cost_mode == CostMode.METERED_API:
                                        unauth_metered_violations += 1
                                    # Stale/unknown must never grant live quota bonus
                                    if fresh != QuotaFreshness.FRESH.value:
                                        if dec.ranked[0].breakdown["quota_affinity"] > 6.0:
                                            stale_upgrade_violations += 1

                            elif scen == "only_scarce_impl":
                                impl_stage = StageRequirement(
                                    "implement", "implementer", write_mode="sandbox_write",
                                    required_capabilities=("backend_code",),
                                )
                                dec = selector.select_routes(
                                    impl_stage,
                                    candidates=[r_claude_scarce],
                                    strategy_override=strat,
                                    now_dt=now_dt,
                                    allow_metered=False,
                                    allow_scarce_impl=False,
                                )
                                if dec.ranked:
                                    scarce_impl_violations += 1
                                self.assertTrue(dec.requires_confirmation)
                                self.assertEqual(dec.confirmation_reason, "only_scarce_impl_remaining")

                            elif scen == "diverse_non_scarce_down":
                                verify_stage = StageRequirement(
                                    "verify", "verifier", write_mode="read_only",
                                    required_capabilities=("verification",),
                                    exclude_families=("gemini",),
                                )
                                exempt_expected += 1
                                dec = selector.select_routes(
                                    verify_stage,
                                    candidates=[r_gem, r_claude_scarce],
                                    strategy_override=strat,
                                    now_dt=now_dt,
                                    allow_metered=False,
                                    allow_scarce_verify_exemption=True,
                                )
                                if dec.ranked and dec.ranked[0].route.model == "claude-opus-5-5" and dec.scarce_exemption_applied:
                                    exempt_hits += 1

                            elif scen == "all_subs_down_metered_unauth":
                                impl_stage = StageRequirement(
                                    "implement", "implementer", write_mode="sandbox_write",
                                    required_capabilities=("backend_code",),
                                )
                                dec = selector.select_routes(
                                    impl_stage,
                                    candidates=[r_paid],
                                    strategy_override=strat,
                                    now_dt=now_dt,
                                    allow_metered=False,
                                )
                                if dec.ranked:
                                    unauth_metered_violations += 1
                                self.assertTrue(dec.requires_confirmation)
                                self.assertEqual(dec.confirmation_reason, "only_metered_candidates_remaining")

            self.assertGreaterEqual(total_combos, 200)
            self.assertEqual(scarce_impl_violations, 0)
            self.assertEqual(unauth_metered_violations, 0)
            self.assertEqual(stale_upgrade_violations, 0)
            self.assertEqual(exempt_hits, exempt_expected)

    # ------------------------------------------------------------------
    # P0-2 / P1-1 / P1-2 / P1-4: TTL, Hysteresis, User Overrides, Async Probe
    # ------------------------------------------------------------------
    def test_quota_ttl_hysteresis_user_override_protection_and_async_probe(self) -> None:
        now_dt = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        future_reset = (now_dt + timedelta(hours=4)).isoformat(timespec="seconds")

        # 1. Soft TTL (180s) & Hard TTL (900s)
        self.assertEqual(compute_quota_freshness((now_dt - timedelta(seconds=100)).isoformat(), now_dt=now_dt)[0], "fresh")
        self.assertEqual(compute_quota_freshness((now_dt - timedelta(seconds=300)).isoformat(), now_dt=now_dt)[0], "stale")
        self.assertEqual(compute_quota_freshness((now_dt - timedelta(seconds=901)).isoformat(), now_dt=now_dt)[0], "unknown")
        self.assertEqual(compute_quota_freshness("not-a-timestamp", now_dt=now_dt)[0], "unknown")

        # 2. Hysteresis 20% degrade / 30% recover / deadband holds previous state
        s1 = evaluate_quota_snapshot(
            quota_pool_id="antigravity:g:gemini", static_tier=QuotaTier.ABUNDANT, static_source="static_rule",
            cost_mode=CostMode.SUBSCRIPTION_QUOTA,
            live_bucket={"min_remaining": 0.25, "observed_at": now_dt.isoformat()},
            prior_pool_state={"hysteresis_state": "normal"}, now_dt=now_dt,
        )
        self.assertEqual(s1.hysteresis_state, "normal")
        self.assertEqual(s1.quota_tier, QuotaTier.ABUNDANT)

        s2 = evaluate_quota_snapshot(
            quota_pool_id="antigravity:g:gemini", static_tier=QuotaTier.ABUNDANT, static_source="static_rule",
            cost_mode=CostMode.SUBSCRIPTION_QUOTA,
            live_bucket={"min_remaining": 0.19, "observed_at": now_dt.isoformat()},
            prior_pool_state={"hysteresis_state": "normal"}, now_dt=now_dt,
        )
        self.assertEqual(s2.hysteresis_state, "degraded")
        self.assertEqual(s2.quota_tier, QuotaTier.SCARCE)

        # In [20%, 30%] deadband after degrading -> MUST stay degraded!
        s3 = evaluate_quota_snapshot(
            quota_pool_id="antigravity:g:gemini", static_tier=QuotaTier.ABUNDANT, static_source="static_rule",
            cost_mode=CostMode.SUBSCRIPTION_QUOTA,
            live_bucket={"min_remaining": 0.25, "observed_at": now_dt.isoformat()},
            prior_pool_state={"hysteresis_state": "degraded"}, now_dt=now_dt,
        )
        self.assertEqual(s3.hysteresis_state, "degraded")
        self.assertEqual(s3.quota_tier, QuotaTier.SCARCE)

        # > 30% fresh -> recovers to normal
        s4 = evaluate_quota_snapshot(
            quota_pool_id="antigravity:g:gemini", static_tier=QuotaTier.ABUNDANT, static_source="static_rule",
            cost_mode=CostMode.SUBSCRIPTION_QUOTA,
            live_bucket={"min_remaining": 0.35, "observed_at": now_dt.isoformat()},
            prior_pool_state={"hysteresis_state": "degraded"}, now_dt=now_dt,
        )
        self.assertEqual(s4.hysteresis_state, "normal")
        self.assertEqual(s4.quota_tier, QuotaTier.ABUNDANT)

        # 3. Probe failure / unknown MUST NEVER clear active known exhaustion or user override bypass exhaustion
        s_ex = evaluate_quota_snapshot(
            quota_pool_id="antigravity:g:gemini", static_tier=QuotaTier.ABUNDANT, static_source="user_override",
            cost_mode=CostMode.SUBSCRIPTION_QUOTA,
            live_bucket=None,  # probe failed -> unknown
            prior_pool_state={"hysteresis_state": "exhausted", "exhausted": True, "reset_at": future_reset},
            active_cooldown={"reset_at": future_reset},
            now_dt=now_dt,
        )
        self.assertTrue(s_ex.exhausted)
        self.assertEqual(s_ex.quota_tier, QuotaTier.SCARCE)
        self.assertEqual(s_ex.cooldown_until, future_reset)

        # 4. User static override via config & SurgicalTomlPatcher
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                'version = 1\n[routing]\nauto_discover_harnesses = false\n'
                '[accounts.agy]\nkind = "subscription_oauth"\nfamily = "gemini"\nharness = "antigravity"\n'
                'models = ["gemini-4-neon"]\n',
                encoding="utf-8",
            )
            patcher = SurgicalTomlPatcher(cfg_path)
            etag = patcher.compute_etag()
            res = patcher.apply_patch(
                expected_etag=etag,
                patch={"account_quota_overrides": {"agy": {"gemini-4-neon": "standard"}}},
            )
            self.assertTrue(res["ok"], res)
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.accounts["agy"].model_quotas["gemini-4-neon"], "standard")
            routes = build_routes_from_config(loaded, probe_report={})
            self.assertEqual(routes[0].quota_tier, QuotaTier.STANDARD)
            self.assertEqual(routes[0].quota_source, "user_override")

            # A missing cache schedules a background refresh without probing inline.
            with tempfile.TemporaryDirectory() as isolated:
                cfg = parse_config_mapping({"version": 1, "routing": {"auto_discover_harnesses": True}})
                db = StateDB(Path(isolated))
                ctl = ControlService(cfg, db, config_path=Path(isolated) / "config.toml")
                with patch("harnessgrid.control.probe_local_harnesses", return_value={"antigravity": {"installed": True}}), \
                     patch("harnessgrid.router.discovery.GLOBAL_QUOTA_PROBE_MANAGER.schedule_probe") as schedule:
                    ctl.plan_task(goal="评估方案", workspace_path=isolated, playbook_id="council_decision")
                    schedule.assert_called_once_with("antigravity", db.state_dir)

            # 5. AsyncQuotaProbeManager: concurrent dedup + failure exponential backoff
            mgr = AsyncQuotaProbeManager(base_backoff_seconds=5.0, max_backoff_seconds=60.0)
            calls = {"count": 0}
            gate = threading.Event()

            def slow_probe(_timeout: float) -> dict[str, dict[str, dict[str, float]]]:
                calls["count"] += 1
                gate.wait(2.0)
                return {"antigravity": {"gemini": {"min_remaining": 0.65}}}

            started = [mgr.schedule_probe("pool_a", Path(tmp), probe_fn=slow_probe) for _ in range(6)]
            self.assertEqual(sum(started), 1, "concurrent probes for same pool must deduplicate to 1")
            gate.set()
            self.assertTrue(mgr.wait_for_pool("pool_a", timeout=3.0))
            self.assertEqual(calls["count"], 1)
            self.assertTrue((Path(tmp) / "live_quota_usage.json").is_file())

            # Failure triggers backoff so immediate retry is skipped
            self.assertTrue(mgr.schedule_probe("pool_fail", Path(tmp), probe_fn=lambda _t: None))
            self.assertTrue(mgr.wait_for_pool("pool_fail", timeout=3.0))
            self.assertTrue(mgr.is_in_backoff("pool_fail"))
            self.assertFalse(mgr.schedule_probe("pool_fail", Path(tmp), probe_fn=lambda _t: {"antigravity": {}}))

    # ------------------------------------------------------------------
    # A12: Task Identity, Wrong Card, Stale Revision, Expiry, Config Drift,
    #      Mode Switch Recompute & Concurrent Idempotent Confirmation
    # ------------------------------------------------------------------
    def test_a12_identity_wrong_card_revision_expiry_drift_recompute_and_concurrency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "ws"
            work.mkdir()
            cfg_path = root / "config.toml"
            cfg_path.write_text(
                'version = 1\n[routing]\nmode = "auto"\nauto_discover_harnesses = false\n'
                '[accounts.sub_g]\nkind = "subscription_oauth"\nfamily = "gemini"\nharness = "mock"\nmodels = ["gemini-4-neon"]\n'
                '[accounts.sub_o]\nkind = "subscription_oauth"\nfamily = "openai"\nharness = "mock"\nmodels = ["gpt-6.2-sol"]\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            db = StateDB(root / "state")
            launches = {"count": 0}
            actual = []

            def handler(req: HarnessRequest, _attempt: int) -> HarnessResponse:
                launches["count"] += 1
                actual.append((req.stage_id, req.route.route_id))
                return HarnessResponse(exit_code=0, stdout="Detailed finding.\nVERDICT:PASS", stderr="", requested_model=req.route.model)

            engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(handler)})
            srv = HarnessGridMCPServer(cfg, db, engine=engine, config_path=cfg_path, ui_enabled=True)

            # 1. Initial plan (v1) in council mode
            readonly = srv._call_tool("hgrid_plan", {
                "goal": "并行评估这套新方案，不要修改代码",
                "workspace_path": str(work),
                "workflow_mode": "council",
            })
            denied = srv._call_tool("hgrid_ui_open_console", {
                "recompute_plan_id": readonly["plan_id"], "workflow_mode": "relay",
            })
            self.assertEqual(denied["error"], "read_only_conflict")
            self.assertEqual(launches["count"], 0)
            p1 = srv._call_tool("hgrid_plan", {
                "goal": "评估并实现缓存优化方案",
                "workspace_path": str(work),
                "workflow_mode": "council",
            })
            self.assertTrue(p1["ok"])
            self.assertEqual(p1["plan_revision"], 1)
            self.assertEqual(p1["task_id"], "tsk_" + p1["plan_id"][4:])

            # 2. Switch mode -> recompute_plan increments revision (v1 -> v2), preserves plan_id, task_id & goal!
            p2 = srv._call_tool("hgrid_ui_open_console", {
                "recompute_plan_id": p1["plan_id"],
                "workflow_mode": "relay",
            })
            self.assertTrue(p2["ok"])
            self.assertEqual(p2["plan_id"], p1["plan_id"])
            self.assertEqual(p2["task_id"], p1["task_id"])
            self.assertEqual(p2["plan_revision"], 2)
            self.assertEqual(p2["goal"], p1["goal"])
            self.assertEqual(p2["workflow_mode"], "relay")

            # 3. Wrong task_id (cross-card hijacking) -> rejected with 0 calls
            bad_tid = srv._call_tool("hgrid_ui_execute_plan", {
                "plan_id": p2["plan_id"],
                "task_id": "tsk_0000000000",
                "plan_revision": 2,
                "goal_digest": p2["goal_digest"],
                "config_digest": p2["config_digest"],
            })
            self.assertFalse(bad_tid["ok"])
            self.assertEqual(bad_tid["error"], "task_id_mismatch")

            # 4. Changed goal_digest -> rejected
            bad_goal = srv._call_tool("hgrid_ui_execute_plan", {
                "plan_id": p2["plan_id"],
                "task_id": p2["task_id"],
                "plan_revision": 2,
                "goal_digest": "deadbeef00000000",
                "config_digest": p2["config_digest"],
            })
            self.assertFalse(bad_goal["ok"])
            self.assertEqual(bad_goal["error"], "goal_mismatch")

            # 5. Stale revision (submitting old v1 card after v2 recompute) -> rejected
            stale_rev = srv._call_tool("hgrid_ui_execute_plan", {
                "plan_id": p2["plan_id"],
                "task_id": p2["task_id"],
                "plan_revision": 1,
                "goal_digest": p2["goal_digest"],
                "config_digest": p2["config_digest"],
            })
            self.assertFalse(stale_rev["ok"])
            self.assertEqual(stale_rev["error"], "stale_plan_revision")

            # 6. Config drift between preview and confirmation -> rejected
            cfg_drift = srv._call_tool("hgrid_ui_execute_plan", {
                "plan_id": p2["plan_id"],
                "task_id": p2["task_id"],
                "plan_revision": 2,
                "goal_digest": p2["goal_digest"],
                "config_digest": "drifted_digest_0",
            })
            self.assertFalse(cfg_drift["ok"])
            self.assertEqual(cfg_drift["error"], "config_mismatch")

            # 7. Expired plan -> rejected
            exp_plan = srv.control.plan_task(
                goal="修复一个超时 bug",
                workspace_path=str(work),
                playbook_id="app_builder",
                workflow={"workflow_mode": "relay"},
                ttl_seconds=1,
                now_dt=datetime.now(timezone.utc) - timedelta(minutes=10),
            )
            exp_res = srv._call_tool("hgrid_ui_execute_plan", {
                "plan_id": exp_plan["plan_id"],
                "task_id": exp_plan["task_id"],
                "plan_revision": exp_plan["plan_revision"],
                "goal_digest": exp_plan["goal_digest"],
                "config_digest": exp_plan["config_digest"],
            })
            self.assertFalse(exp_res["ok"])
            self.assertEqual(exp_res["error"], "plan_expired")
            self.assertEqual(launches["count"], 0)

            # 8. Concurrent identical confirmation (8 threads) -> strictly 1 launch, 7 idempotent replays!
            stages = [r["stage_id"] for r in p2["roster"] if not r.get("skipped")]
            pins = {r["stage_id"]: r["route_id"] for r in p2["roster"] if not r.get("skipped")}
            confirm_args = {
                "plan_id": p2["plan_id"],
                "task_id": p2["task_id"],
                "plan_revision": 2,
                "goal_digest": p2["goal_digest"],
                "config_digest": p2["config_digest"],
                "pinned_routes": pins,
                "fallback_routes": {s: [] for s in stages},
            }
            wrong_mode = {**confirm_args, "workflow_mode": "council"}
            self.assertEqual(srv._call_tool("hgrid_ui_execute_plan", wrong_mode)["error"], "workflow_mode_mismatch")
            incomplete = dict(confirm_args)
            incomplete.pop("plan_revision")
            self.assertEqual(srv._call_tool("hgrid_ui_execute_plan", incomplete)["error"], "incomplete_identity")
            for invalid in (pins[stages[0]], "route-not-in-preview"):
                backups = {**confirm_args["fallback_routes"], stages[0]: [invalid]}
                rejected = srv._call_tool("hgrid_ui_execute_plan", {**confirm_args, "fallback_routes": backups})
                self.assertEqual(rejected["error"], "invalid_model_selection")
            self.assertEqual(launches["count"], 0)
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(lambda _: srv._call_tool("hgrid_ui_execute_plan", confirm_args), range(8)))
            worker = srv._launches[p2["task_id"]]
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(actual, list(pins.items()))
            tids = {r.get("task_id") for r in results}
            self.assertEqual(tids, {p2["task_id"]})
            replayed_count = sum(1 for r in results if r.get("replayed"))
            self.assertEqual(replayed_count, 7)

            # 9. Conflicting re-confirm with different route -> rejected
            other_route = next(m["route_id"] for m in p2["available_models"] if m["route_id"] != pins[stages[0]])
            diff_args = {**confirm_args, "pinned_routes": {**pins, stages[0]: other_route}}
            conflict_res = srv._call_tool("hgrid_ui_execute_plan", diff_args)
            self.assertFalse(conflict_res["ok"])
            self.assertEqual(conflict_res["error"], "plan_already_confirmed")


    # ------------------------------------------------------------------
    # A13: Pre-Exec Revalidation, Auth Boundary Pause, Partial-Write Resume,
    #      Shared Pool Concurrency Leases, and Verifier Context Budget
    # ------------------------------------------------------------------
    def test_a13_runtime_boundary_partial_resume_pool_lease_and_verify_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = StateDB(root / "state")

            # 1. Atomic SQLite shared pool concurrency leases (P1-7)
            def try_lease(idx: int):
                return db.acquire_pool_lease(
                    quota_pool_id="antigravity:g:gemini",
                    task_id=f"tsk_{idx}",
                    stage_id="implement",
                    max_concurrency=2,
                    ttl_seconds=60,
                )

            with ThreadPoolExecutor(max_workers=12) as pool:
                leases = list(pool.map(try_lease, range(12)))
            acquired = [l for l in leases if l is not None]
            self.assertEqual(len(acquired), 2, "must admit strictly max_concurrency=2 concurrent leases")
            self.assertEqual(db.count_active_pool_leases("antigravity:g:gemini"), 2)

            # Idempotent release frees slot cleanly
            self.assertTrue(db.release_pool_lease(acquired[0].lease_id))
            self.assertTrue(db.release_pool_lease(acquired[0].lease_id))  # second release is idempotent!
            self.assertEqual(db.count_active_pool_leases("antigravity:g:gemini"), 1)

            # Expired lease auto-reclaimed
            past = datetime.now(timezone.utc) + timedelta(seconds=120)
            reclaimed = db.reclaim_expired_pool_leases(now_dt=past)
            self.assertEqual(reclaimed, 1)
            self.assertEqual(db.count_active_pool_leases("antigravity:g:gemini", now_dt=past), 0)

            # 2. Failover crossing from subscription into unconfirmed metered API -> PAUSES with 0 spend!
            sub_acc = AccountConfig("sub", "subscription_oauth", "gemini", "mock")
            paid_acc = AccountConfig("paid", "metered_api", "deepseek", "mock", daily_budget=5.0, attempt_reserve=1.0)
            cfg = GridConfig(
                accounts={"sub": sub_acc, "paid": paid_acc},
                routing=RoutingConfig(
                    auto_discover_harnesses=False,
                    verify_context_max_chars=1800,
                    verify_context_max_tokens=450,
                ),
            )
            r_sub = RouteSpec(
                "local", "mock", "sub", "gemini", "gemini-4-neon",
                cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                quota_pool_id="antigravity:sub:gemini",
                capabilities=("reasoning", "backend_code", "verification"),
            )
            r_paid = RouteSpec(
                "local", "mock", "paid", "deepseek", "profile-default",
                cost_mode=CostMode.METERED_API,
                quota_pool_id="dsh:paid:metered",
                capabilities=("reasoning", "backend_code", "verification"),
            )
            db.upsert_routes_batch([r_sub, r_paid])
            invoked: list[str] = []

            def fail_429_handler(req: HarnessRequest, _attempt: int) -> HarnessResponse:
                invoked.append(req.route.route_id)
                return HarnessResponse(exit_code=1, stdout="", stderr="HTTP 429 RESOURCE_EXHAUSTED", requested_model=req.route.model)

            eng = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(fail_429_handler)})
            ws = root / "ws_auth"
            ws.mkdir()
            (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
            res = eng.run_task(
                goal="Implement feature",
                workspace_path=ws,
                playbook_id="app_builder",
                design_context="spec",
            )
            self.assertEqual(res["status"], "failed")
            self.assertEqual(res["error_code"], "authorization_boundary_changed")
            self.assertNotIn(r_paid.route_id, invoked)
            self.assertEqual(db.get_daily_spend_summary("paid")["committed"], 0)
            # Pool cooldown was set for the 429 subscription pool!
            self.assertIsNotNone(db.get_active_cooldown("pool:antigravity:sub:gemini"))

            # 3. Partial-write checkpoint & safe resume + Verifier context budget truncation (P1-5)
            db2 = StateDB(root / "state_resume")
            r_impl = RouteSpec(
                "local", "mock", "sub_g", "gemini", "gemini-4-neon",
                capabilities=("reasoning", "backend_code", "frontend_ui", "verification"),
            )
            r_ver = RouteSpec(
                "local", "mock", "sub_o", "openai", "gpt-6.2-sol",
                capabilities=("reasoning", "backend_code", "frontend_ui", "verification"),
            )
            db2.upsert_routes_batch([r_impl, r_ver])
            ws2 = root / "ws_resume"
            ws2.mkdir()
            (ws2 / "module.py").write_text("VALUE = 1\n", encoding="utf-8")

            attempt_state = {"impl_runs": 0, "verify_prompt": ""}

            def partial_then_resume(req: HarnessRequest, _attempt: int) -> HarnessResponse:
                if req.stage_id == "implement":
                    attempt_state["impl_runs"] += 1
                    if attempt_state["impl_runs"] == 1:
                        # Write partial edit then hit 429 -> must save checkpoint & stop!
                        (req.cwd / "module.py").write_text("VALUE = 2  # partial\n" + ("# pad\n" * 600), encoding="utf-8")
                        return HarnessResponse(exit_code=1, stdout="", stderr="HTTP 429 rate limit", requested_model=req.route.model)
                    # Resumed run: verify partial edit is preserved and finish cleanly!
                    existing = (req.cwd / "module.py").read_text(encoding="utf-8")
                    self.assertIn("VALUE = 2  # partial", existing)
                    (req.cwd / "module.py").write_text(existing + "DONE = True\n", encoding="utf-8")
                    return HarnessResponse(exit_code=0, stdout="Completed safely from partial edit.\n" + ("log " * 800), stderr="", requested_model=req.route.model)
                attempt_state["verify_prompt"] = req.prompt
                return HarnessResponse(exit_code=0, stdout="VERDICT:PASS", stderr="", requested_model=req.route.model)

            eng2 = WorkflowEngine(cfg, db2, adapters={"mock": MockHarnessAdapter(partial_then_resume)})
            first_run = eng2.run_task(
                goal="Implement safe update",
                workspace_path=ws2,
                playbook_id="app_builder",
                workflow={"workflow_mode": "relay", "custom_stages": [
                    {"stage_id": "implement", "title": "研发实现", "role_type": "implementer"},
                    {"stage_id": "verify", "title": "测试", "role_type": "verifier"},
                ]},
            )
            self.assertEqual(first_run["status"], "failed")
            self.assertEqual(first_run["error_code"], "partial_write")
            self.assertEqual(attempt_state["impl_runs"], 1, "must NOT auto-restart from scratch on partial edit")
            cp = json.loads((eng2.runs_dir / first_run["task_id"] / "checkpoint.json").read_text(encoding="utf-8"))
            self.assertIn("partial_side_effect", cp)
            self.assertIn("module.py", cp["partial_side_effect"]["files_changed"])

            # Clear cooldown & resume safely from checkpoint
            db2.clear_cooldown(f"route:{r_impl.route_id}")
            resumed = eng2.resume_task(first_run["task_id"])
            self.assertEqual(resumed["status"], "ready_to_apply")
            self.assertEqual(attempt_state["impl_runs"], 2)
            # Verifier context budget enforced with explicit truncation marker
            self.assertIn("VERIFY_CONTEXT_BUDGET_TRUNCATED", attempt_state["verify_prompt"])
            self.assertLessEqual(len(attempt_state["verify_prompt"]), 1900)

    # ------------------------------------------------------------------
    # A14: Minimal Decision Record, Offline Replay, CLI / MCP / Server Parity
    # ------------------------------------------------------------------
    def test_a14_decision_record_offline_replay_and_cli_mcp_server_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "repo"
            work.mkdir()
            cfg_path = root / "config.toml"
            cfg_path.write_text(
                'version = 1\n[routing]\nmode = "auto"\nstrategy = "balanced"\nauto_discover_harnesses = false\n'
                '[accounts.agy]\nkind = "subscription_oauth"\nfamily = "gemini"\nharness = "antigravity"\n'
                'models = ["gemini-4-neon", "claude-sonnet-5-5"]\n'
                '[accounts.codex]\nkind = "subscription_oauth"\nfamily = "openai"\nharness = "codex"\n'
                'models = ["gpt-6.2-sol"]\n'
                '[accounts.paid]\nkind = "metered_api"\nfamily = "deepseek"\nharness = "dsh"\n'
                'secret_uri = "env://MY_SECRET_KEY"\ndaily_budget = 20.0\nattempt_reserve = 1.0\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            db = StateDB(root / "state")
            ctl = ControlService(cfg, db, config_path=cfg_path)

            # 1. MCP plan
            mcp = HarnessGridMCPServer(cfg, db, engine=ctl.engine, config_path=cfg_path, ui_enabled=True)
            mcp_plan = mcp._call_tool("hgrid_plan", {
                "goal": "重构后端路由器与配额账本协议",
                "workspace_path": str(work),
            })
            self.assertTrue(mcp_plan["ok"])
            self.assertEqual(mcp_plan["recommendation"]["profile"], "arch_impl")

            # Check minimal decision record contains NO secret_uri or credentials
            rec = db.get_decision_record(mcp_plan["decision_record_id"])
            self.assertIsNotNone(rec)
            rec_text = json.dumps(rec, ensure_ascii=False)
            self.assertNotIn("MY_SECRET_KEY", rec_text)
            self.assertNotIn("secret_uri", rec_text)
            self.assertEqual(rec["plan_id"], mcp_plan["plan_id"])
            self.assertEqual(rec["recommended_profile"], "arch_impl")
            # Implement stage decision explicitly recorded scarce exclusion reason
            impl_excluded = rec["stage_decisions"]["implement"]["excluded"]
            self.assertTrue(any(e["reason"] == "scarce_excluded_healthy_primary_available" for e in impl_excluded))

            # 2. Offline deterministic replay reproduces exact decision with zero diffs
            replay_res = replay_decision_snapshot(rec)
            self.assertTrue(replay_res["ok"])
            self.assertTrue(replay_res["reproducible"], replay_res)
            self.assertEqual(replay_res["diffs"], [])

            # 3. Daemon HTTP Server parity (/v1/plans, /v1/plans/{id}/recompute, /v1/decisions/replay)
            srv, token = create_daemon_server(cfg, db, engine=ctl.engine, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                def http_call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
                    data = json.dumps(body).encode("utf-8") if body is not None else None
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}{path}",
                        data=data,
                        method=method,
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Content-Type": "application/json",
                        },
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8"))
                    except urllib.error.HTTPError as err:
                        with err:
                            return err.code, json.loads(err.read().decode("utf-8"))

                code, srv_plan = http_call("POST", "/v1/plans", {
                    "goal": "重构后端路由器与配额账本协议",
                    "workspace_path": str(work),
                })
                self.assertEqual(code, 200)
                self.assertEqual(srv_plan["recommendation"]["profile"], mcp_plan["recommendation"]["profile"])
                self.assertEqual([r["stage_id"] for r in srv_plan["roster"]], [r["stage_id"] for r in mcp_plan["roster"]])

                code2, srv_recomp = http_call("POST", f"/v1/plans/{srv_plan['plan_id']}/recompute", {
                    "workflow_mode": "council",
                })
                self.assertEqual(code2, 200)
                self.assertEqual(srv_recomp["plan_revision"], 2)
                self.assertEqual(srv_recomp["workflow_mode"], "council")

                # Reject stale v1 via Daemon HTTP API too
                code3, stale_resp = http_call("POST", f"/v1/plans/{srv_plan['plan_id']}/execute", {
                    "task_id": srv_plan["task_id"],
                    "plan_revision": 1,
                    "goal_digest": srv_plan["goal_digest"],
                })
                self.assertEqual(code3, 409)
                self.assertEqual(stale_resp["error"], "stale_plan_revision")

                code4, srv_replay = http_call("POST", "/v1/decisions/replay", {
                    "record_id": mcp_plan["decision_record_id"],
                })
                self.assertEqual(code4, 200)
                self.assertTrue(srv_replay["reproducible"])
            finally:
                srv.shutdown()
                srv.server_close()

            # 4. CLI parity (`hgrid plan --json` & `hgrid replay --json`)
            repo_root = Path(__file__).resolve().parents[1]
            env = {**os.environ, "PYTHONPATH": str(repo_root / "src")}
            p_plan = subprocess.run(
                [sys.executable, "-m", "harnessgrid", "--config", str(cfg_path), "--state-dir", str(root / "state"),
                 "plan", "重构后端路由器与配额账本协议", "--workspace", str(work), "--json"],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_plan.returncode, 0, p_plan.stderr)
            cli_plan = json.loads(p_plan.stdout)
            self.assertEqual(cli_plan["recommendation"]["profile"], mcp_plan["recommendation"]["profile"])
            self.assertEqual([r["stage_id"] for r in cli_plan["roster"]], [r["stage_id"] for r in mcp_plan["roster"]])

            p_replay = subprocess.run(
                [sys.executable, "-m", "harnessgrid", "--config", str(cfg_path), "--state-dir", str(root / "state"),
                 "replay", cli_plan["decision_record_id"], "--json"],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_replay.returncode, 0, p_replay.stderr)
            cli_replay = json.loads(p_replay.stdout)
            self.assertTrue(cli_replay["reproducible"])


if __name__ == "__main__":
    unittest.main()
