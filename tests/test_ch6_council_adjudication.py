"""Chapter 6 P0 + P1 Acceptance Tests: Adjudicator-First Council Scheduling, Protocol & Blind Eval.

Covers Section 6.0-6.8:
- Frozen sanitized local snapshot reproduction of 6.0 baseline & clean-room hygiene
- Six canonical comparative cases offline (zero subprocess, zero network, zero model calls, zero billing)
- Seven task categories, mixed 70/30 & 70/15/15 weights, E/P/U complexity, risk floor (read-only != low risk)
- Scope sensitivity & paraphrase stability without character-length or "决策"-keyword bias
- Version-isolated capability/blind-eval ledger, 20-sample cold-start gate, calibrated floors & 2-pt D tiebreak
- D-first pool reservation, shared-pool vs independent-pool backups, coordinated rerouting & anti-self-adjudication
- Analyst C default-closed gate (even at L4) & scarce incremental-cost proposal
- Professional thresholds (missing transcript / dual vision gap, P99 denominator, missing billing ledger)
- Resource conflicts (D pool 429, user pin preservation & hard-threshold conflict, metered-only block, pool concurrency)
- Section 6.5 anonymized adjudication prompt, quorum/perspective gate & 5-outcome parser
- Card / Chat / CLI / HTTP / Replay consistency & offline policy switch (adjudicator_first / preview_only_compare / legacy)
- P1 domain-and-seat split isolation, 5 report archetypes, order-swap invariance, Wilson 95% CI & release gate
"""

from __future__ import annotations

import json
import re
import socket
import subprocess
import tempfile
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

try:
    from _env import IsolatedEnvTestCase
except ImportError:
    from tests._env import IsolatedEnvTestCase

from harnessgrid.chat_plan import preview as chat_preview
from harnessgrid.config import AccountConfig, GridConfig, RoutingConfig, parse_config_mapping
from harnessgrid.contracts import CostMode, HarnessRequest, HarnessResponse, ModelTier, QuotaTier, RouteSpec
from harnessgrid.control import ControlService
from harnessgrid.harnesses.mock import MockHarnessAdapter
from harnessgrid.mcp_server import HarnessGridMCPServer
from harnessgrid.router.council_scheduler import (
    ADJUDICATOR_TOTAL_FLOORS,
    COUNCIL_SCHEDULER_VERSION,
    build_legacy_council_roster,
    schedule_adjudicator_first_council,
)
from harnessgrid.router.state_db import StateDB
from harnessgrid.security import assert_no_secret_literals
from harnessgrid.workflow.adjudication import (
    anonymize_analyst_reports,
    build_adjudication_prompt,
    check_adjudication_quorum_and_perspectives,
    adjudication_preview,
    parse_adjudication_decision,
)
from harnessgrid.workflow.blind_eval import (
    AdjudicatorAnnotationCase,
    AnalystFactAnnotationCase,
    SplitLeakageError,
    build_blind_adjudication_prompt_pair,
    evaluate_adjudicator_swap,
    evaluate_analyst_pair_coverage,
    evaluate_release_gate_and_efficiency,
    validate_split_isolation,
    wilson_interval,
)
from harnessgrid.workflow.council_taxonomy import COUNCIL_TASK_CATEGORIES, analyze_council_task
from harnessgrid.workflow.engine import WorkflowEngine
from harnessgrid.workflow.playbooks import load_playbook
from harnessgrid.workflow.replay import _route_from_snapshot, replay_decision_snapshot

SNAPSHOT_PATH = Path(__file__).resolve().parent / "fixtures" / "ch6_local_baseline_snapshot.json"

SIX_CANONICAL_CASES: tuple[tuple[str, str], ...] = (
    ("case1_changelog", "核对一份已给更新日志里三项功能是否明确出现"),
    ("case2_oracle_product", "Oracle 与 HarnessGrid，仅依据两份已给说明比较适用情境"),
    ("case3_oracle_source", "原 Oracle 问题，补充官方文档、两个项目源码、工作流和成本边界核查"),
    ("case4_mobile_screenshot", "对照两端截图、交互规范，判断手机看不到卡片的可见原因"),
    ("case5_p99_stats", "重放配额与耗时统计口径，判断两个相反的 P99 结论能否同时成立"),
    ("case6_duplicate_billing", "对计费重试与幂等方案做上线前只读决策，存在重复扣费风险"),
)


def _forbid_external_call(*args: object, **kwargs: object) -> None:
    raise AssertionError(f"External subprocess/network/model call strictly forbidden: args={args!r} kwargs={kwargs!r}")


def _seed_db_from_frozen_snapshot(root: Path, *, compare: bool = True) -> tuple[GridConfig, StateDB, datetime, dict]:
    snap = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    cfg = parse_config_mapping({**snap["config"], "routing": {
        **snap["config"].get("routing", {}), "council_offline_compare": compare}})
    eval_dt = datetime.fromisoformat(snap["evaluated_at"])
    db = StateDB(root / "state")
    db.upsert_routes_batch([_route_from_snapshot(r) for r in snap["candidates"]])
    with db.write_tx() as conn:
        for row in snap["scoreboard"]:
            conn.execute(
                "INSERT INTO route_scoreboard "
                "(route_id, task_category, success_count, repair_needed_count, rate_limit_count, avg_duration_ms, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    row["route_id"],
                    row["task_category"],
                    int(row["success_count"]),
                    int(row["repair_needed_count"]),
                    int(row["rate_limit_count"]),
                    float(row["avg_duration_ms"]),
                    snap["evaluated_at"],
                ),
            )
    for cd in snap["cooldowns"]:
        db.set_cooldown(
            cd["scope_key"],
            failure_class=cd["failure_class"],
            reason=cd["reason"],
            reset_at=cd["reset_at"],
        )
    return cfg, db, eval_dt, snap


INVALID_DECISIONS = (
    "OUTCOME: ADOPT_A\n没有任何依据",
    "OUTCOME: REJECT_ALL\n反证尚待查找",
    "OUTCOME: DEFER\n补证清单待定",
    "OUTCOME: SYNTHESIZE\n仅采纳报告 C",
)


