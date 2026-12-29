"""Tests for v0.1.1 parallel council_decision mode (A/B/C independent fan-out -> D synthesis fan-in)."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest

try:
    from _env import IsolatedEnvTestCase
except ImportError:
    from tests._env import IsolatedEnvTestCase
from pathlib import Path

from harnessgrid.config import GridConfig, RoutingConfig
from harnessgrid.contracts import CostMode, HarnessRequest, HarnessResponse, ModelTier, RouteSpec, StageRequirement
from harnessgrid.harnesses.mock import MockHarnessAdapter
from harnessgrid.mcp_server import HarnessGridMCPServer
from harnessgrid.router.state_db import StateDB
from harnessgrid.workflow.engine import WorkflowEngine
from harnessgrid.workflow.playbooks import PlaybookSpec


def _seed_three_families(db: StateDB) -> tuple[RouteSpec, RouteSpec, RouteSpec]:
    r_gemini = RouteSpec(
        node="local",
        harness="mock",
        account_id="gemini_sub",
        family="gemini",
        model="gemini-4-carbon",
        tier=ModelTier.FLAGSHIP,
        capabilities=("reasoning", "architecture", "frontend_ui", "verification"),
        cost_mode=CostMode.SUBSCRIPTION_QUOTA,
    )
    r_openai = RouteSpec(
        node="local",
        harness="mock",
        account_id="openai_sub",
        family="openai",
        model="gpt-6.2-astra",
        tier=ModelTier.FLAGSHIP,
        capabilities=("reasoning", "architecture", "backend_code", "verification"),
        cost_mode=CostMode.SUBSCRIPTION_QUOTA,
    )
    r_deepseek = RouteSpec(
        node="local",
        harness="mock",
        account_id="deepseek_sub",
        family="deepseek",
        model="deepseek-v4-pro",
        tier=ModelTier.BALANCED,
        capabilities=("reasoning", "architecture", "backend_code", "verification"),
        cost_mode=CostMode.SUBSCRIPTION_QUOTA,
    )
    for r in (r_gemini, r_openai, r_deepseek):
        db.upsert_route(r)
    return r_gemini, r_openai, r_deepseek


class TestCouncilDecision(IsolatedEnvTestCase):
    def test_timing_parallel_wall_and_recovery(self):
        from harnessgrid.workflow.runtime import timings
        def at(s):
            return f"2026-01-01T00:00:{s:02d}+00:00"

        row = dict(status="completed", created_at=at(0), updated_at=at(19))
        events = [dict(at=at(s), event_type=kind, stage_id=seat) for s, kind, seat in [
            (1, "stage_started", "a"), (2, "stage_started", "b"),
            (5, "attempt_finished", "a"), (6, "attempt_finished", "b"),
            (7, "waiting_quota", "d"), (12, "worker_resumed", None),
            (13, "stage_started", "d"), (15, "attempt_finished", "d"),
            (16, "verification_started", None), (17, "delivery_started", None)]]
        stats = timings(row, events)
        self.assertEqual(stats["total_ms"], 19000)
        self.assertEqual(stats["since_resume_ms"], 7000)
        self.assertIsNone(timings(row, [])["since_resume_ms"])
        self.assertEqual(stats["stages_ms"], dict(a=4000, b=4000, d=2000))
        self.assertEqual(stats["waits"], [{"quota_ms": 5000}])
        self.assertEqual(stats["verification_ms"], 1000)
        self.assertIsNone(timings(row, [])["preparation_ms"])
        failed = timings(dict(row, status="failed", updated_at=at(9)), [
            dict(at=at(3), event_type="verification_started"),
            dict(at=at(9), event_type="task_failed_closed")])
        self.assertEqual(failed["verification_ms"], 6000)
        self.assertIsNone(failed["delivery_ms"])
        resumed = timings(row, [dict(at=at(s), event_type=k) for s, k in [
            (1, "verification_started"), (5, "task_failed_closed"), (8, "worker_resumed"),
            (9, "verification_started"), (11, "delivery_started"), (12, "task_completed")]])
        self.assertEqual(resumed["verification_ms"], 6000)
        self.assertEqual(resumed["total_ms"], 12000)
        self.assertEqual(resumed["since_resume_ms"], 4000)
        repeated = timings(row, [dict(at=at(n), event_type="worker_resumed") for n in (5, 18)])
        self.assertEqual(repeated["since_resume_ms"], 1000)
        quota = timings(row, [dict(at=at(s), event_type=k, stage_id="verify") for s, k in [
            (1, "stage_started"), (2, "attempt_finished"), (3, "waiting_quota"),
            (40, "worker_resumed"), (41, "stage_started"), (42, "attempt_finished")]])
        self.assertEqual(quota["stage_execution_ms"]["verify"], 2000)
        self.assertEqual(quota["stages_ms"]["verify"], 41000)
        checked = timings(row, [dict(at=at(s), event_type=k, stage_id="implement") for s, k in [
            (1, "stage_started"), (2, "attempt_finished"), (8, "check_finished")]])
        self.assertEqual(checked["stage_execution_ms"]["implement"], 1000)
        self.assertEqual(checked["stages_ms"]["implement"], 7000)

    def test_worker_loss_lock_and_early_synthesis(self):
        from harnessgrid.workflow.runtime import acquire, marker, inspect_worker, timings
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = StateDB(root / "state")
            _seed_three_families(db)
            calls = []

            def handler(req, attempt):
                calls.append(req.stage_id)
                if req.stage_id == "decision":
                    self.assertIn("early_synthesis", req.prompt)
                    self.assertIn("ABSENT ANALYSTS (EARLY SYNTHESIS)", req.prompt)
                    self.assertEqual(engine.resume_task(req.task_id)["error_code"], "worker_busy")
                return HarnessResponse(0, "Evidence supports option A. Risk is bounded by the rollback plan.",
                                       "", req.route.model)

            engine = WorkflowEngine(GridConfig(routing=RoutingConfig(early_synthesis=True, council_roster_policy="legacy")), db,
                                    adapters={"mock": MockHarnessAdapter(handler)})
            result = engine.run_task(goal="choose", workspace_path=root, playbook_id="council_decision")
            key = result["task_id"]
            self.assertCountEqual(calls, ["analyst_a", "analyst_b", "decision"])
            self.assertIn("early_synthesis", (engine.runs_dir / key / "council/decision.md").read_text())
            stats = timings(db.get_task(key), db.list_events(key))
            self.assertEqual(len(stats["attempts"]), 3)
            self.assertIsNotNone(stats["delivery_ms"])
            db.update_task(key, status="running")
            with acquire(marker(db, key)):
                self.assertEqual(inspect_worker(db, key)["status"], "running")
            self.assertEqual(inspect_worker(db, key)["status"], "failed")
            self.assertEqual(db.list_events(key)[-1]["tech_detail"]["code"], "worker_lost")
            self.assertEqual(engine.resume_task(key)["status"], "completed")
            self.assertEqual(len(calls), 3)

    def test_parallel_exception_preserves_other_seats(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = StateDB(root / "state")
            _seed_three_families(db)
            calls = []

            def handler(req, attempt):
                calls.append(req.stage_id)
                if req.stage_id == "analyst_a" and calls.count(req.stage_id) == 1:
                    raise RuntimeError("simulated interruption")
                return HarnessResponse(0, "OK_" + req.stage_id, "", req.route.model)

            engine = WorkflowEngine(GridConfig(routing=RoutingConfig(council_roster_policy="legacy")), db, adapters={"mock": MockHarnessAdapter(handler)})
            key = "tsk_crash"
            with self.assertRaises(RuntimeError):
                engine.run_task(task_id=key, goal="choose", workspace_path=root, playbook_id="council_decision")
            self.assertEqual(db.get_task(key)["status"], "failed")
            self.assertEqual(engine.resume_task(key)["status"], "completed")
            self.assertEqual(calls.count("analyst_b"), 1)
            self.assertEqual(calls.count("analyst_c"), 1)

    def test_brief_fact_comparisons_keep_product_and_evidence_tasks_distinct(self):
        from harnessgrid.workflow.council_taxonomy import analyze_council_task

        for goal in ("用3句话对比 Python unittest 和 pytest 的主要差异。",
                     "用两句话说说集合与列表的对比。", "Compare a list and a tuple in 3 sentences."):
            with self.subTest(goal=goal):
                task = analyze_council_task(goal)
                self.assertEqual((task.primary_category, task.primary_label_zh, task.final_level),
                                 ("fact_verification", "简短知识对比", "L1"))
                self.assertEqual(task.category_weights, {"fact_verification": 1.0})
                self.assertIn("知识对比", task.single_route_hint)
                self.assertNotIn("成本", "".join(task.analyst_focus_zh + task.adjudicator_checks_zh))
        for goal in ("用3句话对比两款产品", "用两句话对比 A 和 B 的适用场景", "Compare two products in 3 sentences"):
            self.assertEqual(analyze_council_task(goal).primary_category, "product_comparison")
        self.assertNotEqual(analyze_council_task("用3句话对比甲和乙", provided_inputs={"has_text": True})
                            .primary_label_zh, "简短知识对比")
        self.assertNotEqual(analyze_council_task("用3句话对比两个项目源码").primary_label_zh, "简短知识对比")
        self.assertNotEqual(analyze_council_task("用3句话分析可读性").primary_label_zh, "简短知识对比")

    def test_brief_council_uses_empty_directories_and_preserves_audit(self):
        from harnessgrid.harnesses.generic_cli import council_web_tools
        from harnessgrid.workflow.council_taxonomy import analyze_council_task, brief_comparison

        goal = "请用2席并行决策（只读，禁止修改文件、禁止执行命令），用3句话对比 Python unittest 和 pytest 的主要差异。"
        analysis = analyze_council_task(goal, explicit_council_requested=True)
        self.assertEqual(analysis.final_level, "L1")
        self.assertEqual(analysis.primary_label_zh, "简短知识对比")
        self.assertIsNone(analysis.single_route_hint)
        for detail in ("根据本项目源码", "请提供最新版本的引用", "上线前安全评估", "选型推荐"):
            self.assertFalse(brief_comparison(goal + detail))
        self.assertFalse(brief_comparison(goal.replace("3句", "13句")))
        flags, policy = council_web_tools(goal)
        self.assertEqual(policy, "none")
        self.assertEqual(flags[flags.index("--tools") + 1], "read_file")
        self.assertEqual(flags[flags.index("--deny") + 1], "Read(*)")
        self.assertIn("--disable-web-search", flags)
        self.assertNotIn("--disallowed-tools", flags)
        non_brief_flags, non_brief_policy = council_web_tools(goal, brief=False)
        self.assertEqual(non_brief_policy, "search")
        self.assertIn("read_file", non_brief_flags[non_brief_flags.index("--tools") + 1])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "project"
            work.mkdir()
            (work / "project.txt").write_text("out of scope")
            db = StateDB(root / "state")
            _seed_three_families(db)
            seen = {}

            def handler(req, attempt):
                seen[req.stage_id] = req
                text = f"{req.stage_id}：甲内置。乙可扩展。二者均能测试。"
                if req.stage_id == "decision":
                    text = ("OUTCOME: SYNTHESIZE\n关键依据：报告A与报告B均列出依赖差异。\n"
                            "未采纳理由：未采用额外的选型建议。\n残余风险：不同版本的特性可能变化。\n"
                            "改变结论的条件：若标准库加入新框架则复查。\n下一步：按测试场景选择。\n"
                            "## 最终交付\n甲内置。\n乙可扩展。\n二者均能测试。")
                return HarnessResponse(exit_code=0, stdout=text,
                                       stderr="", requested_model=req.route.model)

            engine = WorkflowEngine(GridConfig(), db, adapters={"mock": MockHarnessAdapter(handler)})
            result = engine.run_task(goal=goal, workspace_path=work, playbook_id="council_decision")
            self.assertEqual(result["status"], "completed", result)
            self.assertEqual(set(seen), {"analyst_a", "analyst_b", "decision"})
            self.assertEqual(len({req.cwd for req in seen.values()}), 3)
            for req in seen.values():
                self.assertNotEqual(work, req.cwd)
                self.assertFalse((req.cwd / "project.txt").exists())
                self.assertEqual(req.council_goal, goal)
                self.assertIn("No tools", req.prompt)
            self.assertIn("## 最终交付", seen["decision"].prompt)
            self.assertIn("OUTCOME", seen["decision"].prompt)
            routes = json.loads(Path(result["deliverables_path"]).read_text())["verification"]["routes_used"]
            decision = next(r for r in routes if r["stage"] == "decision")
            self.assertEqual(decision["same_family_analysts"],
                             [r["stage"] for r in routes if r["stage"].startswith("analyst_")
                              and r["family"] == decision["family"]])

    def test_parallel_blind_analysts_diverse_families_and_fanin_synthesis(self) -> None:
        """A/B/C run in parallel across 3 distinct families without seeing each other; D synthesizes all 3."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "topic"
            work.mkdir()
            db = StateDB(root / "state")
            _seed_three_families(db)
            cfg = GridConfig(
                routing=RoutingConfig(
                    mode="auto",
                    strategy="balanced",
                    council_roster_policy="legacy",
                    preferred_families=("gemini", "openai", "deepseek"),
                )
            )

            seen_prompts: dict[str, str] = {}
            seen_families: dict[str, str] = {}
            active_analysts = {"curr": 0, "peak": 0}
            lock = threading.Lock()

            def handler(req: HarnessRequest, _attempt: int) -> HarnessResponse:
                if req.stage_id.startswith("analyst_"):
                    with lock:
                        active_analysts["curr"] += 1
                        active_analysts["peak"] = max(active_analysts["peak"], active_analysts["curr"])
                        seen_prompts[req.stage_id] = req.prompt
                        seen_families[req.stage_id] = req.route.family
                    time.sleep(0.05)  # Encourage overlap to prove parallel fan-out
                    with lock:
                        active_analysts["curr"] -= 1
                    return HarnessResponse(
                        exit_code=0,
                        stdout=(f"OPINION_FROM_{req.stage_id.upper()}_BY_{req.route.family.upper()}: recommend option X"
                                + "证据" * 2600 + f"CRITICAL_END_{req.stage_id}"),
                        stderr="",
                        requested_model=req.route.model,
                        observed_model=req.route.model,
                        evidence_level="observed_metadata",
                    )
                with lock:
                    seen_prompts[req.stage_id] = req.prompt
                return HarnessResponse(
                    exit_code=0,
                    stdout="# Final Synthesized Decision\nCombined A, B, and C cleanly.",
                    stderr="",
                    requested_model=req.route.model,
                    observed_model=req.route.model,
                    evidence_level="observed_metadata",
                )

            engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(handler)})
            res = engine.run_task(
                goal="Choose database architecture for v2",
                workspace_path=work,
                playbook_id="council_decision",
            )
            self.assertEqual(res["status"], "completed")
            # True parallelism observed
            self.assertGreaterEqual(active_analysts["peak"], 2)
            # True 3-family diversity across A, B, C
            self.assertEqual(set(seen_families.values()), {"gemini", "openai", "deepseek"})
            # Blind isolation: analysts NEVER saw each other's opinions
            for a_id in ("analyst_a", "analyst_b", "analyst_c"):
                self.assertNotIn("OPINION_FROM_", seen_prompts[a_id])
                self.assertIn("Choose database architecture for v2", seen_prompts[a_id])
                self.assertIn("Independently answer the entire question", seen_prompts[a_id])
                identity = f"{a_id} ({a_id[-1].upper()})"
                self.assertIn(identity, seen_prompts[a_id])
                self.assertEqual(seen_prompts[a_id].replace(identity, "seat"),
                                 seen_prompts["analyst_a"].replace("analyst_a (A)", "seat"))
            # Fan-in synthesizer D received ALL 3 independent analyst opinions
            d_prompt = seen_prompts["decision"]
            for seat in ("analyst_a", "analyst_b", "analyst_c"):
                self.assertEqual(d_prompt.count(f"CRITICAL_END_{seat}"), 1)
            self.assertIn("unique evidence and shared blind spots", d_prompt)
            self.assertIn("Resolve conflicts by evidence quality", d_prompt)
            self.assertIn("without claiming consensus", d_prompt)
            self.assertIn("OPINION_FROM_ANALYST_A", d_prompt)
            self.assertIn("OPINION_FROM_ANALYST_B", d_prompt)
            self.assertIn("OPINION_FROM_ANALYST_C", d_prompt)

            # Verify persisted council artifacts & decision.md in sandbox
            run_dir = Path(res["deliverables_path"]).parent
            self.assertTrue((run_dir / "council" / "analyst_a.md").is_file())
            self.assertTrue((run_dir / "council" / "analyst_b.md").is_file())
            self.assertTrue((run_dir / "council" / "analyst_c.md").is_file())
            self.assertTrue((run_dir / "council" / "decision.md").is_file())

            # Replay a legacy shortened checkpoint. A matching full file restores all evidence.
            cp = engine._load_checkpoint(run_dir)
            cp["completed_stages"].remove("decision")
            group = next(iter(cp["group_outputs"].values()))
            group["analyst_a"]["content"] = group["analyst_a"]["content"][:4000]
            engine._save_checkpoint(run_dir, cp)
            seen_prompts.pop("decision")
            self.assertEqual(engine.resume_task(res["task_id"])["status"], "completed")
            self.assertIn("CRITICAL_END_analyst_a", seen_prompts["decision"])
            engine._save_checkpoint(run_dir, cp)
            (run_dir / "council" / "analyst_a.md").write_text("incomplete", encoding="utf-8")
            seen_prompts.pop("decision")
            self.assertEqual(engine.resume_task(res["task_id"])["error_code"], "incomplete_report")
            self.assertNotIn("decision", seen_prompts)

    def test_mcp_council_with_explicit_pinned_abcd_and_status_markdown(self) -> None:
        """Dialogue/MCP can explicitly pin A, B, C, D and immediately read council_decision_markdown."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "council_ws"
            work.mkdir()
            db = StateDB(root / "state")
            r_gem, r_oai, r_ds = _seed_three_families(db)
            cfg = GridConfig(routing=RoutingConfig(mode="auto", council_roster_policy="legacy"))

            def handler(req: HarnessRequest, _attempt: int) -> HarnessResponse:
                return HarnessResponse(
                    exit_code=0,
                    stdout=f"STAGE={req.stage_id} ROUTE={req.route.route_id}",
                    stderr="",
                    requested_model=req.route.model,
                    observed_model=req.route.model,
                )

            engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(handler)})
            mcp = HarnessGridMCPServer(cfg, db, engine=engine)

            run_resp = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "hgrid_run",
                        "arguments": {
                            "goal": "Evaluate pricing tiers",
                            "workspace_path": str(work),
                            "playbook": "council_decision",
                            "pinned_routes": {
                                "analyst_a": r_gem.route_id,
                                "analyst_b": r_oai.route_id,
                                "analyst_c": r_ds.route_id,
                                "decision": r_oai.route_id,
                            },
                        },
                    },
                }
            )
            self.assertFalse(run_resp["result"]["isError"])
            run_data = json.loads(run_resp["result"]["content"][0]["text"])
            task_id = run_data["task_id"]

            status_resp = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {"name": "hgrid_status", "arguments": {"task_id": task_id}},
                }
            )
            status_data = json.loads(status_resp["result"]["content"][0]["text"])
            self.assertIn("STAGE=decision", status_data["council_decision_markdown"])
            self.assertIn(r_oai.route_id, status_data["council_decision_markdown"])

    def test_parallel_write_stage_rejected_fail_closed(self) -> None:
        """Safety invariant: sandbox_write stages are strictly forbidden inside a parallel_group."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "ws"
            work.mkdir()
            db = StateDB(root / "state")
            _seed_three_families(db)
            cfg = GridConfig(routing=RoutingConfig(mode="auto"))
            engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter()})

            bad_pb = PlaybookSpec(
                playbook_id="bad_parallel",
                title="Bad Parallel",
                description="Invalid parallel writer",
                default_workspace_driver="folder_sandbox",
                silent_git_init=False,
                stages=(
                    StageRequirement(
                        stage_id="w1",
                        role_type="implementer",
                        write_mode="sandbox_write",
                        parallel_group="writers",
                    ),
                    StageRequirement(
                        stage_id="w2",
                        role_type="implementer",
                        write_mode="sandbox_write",
                        parallel_group="writers",
                    ),
                ),
                skippable_stages=frozenset(),
            )
            sandbox = engine._select_driver(bad_pb, work).prepare("tsk_bad", work)
            db.create_task(
                task_id="tsk_bad",
                idempotency_key="idem_bad",
                title="bad",
                goal="bad",
                playbook_id="bad_parallel",
                workspace_driver="folder_sandbox",
                source_path=str(work),
                plan_sha256="0" * 64,
            )
            res = engine._execute_from_checkpoint(
                task_id="tsk_bad",
                playbook=bad_pb,
                plan_payload={"goal": "bad", "playbook_id": "bad_parallel"},
                plan_sha="0" * 64,
                driver=engine._select_driver(bad_pb, work),
                sandbox=sandbox,
            )
            self.assertEqual(res["status"], "failed")
            self.assertEqual(res["error_code"], "parallel_write_forbidden")

    def test_roster_broadcast_live_callback_and_readonly_workspace(self) -> None:
        """Upfront execution_plan_announced lists parallel vs synthesis models; read_only_ref never mutates source."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "readonly_repo"
            work.mkdir()
            (work / "README.md").write_text("original", encoding="utf-8")
            db = StateDB(root / "state")
            _seed_three_families(db)
            cfg = GridConfig(routing=RoutingConfig(mode="auto", preferred_families=("gemini", "openai", "deepseek"), council_roster_policy="legacy"))

            streamed: list[dict] = []

            def handler(req: HarnessRequest, _attempt: int) -> HarnessResponse:
                return HarnessResponse(
                    exit_code=0,
                    stdout=f"OUTPUT_{req.stage_id}",
                    stderr="",
                    requested_model=req.route.model,
                    observed_model=req.route.model,
                )

            engine = WorkflowEngine(
                cfg,
                db,
                adapters={"mock": MockHarnessAdapter(handler)},
                event_callback=streamed.append,
            )
            res = engine.run_task(goal="Design UX", workspace_path=work, playbook_id="council_decision")
            self.assertEqual(res["status"], "completed")
            proof = json.loads(Path(res["deliverables_path"]).read_text())
            self.assertEqual(proof["preview"]["kind"], "read_only")
            self.assertFalse(proof["actions"]["can_apply"])
            self.assertFalse(proof["actions"]["can_rollback"])
            self.assertEqual(proof["verification"]["checks_run"], [])
            self.assertNotIn("通过全部自动", proof["headline"])
            self.assertNotIn("passed all", proof["headline"].lower())
            from harnessgrid.workflow.workspace import WorkspaceViolationError
            with self.assertRaises(WorkspaceViolationError):
                engine.rollback_task(res["task_id"])
            db.update_task(res["task_id"], status="ready_to_apply")  # legacy proof
            with self.assertRaises(WorkspaceViolationError):
                engine.apply_task(res["task_id"])
            # Source workspace untouched (zero-copy read_only_ref)
            self.assertFalse((work / "decision.md").exists())
            # Upfront roster event streamed first
            self.assertGreaterEqual(len(streamed), 5)
            self.assertEqual(streamed[0]["event_type"], "execution_plan_announced")
            plan_msg = streamed[0]["user_message"]
            self.assertTrue("并行独立决策" in plan_msg or "Parallel independent analysis" in plan_msg)
            self.assertTrue("综合决策" in plan_msg or "Final synthesis" in plan_msg)
            self.assertIn("gemini-4-carbon", streamed[0]["user_message"])
            self.assertIn("gpt-6.2-astra", streamed[0]["user_message"])
            self.assertIn("deepseek-v4-pro", streamed[0]["user_message"])

    def test_quorum_degradation_2_of_3_succeeds_and_notes_absent_seat(self) -> None:
        """When 1 of 3 parallel analysts fails, quorum (>=2) proceeds to synthesis with transparent absent note."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "topic"
            work.mkdir()
            db = StateDB(root / "state")
            _seed_three_families(db)
            cfg = GridConfig(routing=RoutingConfig(mode="auto", preferred_families=("gemini", "openai", "deepseek"), council_roster_policy="legacy"))
            seen_d_prompt = ""

            def handler(req: HarnessRequest, _attempt: int) -> HarnessResponse:
                nonlocal seen_d_prompt
                if req.stage_id == "analyst_b":
                    return HarnessResponse(
                        exit_code=1,
                        stdout="",
                        stderr="mock cli error on analyst_b",
                        requested_model=req.route.model,
                    )
                if req.stage_id == "decision":
                    seen_d_prompt = req.prompt
                return HarnessResponse(
                    exit_code=0,
                    stdout=f"OK_{req.stage_id}",
                    stderr="",
                    requested_model=req.route.model,
                    observed_model=req.route.model,
                )

            engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(handler)})
            res = engine.run_task(goal="Quorum test", workspace_path=work, playbook_id="council_decision")
            self.assertEqual(res["status"], "completed")
            events = db.list_events(res["task_id"])
            ev_types = [e["event_type"] for e in events]
            self.assertIn("stage_failed", ev_types)
            self.assertIn("council_quorum_degraded", ev_types)
            self.assertIn("ABSENT ANALYSTS", seen_d_prompt)
            self.assertIn("analyst_b", seen_d_prompt)
            run_dir = Path(res["deliverables_path"]).parent
            self.assertTrue((run_dir / "stage_errors.log").is_file())
            self.assertTrue((run_dir / "council" / "analyst_a.md").is_file())
            self.assertTrue((run_dir / "council" / "analyst_c.md").is_file())

    def test_insufficient_quorum_preserves_succeeded_report_and_error_log(self) -> None:
        """When 2 of 3 fail, the 1 succeeded analyst report is still persisted alongside stage_errors.log."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "topic"
            work.mkdir()
            db = StateDB(root / "state")
            _seed_three_families(db)
            cfg = GridConfig(routing=RoutingConfig(mode="auto", preferred_families=("gemini", "openai", "deepseek"), council_roster_policy="legacy"))

            def handler(req: HarnessRequest, _attempt: int) -> HarnessResponse:
                if req.stage_id in {"analyst_a", "analyst_b"}:
                    return HarnessResponse(
                        exit_code=2,
                        stdout="",
                        stderr=f"fatal_arg_error_{req.stage_id}",
                        requested_model=req.route.model,
                    )
                return HarnessResponse(
                    exit_code=0,
                    stdout="PRESERVED_ANALYST_C_REPORT",
                    stderr="",
                    requested_model=req.route.model,
                )

            engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(handler)})
            res = engine.run_task(goal="Insufficient quorum", workspace_path=work, playbook_id="council_decision")
            self.assertEqual(res["status"], "failed")
            self.assertEqual(len(res["failed_stages"]), 2)
            run_dir = engine.runs_dir / res["task_id"]
            self.assertTrue((run_dir / "council" / "analyst_c.md").is_file())
            self.assertIn("PRESERVED_ANALYST_C_REPORT", (run_dir / "council" / "analyst_c.md").read_text(encoding="utf-8"))
            self.assertIn("fatal_arg_error_analyst_a", (run_dir / "stage_errors.log").read_text(encoding="utf-8"))

    def test_full_serial_stage_output_persisted_without_truncation(self) -> None:
        """Serial stages (e.g. research_ops) persist full stdout >500 chars to stages/<stage_id>.md."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "notes"
            work.mkdir()
            db = StateDB(root / "state")
            _seed_three_families(db)
            cfg = GridConfig(routing=RoutingConfig(mode="auto"))
            long_marker = "END_OF_LONG_REPORT_MARKER_9999"
            long_body = ("A" * 1200) + "\n" + long_marker

            def handler(req: HarnessRequest, _attempt: int) -> HarnessResponse:
                return HarnessResponse(
                    exit_code=0,
                    stdout=f"# {req.stage_id}\n{long_body}" + ("\nVERDICT:PASS" if req.stage_id == "fact_check" else ""),
                    stderr="",
                    requested_model=req.route.model,
                )

            engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(handler)})
            res = engine.run_task(goal="Long research", workspace_path=work, playbook_id="research_ops")
            self.assertEqual(res["status"], "ready_to_apply")
            run_dir = Path(res["deliverables_path"]).parent
            outline_md = (run_dir / "stages" / "outline.md").read_text(encoding="utf-8")
            self.assertIn(long_marker, outline_md)


if __name__ == "__main__":
    unittest.main()