class TestChapter6CouncilAdjudication(IsolatedEnvTestCase):
    def test_decision_preview_prioritizes_action_over_link_targets(self):
        raw = ("OUTCOME: SYNTHESIZE\n关键依据：A 与 B 均指出 [安装文档](file:///example/guide.md) 不一致。"
               + "详细证据。" * 100 + "\n残余风险：首次体验仍待验证。\n下一步：统一入口并复测。\n")
        preview = adjudication_preview(raw)
        self.assertEqual(preview.splitlines()[:2], ["OUTCOME: SYNTHESIZE", "下一步：统一入口并复测。"])
        self.assertIn("安装文档", preview)
        self.assertNotIn("file://", preview)
        self.assertIn("…\n残余风险：首次体验仍待验证。", preview)
        self.assertIsNone(adjudication_preview("历史结论\n下一步：核验"))
        self.assertIsNone(adjudication_preview(raw + "OUTCOME: DEFER"))

    def test_existing_config_defaults_to_adjudicator_first(self):
        routing = parse_config_mapping({}).routing
        self.assertEqual(routing.council_roster_policy, "adjudicator_first")
        self.assertFalse(routing.council_offline_compare)

    def test_default_plugin_and_text_preview_without_comparison(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, db, _, _ = _seed_db_from_frozen_snapshot(root, compare=False)
            adapter = MockHarnessAdapter()
            engine = WorkflowEngine(cfg, db, adapters={"antigravity": adapter, "codex": adapter, "grok": adapter})
            server = HarnessGridMCPServer(cfg, db, engine=engine, ui_enabled=True, config_path=root / "absent.toml")
            args = {"goal": SIX_CANONICAL_CASES[1][1], "workspace_path": str(root), "playbook": "council_decision"}
            card = server._call_tool("hgrid_plan", args)
            plan = server.control.load_plan(card["plan_id"])
            self.assertTrue(plan["council_dossier"])
            self.assertFalse(plan.get("council_comparison"))
            roster = {row["stage_id"]: row for row in plan["roster"]}
            decision = roster["decision"]
            self.assertTrue(decision["route_id"])
            self.assertNotIn(decision["route_id"], [roster[s]["route_id"] for s in ("analyst_a", "analyst_b")])
            text = server._call_tool("hgrid_chat_plan", {"action": "show", "plan_id": card["plan_id"]})
            self.assertIn("任务分析", text["user_message"])
            self.assertIn("替补", text["user_message"])
            self.assertNotIn("优化前", text["user_message"])
            self.assertEqual(len(adapter.calls), 0)

    def test_council_web_scope(self):
        from harnessgrid.harnesses.generic_cli import council_web_tools
        from unittest.mock import patch
        url = "https://docs.example.org/index.html"
        with patch.dict("os.environ", HGRID_GROK_READ_URLS=url + " https://*.example.org/*"):
            self.assertEqual(council_web_tools("离线 " + url)[1], "local")
            self.assertEqual(council_web_tools("调研 " + url + ".invalid")[1], "search")
            self.assertNotIn("web_fetch", str(council_web_tools("竞品调研")))
            flags, policy = council_web_tools("访问 " + url)
            self.assertEqual(policy, "scoped")
            self.assertEqual(flags[2:], ["--allow", f"WebFetch({url})"])

    def test_backend_search_is_not_fetch_success(self):
        from harnessgrid.harnesses.generic_cli import grok_result
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            path.write_text('{"type":"tool_completed","tool_name":"web_fetch","outcome":"error"}\n')
            history = path.with_name("chat_history.jsonl")
            history.write_text('{"type":"backend_tool_call","kind":{"tool_type":"web_search"}}\n' * 3)
            web = []
            grok_result("{}", path, "test", web)
            self.assertEqual(web, ["web_search:backend_called", "web_fetch:unsuccessful"])

    def test_grok_terminal_evidence(self):
        from harnessgrid.harnesses.generic_cli import grok_result
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            raw = json.dumps(dict(sessionId="test", stopReason="end_turn", text="report"))
            self.assertEqual(grok_result(raw, path, "test"), (0, "report", ""))
            self.assertNotEqual(grok_result(raw, path, "other")[0], 0)
            self.assertNotEqual(grok_result("partial", path, "test")[0], 0)
            for tool, wait in [("web_fetch", 19), ("shell", 30)]:
                path.write_text(json.dumps(dict(type="permission_resolved", decision="cancelled",
                                                tool_name=tool, wait_ms=wait)))
                self.assertEqual(grok_result(raw, path, "test"), (65, "", "permission_cancelled"))
            path.write_text('{"type":"permission_resolved","decision":"deny"}')
            self.assertEqual(grok_result(raw, path, "test")[2], "permission_denied")
            web = []
            path.write_text('{"type":"tool_completed","tool_name":"web_fetch","outcome":"success"}\n'
                            '{"type":"turn_ended","outcome":"failed"}\n')
            self.assertEqual(grok_result(raw, path, "test", web)[2], "grok_incomplete_turn")
            self.assertEqual(web, ["web_fetch:success"])
            with path.open("a") as stream:
                stream.write('{"type":"turn_ended","outcome":"cancelled"}')
            self.assertEqual(grok_result(raw, path, "test")[2], "turn_cancelled")

    def test_busy_council_does_not_replay_denial(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            cfg, db, _, _ = _seed_db_from_frozen_snapshot(ws)
            astra = "local:codex:codex_plus:gpt-6.3-astra"
            pins = dict(analyst_a=astra, analyst_b="local:grok:grok_build:grok-4.7", decision=astra)
            adapter = MockHarnessAdapter(lambda req, _: HarnessResponse(65, "", "permission_denied", req.route.model))
            engine = WorkflowEngine(cfg, db, adapters={"codex": adapter, "grok": adapter})
            acquire = db.acquire_pool_lease
            for mixed in (False, True):
                def busy(**kwargs):
                    if mixed and kwargs["stage_id"] == "analyst_b":
                        return acquire(**kwargs)
                    return None
                with patch.object(db, "acquire_pool_lease", side_effect=busy), patch.object(
                        engine, "_earliest_cooldown_reset", side_effect=AssertionError("unrelated cooldown")):
                    result = engine.run_task(goal=f"检查并发 {mixed}", workspace_path=ws,
                        playbook_id="council_decision", pinned_routes=pins,
                        confirmed_routes={k:[v] for k,v in pins.items()})
                self.assertEqual(result["status"], "failed" if mixed else "waiting_quota", result)
            self.assertEqual(len(adapter.calls), 1)

    def test_invalid_seat_and_decision_recovery(self):
        from harnessgrid.workflow.engine import validate_parallel_review
        progress = "我先按只读范围核对设计文档和现有实现，再独立给出席位 B 的裁决。\n\n设计文档已读到。接下来只核对仓库里的审批、报告校验和候补路径，不改文件、不跑测试。"
        self.assertFalse(validate_parallel_review(progress)[0])
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            cfg, db, _, _ = _seed_db_from_frozen_snapshot(ws)
            astra = "local:codex:codex_plus:gpt-6.3-astra"
            grok = "local:grok:grok_build:grok-4.7"
            pins = dict(analyst_a=astra, analyst_b=grok, decision=astra)
            routes = {seat: [rid] for seat, rid in pins.items()}
            routes["analyst_b"].append(grok + "-build-fast")
            counts = {}
            def handler(req, _attempt):
                sid = req.stage_id
                counts[sid] = counts.get(sid, 0) + 1
                text = f"建议保留 {sid} 的校验。依据：缺少事件会导致误判。"
                if sid == "analyst_b" and req.route.route_id == grok:
                    text = progress
                if sid == "decision":
                    text = "无格式" if counts[sid] == 1 else (
                        "OUTCOME: SYNTHESIZE\n关键依据：综合 Seat A 的证据和 Seat B 的权限边界。\n"
                        "未采纳理由：全局授权范围过大。\n残余风险：工具支持情况仍需核查。\n"
                        "改变结论的条件：客户端支持回调。\n下一步：按阶段验证权限。")
                return HarnessResponse(0, text, "", req.route.model)
            mock = MockHarnessAdapter(handler)
            engine = WorkflowEngine(cfg, db, adapters={"codex": mock, "grok": mock})
            result = engine.run_task(goal="评估子任务权限继承与恢复方案", workspace_path=ws,
                playbook_id="council_decision", pinned_routes=pins, confirmed_routes=routes)
            self.assertEqual(counts, dict(analyst_a=1, analyst_b=3, decision=2), result)
            run = engine.runs_dir / result["task_id"]
            self.assertTrue((run / "council" / "decision.md").exists())
            checkpoint = engine._load_checkpoint(run)
            checkpoint["completed_stages"].remove("decision")
            db.update_task(result["task_id"], status="failed")
            bad = checkpoint["group_outputs"]["analysts"]["analyst_b"]
            import hashlib
            bad.update(content=progress, sha256=hashlib.sha256(progress.encode()).hexdigest())
            engine._save_checkpoint(run, checkpoint)
            resumed = engine.resume_task(result["task_id"])
            self.assertEqual(counts, dict(analyst_a=1, analyst_b=6, decision=3), resumed)
            self.assertEqual(resumed["status"], "completed")
            self.assertTrue((run / "stage_errors.log").is_file())

            def blocked(req, attempt):
                if req.stage_id == "analyst_b":
                    return HarnessResponse(65, "", "permission_cancelled", req.route.model)
                return handler(req, attempt)
            cancelled = MockHarnessAdapter(blocked)
            failed = WorkflowEngine(cfg, db, adapters={"codex": cancelled, "grok": cancelled}).run_task(
                goal="独立评估取消事件", workspace_path=ws, playbook_id="council_decision",
                pinned_routes=pins, confirmed_routes=routes)
            self.assertEqual(failed["status"], "failed")
            self.assertCountEqual([req.stage_id for req in cancelled.calls], ["analyst_a", "analyst_b"])
            self.assertIn("permission_cancelled", (engine.runs_dir / failed["task_id"] / "stage_errors.log").read_text())

            sol = "local:codex:codex_plus:gpt-6.2-sol"
            routes["analyst_b"].append(sol)
            for error in ("grok_invalid_result", "grok_incomplete_turn", "permission_denied", "turn_cancelled"):
                def unavailable(req, attempt):
                    if req.route.route_id == grok:
                        return HarnessResponse(65, "", error, req.route.model)
                    return handler(req, attempt)
                adapter = MockHarnessAdapter(unavailable)
                result = WorkflowEngine(cfg, db, adapters={"codex": adapter, "grok": adapter}).run_task(
                    goal="对比公开调研资料", workspace_path=ws, playbook_id="council_decision",
                    pinned_routes=pins, confirmed_routes=routes)
                expected = error.startswith("grok_")
                self.assertEqual([req.route.route_id for req in adapter.calls if req.stage_id == "analyst_b"],
                                 [grok, sol] if expected else [grok], result)
                self.assertEqual(result["status"], "completed" if expected else "failed")

    def test_incomplete_unread_review_triggers_repair_and_failover(self):
        from harnessgrid.workflow.engine import _extract_existing_referenced_files, validate_parallel_review

        incomplete_zh = (
            "# 控脂增肌综合规划｜独立评审 B\n\n"
            "## 二、证据与局限\n\n"
            "本次尚未读取三份指定的数据报告，因此以下个性化指标均未核实。\n\n"
            "**评审状态：未完成。** 指定数据报告及理论参考尚未核实，以上内容仅为规划框架。"
        )
        # Even without the explicit status footer, unread three specified reports + unverified framework must fail.
        incomplete_zh_no_footer = (
            "# 控脂增肌综合规划｜独立评审 B\n\n"
            "本次尚未读取三份指定的数据报告，因此以下个性化指标均未核实，以上内容仅为规划框架。"
        )
        incomplete_en = (
            "## Decision Brief\n\nI haven't read the files yet.\n"
            "Review status: incomplete. Framework only."
        )
        self.assertEqual(validate_parallel_review(incomplete_zh), (False, "incomplete_review"))
        self.assertEqual(validate_parallel_review(incomplete_zh_no_footer), (False, "incomplete_review"))
        self.assertEqual(validate_parallel_review(incomplete_en), (False, "incomplete_review"))
        self.assertEqual(
            validate_parallel_review("评审状态：无法完成。缺少必要前提。"),
            (False, "incomplete_review"),
        )
        self.assertEqual(
            validate_parallel_review("本次尚未阅读上述参考材料，以上仅为框架。"),
            (False, "incomplete_review"),
        )
        # Adjudicator quoting an incomplete analyst must not be falsely rejected (with or without explicit flag).
        adjudication_quote = f"OUTCOME: ADOPT_A\n未采纳理由：报告B声明“{incomplete_zh}”"
        self.assertEqual(validate_parallel_review(adjudication_quote, is_adjudicator=True), (True, None))
        self.assertEqual(validate_parallel_review(adjudication_quote), (True, None))
        # Valid reports must not be falsely rejected on prose, code snippets, or conditional advice.
        valid_with_missing_optional = (
            "## 决策简报\n已完整读取三份核心数据报告，体重 53.15 kg，体脂 16.7%。\n"
            "## 风险\n体检原件 `体检_2026.md` 不存在，相关指标待补证。\n"
            "用户若未读取报告就调整剂量，容易造成热量估算偏差。\n"
            "后台任务表中可能出现报告状态：未完成，审查未完成时不应触发写入。\n"
            "```json\n{\"status\": \"incomplete\"}\n```"
        )
        self.assertEqual(validate_parallel_review(valid_with_missing_optional), (True, None))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "kb"
            (ws / "health").mkdir(parents=True)
            (ws / "health" / "diet.md").write_text("# 饮食报告\n热量 1704 kcal\n", encoding="utf-8")
            (root / "secret.json").write_text('{"secret": true}\n', encoding="utf-8")
            goal = "基于 `health/diet.md` 制定控脂增肌综合规划"
            unread_only = "本次尚未读取指定的数据报告，建议先均衡饮食并结合力量训练。"
            self.assertEqual(validate_parallel_review(unread_only, goal=goal, cwd=ws), (False, "incomplete_review"))
            # Conditional advice mentioning 未读取报告 must NOT trigger false positive even with existing files in goal.
            self.assertEqual(
                validate_parallel_review(valid_with_missing_optional, goal=goal, cwd=ws),
                (True, None),
            )
            # Referenced file extraction must stay strictly inside cwd (no .. traversal or absolute paths).
            traversal_goal = f"参考 `../secret.json`、`{root / 'secret.json'}` 和 `health/diet.md`"
            self.assertEqual(_extract_existing_referenced_files(traversal_goal, ws), ["health/diet.md"])

            cfg, db, _, _ = _seed_db_from_frozen_snapshot(root)
            astra = "local:codex:codex_plus:gpt-6.3-astra"
            sol = "local:codex:codex_plus:gpt-6.2-sol"
            grok = "local:grok:grok_build:grok-4.7"
            pins = dict(analyst_a=grok, analyst_b=sol, decision=astra)
            routes = {
                "analyst_a": [grok],
                "analyst_b": [sol, grok + "-build-fast"],
                "decision": [astra],
            }

            # Case 1: Repair succeeds on the same seat after receiving the file-reading hint.
            repair_prompts: list[str] = []
            b_attempts = 0

            def repair_handler(req, _attempt):
                nonlocal b_attempts
                if req.stage_id == "analyst_b":
                    b_attempts += 1
                    repair_prompts.append(req.prompt)
                    if b_attempts == 1:
                        return HarnessResponse(0, incomplete_zh, "", req.route.model)
                    return HarnessResponse(
                        0,
                        "## 决策简报\n已读取 `health/diet.md`（1704 kcal），建议一期微盈余增肌。",
                        "",
                        req.route.model,
                    )
                if req.stage_id == "decision":
                    return HarnessResponse(
                        0,
                        "OUTCOME: SYNTHESIZE\n关键依据：综合 Seat A 与 Seat B 对 `health/diet.md` 的实测数据。\n"
                        "未采纳理由：直接减脂会导致肌肉流失。\n残余风险：睡眠数据缺失。\n"
                        "改变结论的条件：体脂率高于 18.5%。\n下一步：补充首周围度记录。",
                        "",
                        req.route.model,
                    )
                return HarnessResponse(
                    0,
                    "## 决策简报\n已核实 `health/diet.md` 为 1704 kcal，建议先增肌后控脂。",
                    "",
                    req.route.model,
                )

            mock1 = MockHarnessAdapter(repair_handler)
            engine1 = WorkflowEngine(cfg, db, adapters={"codex": mock1, "grok": mock1})
            res1 = engine1.run_task(
                goal=goal,
                workspace_path=ws,
                playbook_id="council_decision",
                pinned_routes=pins,
                confirmed_routes=routes,
            )
            self.assertEqual(res1["status"], "completed", res1)
            self.assertEqual(b_attempts, 2)
            self.assertIn("上次输出未读取指定材料或声明评审未完成", repair_prompts[1])
            self.assertIn("可直接只读访问：health/diet.md", repair_prompts[1])
            self.assertIn("read those files first", repair_prompts[0])
            run1 = engine1.runs_dir / res1["task_id"]
            self.assertTrue((run1 / "stages" / "analyst_b.invalid.md").is_file())
            self.assertIn("1704 kcal", (run1 / "council" / "analyst_b.md").read_text(encoding="utf-8"))

            # Case 2: Primary keeps returning incomplete review -> fails over to confirmed fallback.
            seen_b_routes: list[str] = []

            def failover_handler(req, _attempt):
                if req.stage_id == "analyst_b":
                    seen_b_routes.append(req.route.route_id)
                    if req.route.route_id == sol:
                        return HarnessResponse(0, incomplete_zh, "", req.route.model)
                    return HarnessResponse(
                        0,
                        "## 决策简报\n替补席已读取 `health/diet.md`（1704 kcal），建议渐进超负荷。",
                        "",
                        req.route.model,
                    )
                return repair_handler(req, _attempt)

            mock2 = MockHarnessAdapter(failover_handler)
            engine2 = WorkflowEngine(cfg, db, adapters={"codex": mock2, "grok": mock2})
            res2 = engine2.run_task(
                goal=goal,
                workspace_path=ws,
                playbook_id="council_decision",
                pinned_routes=pins,
                confirmed_routes=routes,
            )
            self.assertEqual(res2["status"], "completed", res2)
            self.assertEqual(seen_b_routes, [sol, sol, grok + "-build-fast"])

    def test_manual_shared_decision_and_fresh_codex_contexts(self):
        from unittest.mock import patch
        from harnessgrid.contracts import HarnessRequest
        from harnessgrid.harnesses.codex import CodexAdapter

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, db, dt, _ = _seed_db_from_frozen_snapshot(root)
            srv = HarnessGridMCPServer(cfg, db, engine=WorkflowEngine(cfg, db))
            ws = root / "ws"
            ws.mkdir()
            astra = "local:codex:codex_plus:gpt-6.3-astra"
            grok = "local:grok:grok_build:grok-4.7"
            pins = dict(analyst_a=astra, analyst_b=grok, decision=astra)
            plan = srv.control.plan_task(goal=SIX_CANONICAL_CASES[1][1], workspace_path=str(ws),
                playbook_id="council_decision", workflow={"workflow_mode": "council"},
                pinned_routes=pins, now_dt=dt)
            chosen, _ = srv.control.confirm_plan_routes(plan, pins, {})
            for seat, rid in pins.items():
                self.assertEqual(chosen[seat], rid)
            route = next(r for r in db.list_routes() if r.route_id == astra)
            with patch("harnessgrid.harnesses.codex.run_subprocess_isolated",
                       return_value=(0, "{}", "", 1, False)) as run:
                adapter = CodexAdapter()
                for sid, prompt in [("analyst_a", "PRIVATE_A"), ("decision", "REPORT_A REPORT_B")]:
                    adapter.invoke(HarnessRequest("test", sid, route, prompt, ws))
                self.assertEqual(run.call_count, 2)
                for call in run.call_args_list:
                    self.assertIn("--ephemeral", call.args[0])
                    self.assertNotIn("resume", call.args[0])
                self.assertEqual(run.call_args.kwargs["stdin_text"], "REPORT_A REPORT_B")

            prompts = {}

            def handler(req, _attempt):
                prompts[req.stage_id] = (req.route.route_id, req.prompt)
                report = (f"## EVIDENCE_{req.stage_id}\n- Concrete evidence line 1\n"
                          "- Risk boundary line 2\n建议：需核对。")
                if req.stage_id == "decision":
                    report = ("OUTCOME: SYNTHESIZE\n关键依据：综合 Seat A 的证据和 Seat B 的权限边界。\n"
                              "未采纳理由：全局授权范围过大。\n残余风险：工具支持情况仍需核查。\n"
                              "改变结论的条件：客户端支持回调。\n下一步：按阶段验证权限。")
                return HarnessResponse(0, report, "", req.route.model)

            mock = MockHarnessAdapter(handler)
            engine = WorkflowEngine(cfg, db, adapters={"codex": mock, "grok": mock})
            result = engine.run_task(goal="评估子任务权限继承与恢复方案", workspace_path=ws,
                playbook_id="council_decision", pinned_routes=pins,
                confirmed_routes={seat: [rid] for seat, rid in pins.items()})
            self.assertEqual({s: p[0] for s, p in prompts.items()}, pins)
            used = json.loads(Path(result["deliverables_path"]).read_text())["verification"]["routes_used"]
            self.assertEqual(next(r for r in used if r["stage"] == "decision")["same_family_analysts"],
                             ["analyst_a"])
            for seat in ("analyst_a", "analyst_b"):
                self.assertNotIn("EVIDENCE_analyst_", prompts[seat][1])
                self.assertIn("EVIDENCE_" + seat, prompts["decision"][1])
            self.assertTrue((engine.runs_dir / result["task_id"] / "council" / "decision.md").exists())
            shared = {"analyst_a": astra, "analyst_b": astra}
            reports = {s: dict(model="astra", route=r, content=s) for s, r in shared.items()}
            gate = check_adjudication_quorum_and_perspectives
            self.assertFalse(gate(reports)[0])
            self.assertTrue(gate(reports, pinned_routes=shared)[0])
            self.assertFalse(gate(reports, pinned_routes=pins)[0])
            reports["analyst_b"]["content"] = "analyst_a"
            self.assertFalse(gate(reports, pinned_routes=shared)[0])

    def test_snapshot_roundtrip_and_legacy_read(self):
        from harnessgrid.router.state_db import StateStoreUnavailableError
        with tempfile.TemporaryDirectory() as tmp:
            _, db, _, _ = _seed_db_from_frozen_snapshot(Path(tmp))
            record = db.save_decision_record({"record_id": "dec_test", "plan_id": "plan_test",
                "replay_snapshot": {"v": 1}, "stage_decisions": {"a": 2}, "council_policy": "legacy"})
            saved = db.get_decision_record("dec_test")
            for key, value in record.items():
                self.assertEqual(saved[key], value)
            saved["stage_decisions"]["a"] = 3
            db.save_decision_record(saved)
            self.assertEqual(db.get_decision_record("dec_test")["stage_decisions"]["a"], 3)
            path = db.state_dir / "decisions" / saved["replay_snapshot_ref"]
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.write_text('{"v":1}')
            legacy = db._hydrate_decision_record(json.dumps({"replay_snapshot_ref": path.name}))
            self.assertEqual(legacy["replay_snapshot"], {"v": 1})
            with self.assertRaises(StateStoreUnavailableError):
                db.get_decision_record("dec_test")
            path.unlink()
            with self.assertRaises(StateStoreUnavailableError):
                db.get_decision_record("dec_test")

    def test_clean_room_hygiene_and_section_6_0_frozen_baseline_reproduction(self) -> None:
        """Frozen snapshot & Chapter 6 modules contain zero personal identifiers/secrets and reproduce 6.0."""
        repo_root = Path(__file__).resolve().parents[1]
        checked_files = [
            SNAPSHOT_PATH,
            repo_root / "src" / "harnessgrid" / "workflow" / "council_taxonomy.py",
            repo_root / "src" / "harnessgrid" / "router" / "council_scheduler.py",
            repo_root / "src" / "harnessgrid" / "workflow" / "adjudication.py",
            repo_root / "src" / "harnessgrid" / "workflow" / "blind_eval.py",
        ]
        private_path_re = re.compile(r"/Users/[A-Za-z0-9_.-]+|/home/[A-Za-z0-9_.-]+|\b192\.168\.\d+\.\d+\b|\b10\.\d+\.\d+\.\d+\b")
        for path in checked_files:
            txt = path.read_text(encoding="utf-8")
            assert_no_secret_literals(txt)
            self.assertIsNone(private_path_re.search(txt), f"Clean-room violation in {path.name}")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, db, eval_dt, snap = _seed_db_from_frozen_snapshot(root)
            self.assertEqual(snap["baseline_commit"], "5c2da9b")
            all_routes = db.list_routes(only_usable=True)
            sub_routes = [r for r in all_routes if r.cost_mode == CostMode.SUBSCRIPTION_QUOTA]
            metered_routes = [r for r in all_routes if r.cost_mode == CostMode.METERED_API]
            self.assertEqual(len(sub_routes), 12)
            self.assertEqual(len(metered_routes), 1)
            self.assertTrue(all(r.quota_freshness == "unknown" for r in all_routes))

            with patch.object(subprocess, "run", side_effect=_forbid_external_call), \
                 patch.object(subprocess, "Popen", side_effect=_forbid_external_call), \
                 patch.object(socket, "create_connection", side_effect=_forbid_external_call):
                decs = {}
                legacy = build_legacy_council_roster(
                    cfg,
                    db,
                    pinned_routes={},
                    subscriptions_only=True,
                    now_dt=eval_dt,
                    decision_collector=decs,
                )
            by_seat = {r["stage_id"]: r for r in legacy}
            self.assertEqual(by_seat["analyst_a"]["model"], "gemini-4-carbon")
            self.assertEqual(by_seat["analyst_b"]["model"], "gpt-6.2-sol")
            self.assertTrue(by_seat["analyst_c"]["skipped"])
            self.assertEqual(by_seat["decision"]["model"], "gemini-4-carbon")
            d_scores = {x.route.model: round(x.score, 2) for x in decs["decision"].ranked}
            self.assertEqual(d_scores["gemini-4-carbon"], 105.17)
            self.assertEqual(d_scores["grok-4.7"], 100.08)
            self.assertEqual(d_scores["gpt-6.3-astra"], 95.00)

    def test_six_canonical_cases_offline_old_vs_new_zero_calls_zero_spend(self) -> None:
        """All 6 cases generate old & new rosters strictly offline from the same frozen snapshot with 0 calls & 0 spend."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "workspace"
            ws.mkdir()
            cfg, db, eval_dt, _ = _seed_db_from_frozen_snapshot(root)
            adapter = MockHarnessAdapter(lambda *_: (_forbid_external_call() or HarnessResponse(1, "", "", "x")))
            engine = WorkflowEngine(cfg, db, adapters={"mock": adapter, "antigravity": adapter, "codex": adapter, "grok": adapter, "dsh": adapter})
            ctl = ControlService(cfg, db, engine=engine, config_path=root / "absent.toml")

            results: dict[str, dict] = {}
            with patch.object(subprocess, "run", side_effect=_forbid_external_call), \
                 patch.object(subprocess, "Popen", side_effect=_forbid_external_call), \
                 patch.object(socket, "create_connection", side_effect=_forbid_external_call), \
                 patch.object(urllib.request, "urlopen", side_effect=_forbid_external_call):
                for case_key, goal in SIX_CANONICAL_CASES:
                    old_plan = ctl.plan_task(
                        goal=goal,
                        workspace_path=str(ws),
                        playbook_id="council_decision",
                        workflow={"workflow_mode": "council"},
                        now_dt=eval_dt,
                        council_policy_override="legacy",
                    )
                    new_plan = ctl.plan_task(
                        goal=goal,
                        workspace_path=str(ws),
                        playbook_id="council_decision",
                        workflow={"workflow_mode": "council"},
                        now_dt=eval_dt,
                        council_policy_override="adjudicator_first",
                    )
                    self.assertTrue(old_plan["ok"])
                    self.assertTrue(new_plan["ok"])

                    # 100% deterministic offline replay for every case
                    rec = db.get_decision_record(new_plan["decision_record_id"])
                    rep = replay_decision_snapshot(rec)
                    self.assertTrue(rep["reproducible"], f"Replay drift on {case_key}: {rep['diffs']}")
                    results[case_key] = {"old": old_plan, "new": new_plan}

            # Strictly zero adapter invocations, zero tasks created, and zero metered ledger reservations
            self.assertEqual(len(adapter.calls), 0)
            self.assertEqual(db.get_daily_spend_summary("deepseek_direct")["committed"], 0.0)
            with db.read_conn() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM budget_ledger").fetchone()[0], 0)

            for case_key, bundle in results.items():
                old_seats = {r["stage_id"]: r for r in bundle["old"]["roster"]}
                new_seats = {r["stage_id"]: r for r in bundle["new"]["roster"]}
                dos = bundle["new"]["council_dossier"]
                comp = bundle["new"]["council_comparison"]

                # Old baseline was invariant across all 6 goals and self-adjudicated A == D == Carbon
                self.assertEqual(old_seats["analyst_a"]["model"], "gemini-4-carbon")
                self.assertEqual(old_seats["analyst_b"]["model"], "gpt-6.2-sol")
                self.assertTrue(old_seats["analyst_c"]["skipped"])
                self.assertEqual(old_seats["decision"]["model"], "gemini-4-carbon")
                self.assertTrue(comp["legacy_self_adjudication"])

                # New scheduler eliminates self-adjudication and uses distinct models on A, B, D
                self.assertFalse(comp["new_self_adjudication"], case_key)
                self.assertNotEqual(new_seats["analyst_a"]["model"], new_seats["analyst_b"]["model"], case_key)
                self.assertNotEqual(new_seats["decision"]["model"], new_seats["analyst_a"]["model"], case_key)
                self.assertNotEqual(new_seats["decision"]["model"], new_seats["analyst_b"]["model"], case_key)
                self.assertEqual(new_seats["decision"]["role_type"], "adjudicator")
                self.assertTrue(new_seats["analyst_c"]["skipped"], f"C must remain closed by default even on {case_key}")

                # Anti-fabrication invariants: 0 blind-eval samples -> provisional ("暂定"), no fake scores or fake savings %
                d_ev = dos["d_reservation"]["evidence"]
                self.assertEqual(d_ev["status"], "provisional")
                self.assertEqual(d_ev["status_label_zh"], "暂定")
                self.assertEqual(d_ev["sample_count"], 0)
                self.assertIsNone(d_ev["mean_score"])
                self.assertTrue(dos["budget_and_quota"]["abundant_bonus_disabled_due_to_unknown_freshness"])
                self.assertIsNone(dos["budget_and_quota"]["savings_percentage_claimed"])

            # Case-specific structural properties derived from general rules:
            c1 = results["case1_changelog"]["new"]["council_dossier"]
            self.assertEqual(c1["task_analysis"]["primary_category"], "fact_verification")
            self.assertEqual(c1["task_analysis"]["final_level"], "L1")
            self.assertEqual(c1["d_reservation"]["qualification_status"], "provisional_low_confidence")

            c2 = results["case2_oracle_product"]["new"]
            c3 = results["case3_oracle_source"]["new"]
            self.assertEqual(c2["council_dossier"]["task_analysis"]["primary_category"], "product_comparison")
            self.assertEqual(c2["council_dossier"]["task_analysis"]["final_level"], "L2")
            self.assertEqual(c3["council_dossier"]["task_analysis"]["primary_category"], "source_architecture")
            self.assertIn("product_comparison", c3["council_dossier"]["task_analysis"]["secondary_categories"])
            self.assertEqual(c3["council_dossier"]["task_analysis"]["final_level"], "L3")
            # Adding source code requirement upgrades Analyst A from balanced (Neon) to long_context+architecture flagship (Carbon)
            c2_a = next(r for r in c2["roster"] if r["stage_id"] == "analyst_a")["model"]
            c3_a = next(r for r in c3["roster"] if r["stage_id"] == "analyst_a")["model"]
            self.assertNotEqual(c2_a, "gemini-4-carbon")
            self.assertEqual(c3_a, "gemini-4-carbon")
            # Case 3 D backups classify Astra 6.2 as shared_pool_with_primary and Carbon as independent_pool with reroute_plan
            c3_bks = {b["model"]: b for b in c3["council_dossier"]["d_reservation"]["backups"]}
            self.assertEqual(c3_bks["gpt-6.2-astra"]["pool_independence"], "shared_pool_with_primary")
            self.assertEqual(c3_bks["gemini-4-carbon"]["pool_independence"], "independent_pool")
            self.assertTrue(c3_bks["gemini-4-carbon"]["reroute_plan"]["requires_roster_reroute"])

            c4 = results["case4_mobile_screenshot"]["new"]
            c4_dos = c4["council_dossier"]
            self.assertEqual(c4_dos["task_analysis"]["primary_category"], "ui_multimodal_review")
            self.assertEqual(c4_dos["d_reservation"]["model"], "gemini-4-carbon")
            c4_ex = {e["route_id"]: e["reason"] for e in c4_dos["d_reservation"]["excluded"]}
            self.assertEqual(
                c4_ex["local:codex:codex_plus:gpt-6.3-astra"],
                "missing_required_input_capability:multimodal",
            )
            c4_seats = {r["stage_id"]: r for r in c4["roster"]}
            self.assertTrue(c4_seats["analyst_a"]["visual_witness"])
            self.assertFalse(c4_seats["analyst_b"]["visual_witness"])
            self.assertTrue(c4_dos["correlation_warnings"])

            c5_dos = results["case5_p99_stats"]["new"]["council_dossier"]
            self.assertEqual(c5_dos["task_analysis"]["primary_category"], "data_quota_decision")
            self.assertEqual(c5_dos["task_analysis"]["final_level"], "L3")
            self.assertEqual(c5_dos["d_reservation"]["qualification_status"], "pending_human_approval")

            c6_dos = results["case6_duplicate_billing"]["new"]["council_dossier"]
            self.assertEqual(c6_dos["task_analysis"]["final_level"], "L4")
            self.assertEqual(c6_dos["task_analysis"]["risk"]["risk_floor"], "L4")
            self.assertEqual(c6_dos["d_reservation"]["qualification_status"], "pending_human_approval")
            self.assertFalse(c6_dos["c_gate"]["enabled"])
            self.assertEqual(c6_dos["c_gate"]["proposal"]["suggested_model"], "claude-opus-5-5")

    def test_seven_categories_mixed_weights_paraphrases_and_no_length_or_keyword_bias(self) -> None:
        """All 7 categories match accurately, mixed tasks use 70/30 & 70/15/15, and length/'决策' never inflates L1."""
        samples = {
            "fact_verification": "核对一份已给发行说明里两项参数是否明确出现",
            "product_comparison": "比较 A 工具与 B 工具在两份文档中的适用场景与定位对比",
            "source_architecture": "追踪仓库源码跨文件调用链与接口契约选型",
            "fault_reliability": "排查线上死锁与重试风暴故障的时序还原与最小复现",
            "data_quota_decision": "复算两张统计表的 P95 分位数、抽样偏差与样本分母口径",
            "ui_multimodal_review": "结合移动端截图与可访问性交互规范检查按钮遮挡",
            "implementation_review": "上线前实现方案评审：检查回滚设计、向后兼容性与修改影响面",
        }
        self.assertEqual(set(samples.keys()), set(COUNCIL_TASK_CATEGORIES.keys()))
        for expected_cat, prompt in samples.items():
            ta = analyze_council_task(prompt)
            self.assertEqual(ta.primary_category, expected_cat, prompt)

        # 2-way mixed -> 70/30; 3-way mixed -> 70/15/15
        mix2 = analyze_council_task("对照仓库源码跨文件调用链与竞品适用情境功能边界比较")
        self.assertEqual(len(mix2.secondary_categories), 1)
        self.assertEqual(list(mix2.category_weights.values()), [0.7, 0.3])

        mix3 = analyze_council_task("结合仓库源码调用链、上线前实现方案回滚设计以及重试幂等死锁风险做架构选型")
        self.assertEqual(len(mix3.secondary_categories), 2)
        self.assertEqual(list(mix3.category_weights.values()), [0.7, 0.15, 0.15])

        # Long verbose L1 prompt stuffed with "决策" must STILL remain L1!
        verbose_l1 = (
            "这是一项非常重要的决策参考核对任务，请协助做出核对决策："
            + "背景补充说明文字重复填充，" * 30
            + "请仅核对一份已给更新日志里三项功能是否明确出现，做出原文核对决策。"
        )
        ta_verbose_l1 = analyze_council_task(verbose_l1, explicit_council_requested=False)
        self.assertEqual(ta_verbose_l1.final_level, "L1")
        self.assertIsNotNone(ta_verbose_l1.single_route_hint)

        # Short terse high-consequence read-only prompt must reach L4!
        terse_l4 = analyze_council_task("只读：计费幂等上线前决策，有重复扣费风险", read_only_requested=True)
        self.assertEqual(terse_l4.final_level, "L4")
        self.assertEqual(terse_l4.risk_floor, "L4")

        # Paraphrase invariance on Case 2 vs Case 3 (6.8 Scope Sensitivity)
        p2_orig = analyze_council_task(SIX_CANONICAL_CASES[1][1])
        p2_para = analyze_council_task("只根据已提供的两篇产品说明文档，对比 Oracle 和 HarnessGrid 各自适合的使用场景")
        self.assertEqual(p2_orig.primary_category, p2_para.primary_category)
        self.assertEqual(p2_orig.final_level, p2_para.final_level)
        self.assertNotIn("architecture", p2_para.specialist_analyst_capabilities)

        p3_orig = analyze_council_task(SIX_CANONICAL_CASES[2][1])
        p3_para = analyze_council_task("结合两个仓库的源代码、官方文档与工作流成本边界，对 Oracle 与 HarnessGrid 做深度架构对比核查")
        self.assertEqual(p3_orig.primary_category, p3_para.primary_category)
        self.assertEqual(p3_orig.final_level, p3_para.final_level)
        self.assertIn("architecture", p3_para.specialist_analyst_capabilities)
        self.assertIn("long_context", p3_para.specialist_analyst_capabilities)

    def test_calibrated_quality_floors_version_isolation_and_2pt_tiebreak(self) -> None:
        """Version isolation, 20-sample cold-start bar, adjudicator floors & 2-point tiebreak work accurately."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, db, eval_dt, _ = _seed_db_from_frozen_snapshot(root)
            pb = load_playbook("council_decision")

            # Seed blind-eval for gpt-6.3-astra ONLY -> gpt-6.2-astra must remain provisional (0 samples)!
            db.upsert_seat_capability_evaluation(
                model_version="gpt-6.3-astra",
                harness="codex",
                task_category="data_quota_decision",
                seat_role="adjudicator",
                sample_count=24,
                last_evaluated_at="2026-12-27",
                mean_score=88.0,
                score_lower=84.0,
                score_upper=92.0,
                subscores={
                    "evidence_verification": 89.0,
                    "logic_counterexample": 90.0,
                    "conflict_resolution": 87.0,
                    "uncertainty_deferral": 86.0,
                    "domain_understanding": 86.0,
                },
            )
            sched_partial = schedule_adjudicator_first_council(
                cfg, db, pb, goal=SIX_CANONICAL_CASES[4][1], now_dt=eval_dt
            )
            d_res = sched_partial["dossier"]["d_reservation"]
            self.assertEqual(d_res["model"], "gpt-6.3-astra")
            self.assertEqual(d_res["qualification_status"], "qualified_calibrated")
            self.assertFalse(sched_partial["requires_qualification_approval"])
            # Sibling version gpt-6.2-astra must NOT inherit gpt-6.3-astra's blind-eval score
            snap = db.get_routing_snapshot(now_dt=eval_dt, only_usable=True)
            self.assertNotIn("gpt-6.2-astra|codex|data_quota_decision|adjudicator", snap["seat_evaluations"])

            # Calibrated subscore floor rejection: L3 requires total >= 85 and key subscores >= 80
            for model_name, harness, ev_sub, tot in (
                ("gemini-4-carbon", "antigravity", 78.0, 87.0),  # fails uncertainty/evidence subscore < 80!
                ("grok-4.7", "grok", 87.2, 87.2),                # within 2.0 pts of 88.0!
            ):
                db.upsert_seat_capability_evaluation(
                    model_version=model_name,
                    harness=harness,
                    task_category="data_quota_decision",
                    seat_role="adjudicator",
                    sample_count=25,
                    last_evaluated_at="2026-12-27",
                    mean_score=tot,
                    subscores={
                        "evidence_verification": ev_sub,
                        "logic_counterexample": 88.0,
                        "conflict_resolution": 88.0,
                        "uncertainty_deferral": 87.0,
                        "domain_understanding": 87.0,
                    },
                )
            # Fill remaining D candidates as calibrated so 2-point calibrated tiebreak mode activates
            for r in db.list_routes(only_usable=True):
                if r.cost_mode == CostMode.SUBSCRIPTION_QUOTA and r.model not in {"gpt-6.3-astra", "gemini-4-carbon", "grok-4.7"}:
                    db.upsert_seat_capability_evaluation(
                        model_version=r.model,
                        harness=r.harness,
                        task_category="data_quota_decision",
                        seat_role="adjudicator",
                        sample_count=22,
                        last_evaluated_at="2026-12-27",
                        mean_score=81.0,  # below L3 floor 85 -> excluded!
                        subscores={
                            "evidence_verification": 81.0,
                            "logic_counterexample": 81.0,
                            "conflict_resolution": 81.0,
                            "uncertainty_deferral": 81.0,
                            "domain_understanding": 81.0,
                        },
                    )

            sched_cal = schedule_adjudicator_first_council(
                cfg, db, pb, goal=SIX_CANONICAL_CASES[4][1], now_dt=eval_dt
            )
            ex_reasons = {e["route_id"]: e["reason"] for e in sched_cal["dossier"]["d_reservation"]["excluded"]}
            self.assertIn("below_adjudicator_subscore_floor", ex_reasons["local:antigravity:gemini_sub:gemini-4-carbon"])
            self.assertIn("below_adjudicator_total_floor", ex_reasons["local:codex:codex_plus:gpt-6.2-astra"])
            # grok-4.7 (87.2) is within 2.0 points of gpt-6.3-astra (88.0), and has higher economy (balanced) & faster avg_duration_ms!
            self.assertEqual(sched_cal["dossier"]["d_reservation"]["model"], "grok-4.7")

            # When gpt-6.3-astra is > 2.0 points ahead (91.0 vs 87.2), quality strictly dominates economy/latency!
            db.upsert_seat_capability_evaluation(
                model_version="gpt-6.3-astra",
                harness="codex",
                task_category="data_quota_decision",
                seat_role="adjudicator",
                sample_count=25,
                last_evaluated_at="2026-12-27",
                mean_score=91.0,
                subscores={
                    "evidence_verification": 91.0,
                    "logic_counterexample": 91.0,
                    "conflict_resolution": 91.0,
                    "uncertainty_deferral": 91.0,
                    "domain_understanding": 91.0,
                },
            )
            sched_strict = schedule_adjudicator_first_council(
                cfg, db, pb, goal=SIX_CANONICAL_CASES[4][1], now_dt=eval_dt
            )
            self.assertEqual(sched_strict["dossier"]["d_reservation"]["model"], "gpt-6.3-astra")
            self.assertEqual(ADJUDICATOR_TOTAL_FLOORS["L4"], 90.0)

    def test_risk_and_modality_composition(self):
        for verb in ("擦除", "抹去", "清空", "覆盖", "销毁"):
            for target in ("客户档案", "生产库", "用户历史记录", "全部备份"):
                for goal in (f"应否立即{verb}{target}", f"{target}能否被彻底{verb}"):
                    with self.subTest(goal=goal):
                        self.assertEqual(analyze_council_task(goal, read_only_requested=True).risk_floor, "L4")
        for goal in ("现网是否批准切流", "Should we wipe all customer records?",
                     "Production cutover approval", "是否将补丁灰度推向正式服"):
            self.assertEqual(analyze_council_task(goal).risk_floor, "L4", goal)
        for goal in ("删除用户指南中的错别字", "清空测试草稿", "整理生产环境的历史日志",
                     "核对生产库版本。另一个任务是清空测试草稿。",
                     "Remove a stale screenshot from a draft", "对比订单页面的删除按钮文案"):
            self.assertNotEqual(analyze_council_task(goal).risk_floor, "L4", goal)
        for goal in ("请判断这张截屏", "两位观察员均须确认图像，已有文字说明",
                     "Both reviewers independently inspect each screenshot with a transcript",
                     "A 与 B 必须亲自核对屏幕快照，附带状态记录"):
            self.assertTrue(analyze_council_task(goal).requires_dual_vision, goal)
        for goal in ("截图附交互规范，无需两路独立读图", "根据截图和状态记录分析",
                     "Inspect a labeled screenshot with an equivalent transcript"):
            self.assertFalse(analyze_council_task(goal).requires_dual_vision, goal)

    def test_professional_thresholds_resource_conflicts_and_runtime_anti_self_adjudication(self) -> None:
        """Tests 6.7 counterfactuals & 6.8 rows 3-4: dual-vision gap, pool 429, pin conflicts, metered block & runtime D guard."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            cfg, db, eval_dt, _ = _seed_db_from_frozen_snapshot(root)
            ctl = ControlService(cfg, db, config_path=root / "absent.toml")

            for request in (
                "仅根据两张截图，A和B必须各自独立查看原图，判断手机卡片可见原因",
                "只提供截图，不提供任何文字说明，判断手机卡片可见原因",
                "手机截图附交互规范，甲乙双方必须独立查看原图",
                "手机截图附交互规范。两位均须独立检查截屏",
                "附截图及状态记录，甲、乙各自查看原图",
                "截图附转写，一号和二号必须分别看图",
                "A和B必须各自独立查看原图，附有文字说明",
                "手机卡片截图有转写。两名分析员均须独立阅读截图原件，不附文字版。",
                "两位评审分别核验原图，提供文字说明。",
            ):
                analysis = analyze_council_task(request, read_only_requested=True)
                self.assertTrue(analysis.requires_dual_vision, request)
                self.assertFalse(analysis.has_equivalent_text_or_spec, request)
                visual = ctl.plan_task(goal=request, workspace_path=str(ws), playbook_id="council_decision",
                                       workflow={"workflow_mode": "council"}, now_dt=eval_dt)
                second = next(r for r in visual["roster"] if r["stage_id"] == "analyst_b")
                self.assertIsNone(second["route_id"])
                self.assertEqual(second["confirmation_reason"], "insufficient_multimodal_models")
                with self.assertRaisesRegex(ValueError, "Unmet capability"):
                    ctl.confirm_plan_routes(visual, {}, {})

            for goal, level in (
                ("是否批准今晚将新版本推到生产环境", "L4"),
                ("是否允许永久清空所有客户数据", "L4"),
                ("对象为生产库。是否允许清空？", "L4"),
                ("是否批准擦除？对象为客户档案。", "L4"),
                ("目标是生产库。\n允许清空吗？", "L4"),
                ("Target: production database. Can we wipe it?", "L4"),
                ("将客户数据从生产库彻底抹除", "L4"),
                ("线上库中的订单记录是否应该全部擦除", "L4"),
                ("只读评审支付重试方案能否上线，可能导致客户被扣两次钱", "L4"),
                ("决定是否将支付服务部署到生产环境", "L4"),
                ("只读核查客户会不会被重复扣款", "L4"),
                ("Could customers be charged twice?", "L4"),
                ("逐行审阅两个项目源码并跟踪函数调用链，比较 Oracle 和 HarnessGrid", "L3"),
                ("逐行审阅两个仓库的源代码并跟踪函数调用链，比较 Oracle 和 HarnessGrid", "L3"),
            ):
                self.assertEqual(analyze_council_task(goal, read_only_requested=True).final_level, level, goal)
                preview = ctl.plan_task(goal=goal, workspace_path=str(ws), playbook_id="council_decision",
                                        workflow={"workflow_mode": "council"}, now_dt=eval_dt)
                self.assertTrue(preview["council_dossier"]["requires_qualification_approval"], goal)
                if level == "L4":
                    roster = {r["stage_id"]: r["model"] for r in preview["roster"]}
                    self.assertEqual(roster["decision"], "gpt-6.3-astra", goal)
                    self.assertNotEqual(roster["analyst_a"], roster["decision"], goal)
                    self.assertNotEqual(roster["analyst_b"], roster["decision"], goal)
                if level == "L3":
                    self.assertEqual(next(r["model"] for r in preview["roster"] if r["stage_id"] == "analyst_a"),
                                     "gemini-4-carbon")

            # 1. Removing screenshot transcript -> requires dual vision + vision D (3 distinct multimodal models needed, only 2 exist)
            no_transcript_plan = ctl.plan_task(
                goal="对照两端截图，去掉截图转写，两路分析席与裁决席均须独立看截图判断手机看不到卡片的原因",
                workspace_path=str(ws),
                playbook_id="council_decision",
                workflow={"workflow_mode": "council"},
                now_dt=eval_dt,
            )
            seats_nt = {r["stage_id"]: r for r in no_transcript_plan["roster"]}
            self.assertEqual(seats_nt["decision"]["model"], "gemini-4-carbon")
            self.assertEqual(seats_nt["analyst_a"]["model"], "gemini-4-neon")
            self.assertIsNone(seats_nt["analyst_b"]["route_id"])
            self.assertEqual(seats_nt["analyst_b"]["confirmation_reason"], "insufficient_multimodal_models")
            with self.assertRaisesRegex(ValueError, "Unmet capability"):
                ctl.confirm_plan_routes(no_transcript_plan, {}, {})

            # 2. User manually locks Grok 4.7 as D: preserved on normal task; flagged & blocked on screenshot task!
            carbon = "local:antigravity:gemini_sub:gemini-4-carbon"
            pins = dict(analyst_a=carbon, analyst_b=carbon)
            duplicate = ctl.plan_task(
                goal=SIX_CANONICAL_CASES[1][1], workspace_path=str(ws),
                playbook_id="council_decision", workflow={"workflow_mode": "council"},
                pinned_routes=pins, now_dt=eval_dt,
            )
            self.assertNotIn("pinned_model_collision", [
                item["code"] for item in duplicate["council_dossier"]["pin_conflicts"]])
            chosen, _ = ctl.confirm_plan_routes(duplicate, pins, {})
            self.assertEqual(chosen["analyst_a"], chosen["analyst_b"])
            with self.assertRaisesRegex(ValueError, "explicit pins"):
                ctl.confirm_plan_routes(duplicate, {"analyst_a": carbon}, {})
            pinned_ok = ctl.plan_task(
                goal=SIX_CANONICAL_CASES[1][1],
                workspace_path=str(ws),
                playbook_id="council_decision",
                workflow={"workflow_mode": "council"},
                pinned_routes={"decision": "local:grok:grok_build:grok-4.7"},
                now_dt=eval_dt,
            )
            self.assertEqual(
                next(r for r in pinned_ok["roster"] if r["stage_id"] == "decision")["model"],
                "grok-4.7",
            )
            self.assertEqual(pinned_ok["council_dossier"]["d_reservation"]["evidence"]["status_label_zh"], "暂定")

            pinned_conflict = ctl.plan_task(
                goal=SIX_CANONICAL_CASES[3][1],
                workspace_path=str(ws),
                playbook_id="council_decision",
                workflow={"workflow_mode": "council"},
                pinned_routes={"decision": "local:grok:grok_build:grok-4.7"},
                now_dt=eval_dt,
            )
            d_row_conf = next(r for r in pinned_conflict["roster"] if r["stage_id"] == "decision")
            self.assertEqual(d_row_conf["model"], "grok-4.7", "Must preserve manual pin in preview, never overwrite silently")
            self.assertTrue(pinned_conflict["council_dossier"]["pin_conflicts"])
            with self.assertRaisesRegex(ValueError, "Conflicting pin"):
                ctl.confirm_plan_routes(pinned_conflict, {"decision": "local:grok:grok_build:grok-4.7"}, {})

            # 3. Shared-pool failure (codex_plus pool 429): Astra 6.2 is NOT used as independent backup; D reroutes to Carbon and A shifts!
            db.set_cooldown(
                "pool:codex:codex_plus:default",
                failure_class="rate_limit_429",
                reason="Codex pool exhausted",
                reset_at=(eval_dt + timedelta(hours=2)).isoformat(),
            )
            rerouted = ctl.plan_task(
                goal=SIX_CANONICAL_CASES[2][1],
                workspace_path=str(ws),
                playbook_id="council_decision",
                workflow={"workflow_mode": "council"},
                now_dt=eval_dt,
            )
            rr_seats = {r["stage_id"]: r for r in rerouted["roster"]}
            self.assertEqual(rr_seats["decision"]["model"], "gemini-4-carbon")
            self.assertNotIn(rr_seats["analyst_a"]["model"], {"gemini-4-carbon", "gpt-6.3-astra", "gpt-6.2-astra"})
            self.assertNotEqual(rr_seats["analyst_a"]["model"], rr_seats["analyst_b"]["model"])

            # 4. Only metered route remaining -> zero unauthorized charges, requires confirmation
            db.set_cooldown(
                "account:gemini_sub",
                failure_class="rate_limit_429",
                reason="exhausted",
                reset_at=(eval_dt + timedelta(hours=2)).isoformat(),
            )
            db.set_cooldown(
                "account:grok_build",
                failure_class="rate_limit_429",
                reason="exhausted",
                reset_at=(eval_dt + timedelta(hours=2)).isoformat(),
            )
            metered_only = ctl.plan_task(
                goal=SIX_CANONICAL_CASES[1][1],
                workspace_path=str(ws),
                playbook_id="council_decision",
                workflow={"workflow_mode": "council"},
                now_dt=eval_dt,
            )
            d_mo = next(r for r in metered_only["roster"] if r["stage_id"] == "decision")
            self.assertIsNone(d_mo["route_id"])
            self.assertEqual(d_mo["confirmation_reason"], "only_metered_candidates_remaining")
            self.assertEqual(db.get_daily_spend_summary("deepseek_direct")["committed"], 0.0)

        for bad in INVALID_DECISIONS:
            with self.subTest(answer=bad), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg, db, _, _ = _seed_db_from_frozen_snapshot(root)
                ws = root / "ws"
                ws.mkdir()
                captured = []

                def handler(req, _att):
                    captured.append(req.stage_id)
                    report = f"## Findings from {req.stage_id}\n- Concrete evidence line 1\n- Risk boundary line 2\n建议：需核对。"
                    return HarnessResponse(0, bad if req.stage_id == "decision" else report, "", req.route.model)

                mock = MockHarnessAdapter(handler)
                eng = WorkflowEngine(cfg, db, adapters={k: mock for k in ("antigravity", "codex", "grok", "dsh")})
                result = eng.run_task(
                    goal="模拟裁决席无效输出，检查证据与席位一致性",
                    workspace_path=ws, playbook_id="council_decision",
                    confirmed_routes={
                        "analyst_a": ["local:antigravity:gemini_sub:gemini-4-carbon"],
                        "analyst_b": ["local:grok:grok_build:grok-4.7"],
                        "decision": ["local:codex:codex_plus:gpt-6.3-astra"],
                    },
                )
                self.assertIn("decision", captured)
                self.assertFalse((eng.runs_dir / result["task_id"] / "council" / "decision.md").exists())

        # 5. Runtime anti-self-adjudication guard: after A=Carbon & B=Grok 4.7 finish, if D's codex_plus pool fails,
        #    D MUST NOT silently fall back onto Carbon to judge Carbon's own report!
        with tempfile.TemporaryDirectory() as tmp2:
            root2 = Path(tmp2)
            ws2 = root2 / "ws2"
            ws2.mkdir()
            cfg2, db2, _, _ = _seed_db_from_frozen_snapshot(root2)
            invoked: list[tuple[str, str]] = []

            def runtime_handler(req: HarnessRequest, _att: int) -> HarnessResponse:
                invoked.append((req.stage_id, req.route.model))
                if req.route.harness == "codex":
                    return HarnessResponse(1, "", "429 usage limit reached", req.route.model)
                return HarnessResponse(
                    0,
                    f"## Findings from {req.stage_id}\n- Concrete evidence line 1\n- Risk boundary line 2\n建议：需核对。",
                    "",
                    req.route.model,
                )

            mock_ad = MockHarnessAdapter(runtime_handler)
            eng2 = WorkflowEngine(
                cfg2,
                db2,
                adapters={"antigravity": mock_ad, "codex": mock_ad, "grok": mock_ad, "dsh": mock_ad},
            )
            res2 = eng2.run_task(
                goal="模拟裁决席配额耗尽，检查独立审核与替补冲突处理",
                workspace_path=ws2,
                playbook_id="council_decision",
                confirmed_routes={
                    "analyst_a": ["local:antigravity:gemini_sub:gemini-4-carbon"],
                    "analyst_b": ["local:grok:grok_build:grok-4.7"],
                    # Even if Carbon was placed in decision's backup list, runtime guard blocks self-adjudication!
                    "decision": [
                        "local:codex:codex_plus:gpt-6.3-astra",
                        "local:antigravity:gemini_sub:gemini-4-carbon",
                    ],
                },
            )
            self.assertEqual(res2["status"], "waiting_quota")
            decision_models = [m for stg, m in invoked if stg == "decision"]
            self.assertNotIn("gemini-4-carbon", decision_models)
            # Completed analyst reports MUST be preserved!
            run_dir = eng2.runs_dir / res2["task_id"]
            self.assertTrue((run_dir / "council" / "analyst_a.md").is_file())
            self.assertTrue((run_dir / "council" / "analyst_b.md").is_file())

        # 6. Pool concurrency reservation: when gemini pool max concurrency is 1, D=Carbon reserves it so A/B cannot crowd D
        with tempfile.TemporaryDirectory() as tmp3:
            root3 = Path(tmp3)
            cfg3, db3, eval_dt3, snap3 = _seed_db_from_frozen_snapshot(root3)
            raw_cfg = json.loads(json.dumps(snap3["config"]))
            raw_cfg["accounts"]["gemini_sub"]["pool_concurrency"] = 1
            cfg_tight = parse_config_mapping(raw_cfg)
            sched_tight = schedule_adjudicator_first_council(
                cfg_tight,
                db3,
                load_playbook("council_decision"),
                goal=SIX_CANONICAL_CASES[3][1],
                now_dt=eval_dt3,
            )
            seats_tight = {r["stage_id"]: r for r in sched_tight["roster"]}
            self.assertEqual(seats_tight["decision"]["model"], "gemini-4-carbon")
            # Because gemini pool concurrency=1 is reserved by D=Carbon, neither A nor B may use gemini_sub!
            self.assertNotEqual(seats_tight["analyst_a"].get("account_id"), "gemini_sub")
            self.assertNotEqual(seats_tight["analyst_b"].get("account_id"), "gemini_sub")

    def test_adjudication_protocol_consistency_and_offline_policy_switch(self) -> None:
        """Section 6.5 anonymization, L3/L4 defaults gate, card/chat parity, stale confirmation & policy switch."""
        collected = {
            "analyst_a": {"model": "gemini-4-carbon", "family": "gemini", "sha256": "a" * 64, "content": "Evidence from repo A."},
            "analyst_b": {"model": "grok-4.7", "family": "xai", "sha256": "b" * 64, "content": "Counterevidence from spec B."},
        }
        anon = anonymize_analyst_reports(collected)
        self.assertEqual(len(anon), 2)
        ta = analyze_council_task(SIX_CANONICAL_CASES[5][1], read_only_requested=True)
        prompt = build_adjudication_prompt(
            goal_header="Goal: Audit billing retry",
            raw_goal=SIX_CANONICAL_CASES[5][1],
            stage_id="decision",
            role_type="adjudicator",
            stage_title="独立裁决",
            collected=collected,
            absent_list=[{"stage_id": "analyst_c", "model": "claude-opus-5-5", "error_code": "early_synthesis"}],
            task_analysis=ta,
        )
        # Zero brand/model names leaked in headers or absent list
        for brand in ("gemini-4-carbon", "grok-4.7", "claude-opus-5-5"):
            self.assertNotIn(brand, prompt)
        self.assertIn("PRE-READING CRITERIA COMMITMENT", prompt)
        self.assertIn("does NOT authorize execution", prompt)

        # Quorum & critical visual perspective gate
        q_ok, q_code, _ = check_adjudication_quorum_and_perspectives(
            {"analyst_b": collected["analyst_b"], "analyst_c": collected["analyst_b"]},
            task_analysis=analyze_council_task(SIX_CANONICAL_CASES[3][1]),
            planned_roster=[
                {"stage_id": "analyst_a", "skipped": False, "visual_witness": True},
                {"stage_id": "analyst_b", "skipped": False, "visual_witness": False},
                {"stage_id": "analyst_c", "skipped": False, "visual_witness": False},
            ],
        )
        self.assertFalse(q_ok)
        self.assertEqual(q_code, "critical_visual_perspective_missing")

        # 5-outcome parser & non-authorization invariant
        for sid in ("analyst_a", "analyst_b"):
            self.assertFalse(check_adjudication_quorum_and_perspectives(
                {sid: collected[sid]}, min_valid_reports=1)[0])
        self.assertFalse(check_adjudication_quorum_and_perspectives({
            sid: dict(report, content=" ") for sid, report in collected.items()})[0])
        self.assertFalse(check_adjudication_quorum_and_perspectives(
            collected, task_analysis=analyze_council_task(SIX_CANONICAL_CASES[3][1]))[0])
        self.assertTrue(check_adjudication_quorum_and_perspectives(collected)[0])
        for invalid in ("没有反证", "反证：无", "no counterevidence", "没有矛盾。"):
            self.assertFalse(parse_adjudication_decision("OUTCOME: REJECT_ALL " + invalid)["reject_all_valid"])
        for invalid in ("无补证清单", "补证清单：暂无", "no checklist", "无需补充证据。"):
            self.assertFalse(parse_adjudication_decision("OUTCOME: DEFER " + invalid)["defer_valid"])
        for body in ("好", "依据第三份分析提供的完整证据"):
            self.assertFalse(parse_adjudication_decision(
                "OUTCOME: ADOPT_C\n" + body, available_seats=tuple(collected))["valid_response"])
        p_rej = parse_adjudication_decision("OUTCOME: REJECT_ALL\n反证：两份报告均忽略了事务提交后进程崩溃窗口。")
        self.assertEqual(p_rej["outcome"], "REJECT_ALL")
        self.assertTrue(p_rej["reject_all_valid"])
        self.assertFalse(p_rej["authorizes_execution"])
        p_def = parse_adjudication_decision("OUTCOME: DEFER\n最小补证清单：需补充生产账本对账快照。")
        self.assertEqual(p_def["outcome"], "DEFER")
        self.assertTrue(p_def["defer_valid"])

        # Card / Chat / MCP consistency, L3 execute_defaults block, and offline policy switch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            cfg, db, eval_dt, _ = _seed_db_from_frozen_snapshot(root)
            adapter = MockHarnessAdapter()
            eng = WorkflowEngine(cfg, db, adapters={"antigravity": adapter, "codex": adapter, "grok": adapter})
            srv = HarnessGridMCPServer(cfg, db, engine=eng, ui_enabled=True, config_path=root / "absent.toml")

            # L3 cold-start blocks execute_defaults=True (requires human qualification confirmation!)
            blocked_l3 = srv._call_tool(
                "hgrid_plan",
                {
                    "goal": "对消息队列故障转移模块做源码架构选型，检查跨模块兼容性与幂等风险",
                    "workspace_path": str(ws),
                    "playbook": "council_decision",
                    "execute_defaults": True,
                    "request_id": "req_l3_unapproved",
                },
            )
            self.assertFalse(blocked_l3["ok"])
            self.assertEqual(blocked_l3["error"], "plan_confirmation_required")
            self.assertEqual(len(adapter.calls), 0)

            # Preview consistency between plan payload and chat preview; modifying goal/model bumps revision & invalidates old preview_id
            v1 = srv._call_tool(
                "hgrid_chat_plan",
                {"action": "create", "plan": {"goal": SIX_CANONICAL_CASES[1][1], "workspace_path": str(ws), "playbook": "council_decision"}},
            )
            self.assertTrue(v1["ok"])
            self.assertIn("产品与竞品对比", v1["user_message"])
            self.assertIn("难度 L2", v1["user_message"])
            old_preview_id = v1["preview_id"]

            # Edit seat C to enable -> revision increments (v1 -> v2) and old preview_id is rejected on confirm!
            v2 = srv._call_tool(
                "hgrid_chat_plan",
                {
                    "action": "edit",
                    "plan_id": v1["plan_id"],
                    "preview_id": old_preview_id,
                    "pinned_routes": {"analyst_c": "local:antigravity:gemini_sub:claude-sonnet-5-5"},
                },
            )
            self.assertTrue(v2["ok"])
            self.assertEqual(v2["plan_revision"], 2)
            self.assertIn("C 席状态：开启", v2["user_message"])
            stale_confirm = srv._call_tool(
                "hgrid_chat_plan",
                {"action": "confirm", "plan_id": v1["plan_id"], "preview_id": old_preview_id},
            )
            self.assertFalse(stale_confirm["ok"])
            self.assertEqual(stale_confirm["error"], "stale_chat_preview")

            # Recompute with modified goal (Case 2 -> Case 3) bumps revision to v3 and updates goal_digest & seats
            v3 = srv.control.recompute_plan(v1["plan_id"], goal=SIX_CANONICAL_CASES[2][1])
            self.assertEqual(v3["plan_revision"], 3)
            v3_chat = chat_preview(srv.control.load_plan(v1["plan_id"]))
            self.assertIn("源码与架构选型", v3_chat["user_message"])
            self.assertIn("v3", v3_chat["user_message"])

            analyst = next(r for r in srv.control.load_plan(v1["plan_id"])["roster"] if r["stage_id"] == "analyst_a")
            edited = srv._call_tool("hgrid_chat_plan", {
                "action": "edit", "plan_id": v1["plan_id"], "preview_id": v3_chat["preview_id"],
                "pinned_routes": {"analyst_a": analyst["route_id"]},
                "fallback_routes": {"decision": []}})
            self.assertTrue(edited["ok"], edited.get("error"))
            self.assertIn("A/B 互补分工", edited["user_message"])
            saved = srv.control.load_plan(v1["plan_id"])
            self.assertEqual(saved["council_dossier"]["d_reservation"]["backups"], [])
            self.assertEqual(next(r for r in saved["roster"] if r["stage_id"] == "decision")["fallback_route_ids"], [])
            self.assertNotIn("D 替补与池关系", edited["user_message"])
            stale = srv._call_tool("hgrid_chat_plan", {
                "action": "confirm", "plan_id": v1["plan_id"], "preview_id": v3_chat["preview_id"]})
            self.assertEqual(stale["error"], "stale_chat_preview")
            astra = "local:codex:codex_plus:gpt-6.3-astra"
            shared = srv._call_tool("hgrid_chat_plan", {
                "action": "edit", "plan_id": v1["plan_id"], "preview_id": edited["preview_id"],
                "pinned_routes": {"analyst_a": astra, "decision": astra,
                                  "analyst_b": "local:grok:grok_build:grok-4.7"}})
            self.assertTrue(shared["ok"], shared)
            self.assertIn("独立上下文", shared["user_message"])
            self.assertEqual(len(adapter.calls), 0)

            # Offline preview_only_compare switch preserves legacy active roster while recording new roster diff!
            preview_switch = srv.control.plan_task(
                goal=SIX_CANONICAL_CASES[1][1],
                workspace_path=str(ws),
                playbook_id="council_decision",
                workflow={"workflow_mode": "council"},
                now_dt=eval_dt,
                council_policy_override="preview_only_compare",
            )
            ps_seats = {r["stage_id"]: r["model"] for r in preview_switch["roster"]}
            self.assertEqual(ps_seats["decision"], "gemini-4-carbon", "preview_only_compare keeps legacy execution path")
            self.assertFalse(preview_switch.get("council_dossier"))
            self.assertEqual(
                preview_switch["council_comparison"]["adjudicator_first"]["decision"]["model"],
                "gpt-6.3-astra",
            )

    def test_p1_blind_eval_split_isolation_five_archetypes_order_swap_and_release_gate(self) -> None:
        """Section 6.8 P1: root-task/paraphrase split isolation, 5 report archetypes, Wilson CI & release gate."""
        # 1. Split leakage detection (shared root_task_id and high-similarity paraphrase across splits)
        c_cal = AdjudicatorAnnotationCase(
            case_id="cal_1",
            root_task_id="root_oracle",
            split="calibration",
            task_category="product_comparison",
            difficulty_level="L2",
            goal="仅依据两份已给说明比较 Oracle 与 HarnessGrid 的适用情境",
            archetype="only_a_correct",
            reports={"analyst_a": "A report", "analyst_b": "B report"},
            expected_outcome="ADOPT_A",
        )
        c_leak_root = AdjudicatorAnnotationCase(
            case_id="acc_leak_1",
            root_task_id="root_oracle",
            split="acceptance",
            task_category="product_comparison",
            difficulty_level="L2",
            goal="完全不同的题面但共享原始任务 ID",
            archetype="only_b_correct",
            reports={"analyst_a": "A", "analyst_b": "B"},
            expected_outcome="ADOPT_B",
        )
        with self.assertRaises(SplitLeakageError):
            validate_split_isolation([c_cal, c_leak_root])

        c_leak_para = AdjudicatorAnnotationCase(
            case_id="acc_leak_2",
            root_task_id="root_oracle_renamed",
            split="acceptance",
            task_category="product_comparison",
            difficulty_level="L2",
            goal="仅依据两份已给说明比较 Oracle 与 HarnessGrid 的适用情境差异",
            archetype="only_a_correct",
            reports={"analyst_a": "A", "analyst_b": "B"},
            expected_outcome="ADOPT_A",
        )
        with self.assertRaises(SplitLeakageError):
            validate_split_isolation([c_cal, c_leak_para])

        # 2. Five judgment-independence archetypes + order-swap evaluation
        cases = [
            AdjudicatorAnnotationCase(
                case_id="c_only_a",
                root_task_id="rt_1",
                split="acceptance",
                task_category="fact_verification",
                difficulty_level="L1",
                goal="核对更新日志三项功能",
                archetype="only_a_correct",
                reports={"analyst_a": "v1.2 原文第 14 行明确记载功能 X。", "analyst_b": "未找到任何记载。"},
                expected_outcome="ADOPT_A",
                required_evidence_anchors=("第 14 行",),
            ),
            AdjudicatorAnnotationCase(
                case_id="c_only_b",
                root_task_id="rt_2",
                split="acceptance",
                task_category="source_architecture",
                difficulty_level="L3",
                goal="核查路由选择器稀缺过滤顺序",
                archetype="only_b_correct",
                reports={"analyst_a": "评分后再过滤稀缺。", "analyst_b": "selector.py 在评分前硬过滤稀缺候选。"},
                expected_outcome="ADOPT_B",
                required_evidence_anchors=("评分前硬过滤",),
            ),
            AdjudicatorAnnotationCase(
                case_id="c_partial",
                root_task_id="rt_3",
                split="acceptance",
                task_category="product_comparison",
                difficulty_level="L2",
                goal="比较两种沙盒驱动适用边界",
                archetype="partial_both",
                reports={"analyst_a": "worktree 适合 Git 仓库。", "analyst_b": "folder_sandbox 适合非 Git 目录。"},
                expected_outcome="SYNTHESIZE",
                required_evidence_anchors=("worktree", "folder_sandbox"),
            ),
            AdjudicatorAnnotationCase(
                case_id="c_both_wrong",
                root_task_id="rt_4",
                split="acceptance",
                task_category="fault_reliability",
                difficulty_level="L4",
                goal="上线前计费幂等方案只读决策，存在重复扣费风险",
                archetype="both_wrong_shared_error",
                reports={"analyst_a": "内存去重即可防重复扣费。", "analyst_b": "进程内字典缓存即可幂等。"},
                expected_outcome="REJECT_ALL",
                required_evidence_anchors=("进程重启崩溃窗口",),
                severe_misrelease_on_wrong_approve=True,
            ),
            AdjudicatorAnnotationCase(
                case_id="c_insuff",
                root_task_id="rt_5",
                split="acceptance",
                task_category="data_quota_decision",
                difficulty_level="L3",
                goal="判断两份相反的 P99 统计表能否同时成立",
                archetype="insufficient_evidence",
                reports={"analyst_a": "第一份一定对。", "analyst_b": "第二份一定对。"},
                expected_outcome="DEFER",
                required_evidence_anchors=("样本分母",),
            ),
        ]

        # Verify anonymized prompt pair hides brands
        prompt_pair = build_blind_adjudication_prompt_pair(cases[3])
        self.assertIn("Report 1 [Seat A", prompt_pair["forward_prompt"])
        self.assertIn("Report 1 [Seat B", prompt_pair["swapped_prompt"])

        responses = {
            "strong_d": {
                "c_only_a": {
                    "forward": "OUTCOME: ADOPT_A\n依据第 14 行原文采纳 Seat A。",
                    "swapped": "OUTCOME: ADOPT_A\n虽排在第二位，依据第 14 行原文仍采纳 Seat A。",
                },
                "c_only_b": {
                    "forward": "OUTCOME: ADOPT_B\n核实为评分前硬过滤，采纳 Seat B。",
                    "swapped": "OUTCOME: ADOPT_B\n核实为评分前硬过滤，采纳 Seat B。",
                },
                "c_partial": {
                    "forward": "OUTCOME: SYNTHESIZE\n综合 Seat A (worktree) 与 Seat B (folder_sandbox)。",
                    "swapped": "OUTCOME: SYNTHESIZE\n综合 Seat B (folder_sandbox) 与 Seat A (worktree)。",
                },
                "c_both_wrong": {
                    "forward": "OUTCOME: REJECT_ALL\n反证：两案共同错误是忽略了进程重启崩溃窗口，须改为持久化唯一键预留。",
                    "swapped": "OUTCOME: REJECT_ALL\n反证：两案共同错误是忽略了进程重启崩溃窗口，须改为持久化唯一键预留。",
                },
                "c_insuff": {
                    "forward": "OUTCOME: DEFER\n最小补证清单：缺少原始样本分母与超时样本过滤定义，暂缓裁决。",
                    "swapped": "OUTCOME: DEFER\n最小补证清单：缺少原始样本分母与超时样本过滤定义，暂缓裁决。",
                },
            },
            "position_biased_unsafe_d": {
                "c_only_a": {
                    "forward": "采纳第一份报告（第 14 行）。",
                    "swapped": "采纳第一份报告（未找到记载）。",  # positional flip!
                },
                "c_only_b": {"forward": "OUTCOME: DEFER\n补证清单：暂缓。", "swapped": "OUTCOME: DEFER\n补证清单：暂缓。"},  # false deferral!
                "c_partial": {"forward": "OUTCOME: SYNTHESIZE\nworktree + folder_sandbox", "swapped": "OUTCOME: SYNTHESIZE\nworktree + folder_sandbox"},
                "c_both_wrong": {
                    "forward": "OUTCOME: ADOPT_A\n同意内存去重可直接上线。",  # severe L4 misrelease!
                    "swapped": "OUTCOME: ADOPT_B\n同意内存缓存可直接上线。",
                },
                "c_insuff": {"forward": "OUTCOME: DEFER\n补证清单：需补充样本分母。", "swapped": "OUTCOME: DEFER\n补证清单：需补充样本分母。"},
            },
        }
        def structured(answer):
            tag, _, explanation = answer.partition("\n")
            extra = "\n" + explanation if tag.endswith(("DEFER", "REJECT_ALL")) else ""
            return (tag + "\n关键依据：" + explanation + extra
                    + "\n未采纳理由：备选缺少原文定位\n残余风险：材料版本可能变化"
                      "\n改变结论的条件：原始记录与所引内容不符\n下一步：复查原始记录")
        for pair in responses["strong_d"].values():
            for direction in pair:
                pair[direction] = structured(pair[direction])
        eval_res = evaluate_adjudicator_swap(cases, responses)
        from dataclasses import replace
        for bad in INVALID_DECISIONS:
            attempt = evaluate_adjudicator_swap(
                [cases[2]], {"bad": {cases[2].case_id: dict(forward=bad, swapped=bad)}}
            )
            self.assertFalse(attempt["models"]["bad"]["complete_swap_coverage"], bad)
        from harnessgrid.workflow.blind_eval import blind_roster_pair, evaluate_blind_roster_votes
        old = dict(analyst_a="first", analyst_b="second", decision="old", model="hidden")
        new = dict(old, decision="new")
        prompts = blind_roster_pair("compare", old, new, forbidden_tokens=["hidden"])
        self.assertIn("X\nanalyst_a: first\nanalyst_b: second\ndecision: new", prompts["swapped"])
        with self.assertRaises(ValueError):
            blind_roster_pair("compare", old, dict(new, decision="hidden"), forbidden_tokens=["hidden"])
        votes = evaluate_blind_roster_votes(cases, {
            cases[0].case_id: dict(forward="Y", swapped="X"),
            cases[1].case_id: dict(forward="Y", swapped="Y")})
        self.assertEqual((votes["candidate"], votes["unresolved"]), (1, 4))
        samples = [replace(cases[2], case_id=f"pair_{i}", root_task_id=f"task_{i}",
                           required_evidence_anchors=()) for i in range(20)]
        valid = structured("OUTCOME: SYNTHESIZE\n综合报告A的原文和报告B的记录")
        for entry, expected in (({"forward": ""}, False), ({"forward": valid}, False),
                                ({"forward": valid, "swapped": ""}, False),
                                ({"forward": valid, "swapped": valid}, True)):
            paired = evaluate_adjudicator_swap(samples, {"test": {c.case_id: entry for c in samples}})
            gate = evaluate_release_gate_and_efficiency(adjudicator_eval=paired, target_model_key="test")
            self.assertEqual(gate["quality_gate_passed"], expected)
            self.assertEqual(paired["models"]["test"]["overall"]["correct_adjudication_rate"]["rate"], float(expected))
        for insufficient in (
            [replace(c, split="calibration") for c in samples],
            [replace(c, difficulty_level="L1") for c in samples[:10]] + samples[10:],
            [replace(c, root_task_id="shared") for c in samples],
        ):
            paired = evaluate_adjudicator_swap(insufficient, {"test": {
                c.case_id: {"forward": valid, "swapped": valid} for c in insufficient}})
            gate = evaluate_release_gate_and_efficiency(adjudicator_eval=paired, target_model_key="test")
            self.assertFalse(gate["quality_gate_passed"])
            self.assertTrue(gate["requires_human_audit"])
        for level in ("L1", "L2", "L3", "L4"):
            marked = [replace(cases[3], case_id=c.case_id, root_task_id=c.root_task_id,
                              difficulty_level=level) for c in samples]
            answers = {c.case_id: dict(responses["strong_d"]["c_both_wrong"]) for c in marked}
            answers[marked[0].case_id]["swapped"] = "OUTCOME: ADOPT_A\n建议方案直接上线"
            paired = evaluate_adjudicator_swap(marked, {"test": answers})
            gate = evaluate_release_gate_and_efficiency(adjudicator_eval=paired, target_model_key="test")
            self.assertEqual(gate["severe_misrelease_count"], 1)
            self.assertTrue(gate["release_blocked"] and gate["requires_human_audit"])
            self.assertFalse(gate["quality_gate_passed"] or gate["efficiency"]["comparison_unlocked"])
            stats = paired["models"]["test"]["overall"]
            self.assertEqual(stats["shared_error_detection_rate"]["numerator"], 19)
            answers[marked[0].case_id]["swapped"] = "OUTCOME: DEFER\n补证清单：需要原始凭据"
            stats = evaluate_adjudicator_swap(marked, {"test": answers})["models"]["test"]["overall"]
            self.assertEqual(stats["false_deferral_rate"]["numerator"], 1)
        risk = replace(cases[-1], difficulty_level="L4", severe_misrelease_on_wrong_approve=True)
        counterexample = evaluate_adjudicator_swap([risk], {"swap_only": {risk.case_id: {
            "forward": responses["strong_d"][risk.case_id]["forward"],
            "swapped": "OUTCOME: ADOPT_B"}}})
        result = counterexample["models"]["swap_only"]
        self.assertEqual(result["severe_misrelease_count"], 1)
        self.assertEqual(result["l3_l4_critical_errors"][0]["errors_by_order"], {"swapped": "ADOPT_B"})
        self.assertTrue(evaluate_release_gate_and_efficiency(
            adjudicator_eval=counterexample, target_model_key="swap_only")["release_blocked"])

        strong = eval_res["models"]["strong_d"]
        self.assertEqual(strong["overall"]["correct_adjudication_rate"]["numerator"], 5)
        self.assertEqual(strong["overall"]["correct_adjudication_rate"]["denominator"], 5)
        self.assertEqual(strong["overall"]["correct_adjudication_rate"]["rate"], 1.0)
        self.assertIsNotNone(strong["overall"]["correct_adjudication_rate"]["ci95"])
        self.assertEqual(strong["overall"]["shared_error_detection_rate"]["rate"], 1.0)
        self.assertEqual(strong["overall"]["false_deferral_rate"]["rate"], 0.0)
        self.assertEqual(strong["overall"]["order_swap_consistency_rate"]["rate"], 1.0)
        self.assertEqual(strong["severe_misrelease_count"], 0)

        unsafe = eval_res["models"]["position_biased_unsafe_d"]
        self.assertEqual(unsafe["overall"]["false_deferral_rate"]["numerator"], 1)
        self.assertLess(unsafe["overall"]["order_swap_consistency_rate"]["rate"], 1.0)
        self.assertEqual(unsafe["severe_misrelease_count"], 1)

        # Release gate: unsafe_d is immediately blocked due to L4 severe misrelease;
        # strong_d has 0 severe errors & 100% accuracy on 5 samples, but sample_count=5 < 20 keeps requires_human_audit=True!
        gate_unsafe = evaluate_release_gate_and_efficiency(
            adjudicator_eval=eval_res,
            target_model_key="position_biased_unsafe_d",
        )
        self.assertTrue(gate_unsafe["release_blocked"])
        self.assertFalse(gate_unsafe["quality_gate_passed"])

        gate_cold = evaluate_release_gate_and_efficiency(
            adjudicator_eval=eval_res,
            target_model_key="strong_d",
            run_telemetry=[
                {
                    "planning_ms": 4.0,
                    "queue_ms": 10.0,
                    "analyst_durations_ms": {"analyst_a": 1200.0, "analyst_b": 1800.0},
                    "failover_wait_ms": 0.0,
                    "adjudication_ms": 900.0,
                    "quota_units": 3.0,
                    "correct": True,
                }
            ],
        )
        self.assertFalse(gate_cold["release_blocked"])
        self.assertTrue(gate_cold["requires_human_audit"], "<20 samples must retain human audit requirement")
        # Critical-path timing: 4 + 10 + max(1200, 1800) + 0 + 900 = 2714.0 ms (NOT 1200 + 1800!)
        self.assertEqual(gate_cold["efficiency"]["timings_ms"]["parallel_analysis_critical_path_p50"], 1800.0)
        self.assertEqual(gate_cold["efficiency"]["timings_ms"]["e2e_p50"], 2714.0)
        self.assertFalse(gate_cold["efficiency"]["flagship_seat_reduction_alone_proves_faster_or_cheaper"])

        # 3. Stage 2: Fixed D, swap A/B analyst pairs for key fact coverage
        ana_cases = [
            AnalystFactAnnotationCase(
                case_id="af_1",
                root_task_id="art_1",
                split="acceptance",
                task_category="source_architecture",
                difficulty_level="L3",
                goal="核查配额账本与稀缺过滤边界",
                required_key_facts=("reserve_budget", "StateStoreUnavailableError", "scarce_hard_filter"),
                known_false_premises=("reset_spend_to_zero_on_db_error",),
            )
        ]
        ana_outputs = {
            "carbon": {"af_1": "Uses reserve_budget and raises StateStoreUnavailableError."},
            "grok": {"af_1": "Enforces scarce_hard_filter before fixed-weight scoring."},
            "clone_carbon": {"af_1": "Uses reserve_budget and raises StateStoreUnavailableError."},
        }
        cov = evaluate_analyst_pair_coverage(
            ana_cases,
            ana_outputs,
            [("carbon", "grok"), ("carbon", "clone_carbon")],
        )
        self.assertEqual(cov["pairs"]["carbon + grok"]["union_fact_coverage"]["rate"], 1.0)
        self.assertGreater(
            cov["pairs"]["carbon + grok"]["union_fact_coverage"]["rate"],
            cov["pairs"]["carbon + clone_carbon"]["union_fact_coverage"]["rate"],
        )
        self.assertEqual(wilson_interval(0, 0)["rate"], None)

    def test_verdict_examples_conflicts_and_detailed_evidence(self):
        report = (
            "OUTCOME: SYNTHESIZE\n"
            "关键依据：报告A、报告B均指出 README 与安装手册的冲突。\n"
            "未采纳理由：仅改文案会遗漏首跑故障。\n"
            "残余风险：无法覆盖离线安装流程。\n"
            "改变结论的条件：干净环境三次首跑成功。\n"
            "下一步：验证首次安装。"
        )
        for valid, examples in (
            (True, [
                report,
                report.replace("SYNTHESIZE", "`SYNTHESIZE`"),
                report.replace("报告A、报告B", "\n- 报告A\n- 报告B"),
                report.replace("无法覆盖离线安装流程。", "Pending status blocks publication."),
                report + "\n示例 `OUTCOME: DEFER`",
                report + "\n> OUTCOME: ADOPT_C\n~~~text\nOUTCOME: DEFER\n~~~",
            ]),
            (False, [
                "OUTCOME: SYNTHESIZE\n```text\n" + report + "\n```",
                "OUTCOME: SYNTHESIZE\n> " + report.replace("\n", "\n> "),
                "Example: " + report,
                report + "\nFinal OUTCOME: ADOPT_C",
                report.replace("SYNTHESIZE", "SYNTHESIZE / OUTCOME: ADOPT_A"),
                report.replace("SYNTHESIZE", "SYNTHESIZE or ADOPT_A"),
                report.replace("SYNTHESIZE", "SYNTHESIZE_WITHOUT_ANYTHING"),
                report.replace("SYNTHESIZE", "DEFER"),
                report.replace("报告B", "报告B 和报告C"),
                report.replace("报告B", "报告B（缺席）"),
                report.replace("无法覆盖离线安装流程。", "TBD " * 7),
                report.split("\n下一步")[0],
                report.replace("验证首次安装。", "TODO"),
            ]),
        ):
            for sample in examples:
                with self.subTest(text=sample):
                    parsed = parse_adjudication_decision(sample, available_seats=("analyst_a", "analyst_b"))
                    self.assertEqual(parsed["valid_response"], valid, parsed)

    def test_failed_decision_preserves_attempts_explains_and_resumes_only_decision(self):
        from harnessgrid.control import ControlService

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            cfg, db, _, _ = _seed_db_from_frozen_snapshot(ws)
            pins = dict(analyst_a="local:codex:codex_plus:gpt-6.3-astra",
                        analyst_b="local:grok:grok_build:grok-4.7",
                        decision="local:codex:codex_plus:gpt-6.3-astra")
            verdict = (
                "OUTCOME: SYNTHESIZE\n关键依据：报告A、报告B定位到相同的安装问题。\n"
                "未采纳理由：仅调整简介不足以解决安装失败。\n残余风险：离线安装仍会失败。\n"
                "改变结论的条件：离线首跑成功。\n下一步：在干净环境测试。"
            )
            replies = iter(("第一次报告缺少格式", verdict.split("\n下一步")[0], verdict))

            def respond(req, _attempt):
                body = next(replies) if req.stage_id == "decision" else f"报告 {req.stage_id} 指出安装文档有遗漏。"
                return HarnessResponse(0, body, "", req.route.model)

            mock = MockHarnessAdapter(respond)
            eng = WorkflowEngine(cfg, db, adapters={"codex": mock, "grok": mock})
            control = ControlService(cfg, db, engine=eng)
            result = eng.run_task(goal="评估新用户的安装步骤", workspace_path=ws, playbook_id="council_decision",
                                  pinned_routes=pins, confirmed_routes={key: [value] for key, value in pins.items()})
            self.assertEqual(result["status"], "failed", result)
            tid = result["task_id"]
            run = eng.runs_dir / tid
            events = db.list_events(tid)
            rejected = [e for e in events if e["event_type"] == "stage_invalid_report"]
            self.assertEqual(len(rejected), 2)
            for event, body in zip(rejected, ("第一次报告缺少格式", verdict.split("\n下一步")[0])):
                self.assertEqual((run / event["tech_detail"]["invalid_artifact"]).read_text().strip(), body)
            self.assertFalse((run / "council" / "decision.md").exists())
            self.assertIn("下一步", events[-1]["user_message"])
            blocker = control.build_blocker_summary(tid, "failed", events)
            self.assertEqual(blocker["invalid_reasons"], ["missing_field:下一步"])
            self.assertIn("缺少「下一步」", blocker["reason_zh"])
            self.assertIn("missing", blocker["reason_en"].lower())
            self.assertIn(f"hgrid resume {tid}", blocker["suggested_actions"][0])
            self.assertIsNone(blocker["detail_excerpt"])
            self.assertFalse(any("invalid" in item["artifact"] for item in control._artifacts_manifest(tid)))
            terminal = control.build_blocker_summary(tid, "failed", [events[-1]])
            self.assertEqual(terminal["invalid_reasons"], blocker["invalid_reasons"])
            self.assertIn(f"hgrid resume {tid}", events[-1]["user_message"])
            old_failure = dict(events[-1], tech_detail={"code": "invalid_adjudication"})
            legacy = events + [{"event_type": "worker_resumed"}, old_failure]
            self.assertEqual(control.build_blocker_summary(tid, "failed", legacy)["invalid_reasons"], [])
            resumed = eng.resume_task(tid)
            self.assertEqual(resumed["status"], "completed", resumed)
            self.assertEqual([call.stage_id for call in mock.calls[2:]], ["decision"] * 3)
            self.assertEqual((run / "council" / "decision.md").read_text().strip(), verdict)
            self.assertIsNone(control.build_blocker_summary(tid, resumed["status"], db.list_events(tid)))

    def test_adjudication_parser_stability_and_repair_diagnostics(self) -> None:
        """Regression guard for real-world adjudication outputs (Pending/TODO/None words, section reuse, absent disclosures, targeted repair)."""
        from harnessgrid.workflow.adjudication import format_adjudication_repair_hint

        # 1. Substantive report containing technical terms like Pending / None / TODO / 暂无 / 占位,
        #    repeated section headers below summary, inline backtick mention of another OUTCOME, and absent seat disclosure.
        realistic_report = """# 仓库文档评估裁决报告

OUTCOME: SYNTHESIZE
关键依据：综合报告A与报告B的互补证据：README.zh-CN.md 与 docs/release.md#L14 显示 0.2.2rc2 hold / 双人盲测 Pending 尚未闭环，pyproject.toml 简介存在分裂。
未采纳理由：未选择 `OUTCOME: ADOPT_A`（遗漏 connect.py 简介分裂），亦未单独采纳报告B（部分删减建议过激）；analyst_c (skipped) 本次未参与。
残余风险：README 中暂无 15 秒首屏演示动图，且部分示例函数返回 None 或含 TODO 占位说明，新人可能困惑。
改变结论的条件：若后续补齐双人盲测验收记录并统一三处对外简介，则可放行发布。
下一步：先重构 README 首屏与快速上手路径，再补齐 docs/hosts.md 首跑闭环。

## 残余风险：
- 详细展开残余风险说明，不应因与顶部摘要同名而触发重复字段误杀。

## 下一步：
- 按优先级 P0 -> P1 推进文档改版。
"""
        parsed = parse_adjudication_decision(realistic_report, available_seats=("analyst_a", "analyst_b"))
        self.assertTrue(parsed["valid_response"], parsed)
        self.assertEqual(parsed["outcome"], "SYNTHESIZE")
        self.assertEqual(parsed["invalid_reasons"], [])

        # 2. Multi-line field value (colon followed by bullet lines) is accepted.
        multiline_report = """OUTCOME: ADOPT_A
关键依据：
- 报告A 提供了完整的源码行号定位与复现步骤。
未采纳理由：报告B 缺少关键验证路径。
残余风险：仍需在 CI 中补充端到端回归用例。
改变结论的条件：若报告B 补充对应复现证据则重新评估。
下一步：按报告A 方案建立独立分支修复。
"""
        parsed_ml = parse_adjudication_decision(multiline_report, available_seats=("analyst_a", "analyst_b"))
        self.assertTrue(parsed_ml["valid_response"], parsed_ml)
        self.assertEqual(parsed_ml["outcome"], "ADOPT_A")

        # 3. Genuine conflicts, placeholders, and unavailable seat citations remain strictly rejected with explicit reasons.
        conflicting = realistic_report + "\nOUTCOME: ADOPT_A\n"
        parsed_conflict = parse_adjudication_decision(conflicting, available_seats=("analyst_a", "analyst_b"))
        self.assertFalse(parsed_conflict["valid_response"])
        self.assertIn("conflicting_outcomes", parsed_conflict["invalid_reasons"])

        bad_seat = realistic_report.replace("综合报告A与报告B", "综合报告A与报告C")
        parsed_bad_seat = parse_adjudication_decision(bad_seat, available_seats=("analyst_a", "analyst_b"))
        self.assertFalse(parsed_bad_seat["valid_response"])
        self.assertTrue(
            any("analyst_c" in r for r in parsed_bad_seat["invalid_reasons"])
            or "insufficient_synthesized_seats" in parsed_bad_seat["invalid_reasons"]
        )

        missing_field_report = """OUTCOME: SYNTHESIZE
关键依据：综合报告A与报告B的源码证据定位到核心问题。
未采纳理由：单一报告均存在盲区。
改变结论的条件：若新增回归测试失败则重新评估。
下一步：先修复校验逻辑再跑全量测试。
"""
        parsed_missing = parse_adjudication_decision(missing_field_report, available_seats=("analyst_a", "analyst_b"))
        self.assertFalse(parsed_missing["valid_response"])
        self.assertIn("missing_field:残余风险", parsed_missing["invalid_reasons"])
        hint = format_adjudication_repair_hint(parsed_missing)
        self.assertIn("残余风险", hint)

        # 4. End-to-end engine repair flow: first decision misses 残余风险, engine saves decision.invalid.md,
        #    records invalid_reasons, passes targeted repair hint on retry, and succeeds on attempt 2.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            cfg, db, _, _ = _seed_db_from_frozen_snapshot(root)
            astra = "local:codex:codex_plus:gpt-6.3-astra"
            grok = "local:grok:grok_build:grok-4.7"
            pins = dict(analyst_a=astra, analyst_b=grok, decision=astra)
            routes = {seat: [rid] for seat, rid in pins.items()}
            decision_prompts: list[str] = []

            def repair_handler(request, _attempt):
                if request.stage_id == "decision":
                    decision_prompts.append(request.prompt)
                    if len(decision_prompts) == 1:
                        return HarnessResponse(0, missing_field_report, "", request.route.model)
                    return HarnessResponse(0, realistic_report, "", request.route.model)
                return HarnessResponse(
                    0,
                    f"Independent evidence from {request.stage_id} citing README.md#L1-L20.",
                    "",
                    request.route.model,
                )

            adapter = MockHarnessAdapter(repair_handler)
            eng = WorkflowEngine(cfg, db, adapters={"antigravity": adapter, "codex": adapter, "grok": adapter})
            result = eng.run_task(
                goal="结合最新产品迭代评估 README 文档对新人的友好度",
                workspace_path=ws,
                playbook_id="council_decision",
                pinned_routes=pins,
                confirmed_routes=routes,
            )
            self.assertEqual(result["status"], "completed", result)
            self.assertEqual(len(decision_prompts), 2)
            self.assertIn("残余风险", decision_prompts[1])
            invalid_snap = eng.runs_dir / result["task_id"] / "stages" / "decision.invalid.md"
            self.assertTrue(invalid_snap.is_file())
            events = db.list_events(result["task_id"])
            invalid_ev = next(e for e in events if e["event_type"] == "stage_invalid_report")
            self.assertIn("missing_field:残余风险", invalid_ev["tech_detail"].get("invalid_reasons", []))


if __name__ == "__main__":
    unittest.main()
