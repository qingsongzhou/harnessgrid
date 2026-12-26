"""M3 integration tests: dual-mode time-machine workspaces, 429 failover, test-failure repair loop,
unauthorized git commit fail-closed, waiting_quota resume, and checkpoint resume.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest

try:
    from _env import IsolatedEnvTestCase
except ImportError:
    from tests._env import IsolatedEnvTestCase
from datetime import datetime, timedelta, timezone
from pathlib import Path

from harnessgrid.config import GridConfig, RoutingConfig
from harnessgrid.workflow.workspace import WorkspaceViolationError
from harnessgrid.contracts import CostMode, HarnessRequest, HarnessResponse, ModelTier, RouteSpec
from harnessgrid.harnesses.mock import MockHarnessAdapter
from harnessgrid.router.state_db import StateDB
from harnessgrid.security import sha256_bytes
from harnessgrid.workflow.engine import WorkflowEngine


def _init_sample_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo_dir / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\n\nclass T(unittest.TestCase):\n"
        "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n\n"
        "if __name__ == '__main__':\n    unittest.main()\n",
        encoding="utf-8",
    )
    for cmd in (
        ["git", "init", "-b", "main"],
        ["git", "config", "user.name", "Test Author"],
        ["git", "config", "user.email", "test@harnessgrid.local"],
        ["git", "add", "-A"],
        ["git", "commit", "-m", "initial"],
    ):
        subprocess.run(cmd, cwd=str(repo_dir), check=True, capture_output=True)


def _seed_dual_family_routes(db: StateDB) -> tuple[RouteSpec, RouteSpec]:
    r_primary = RouteSpec(
        node="local",
        harness="mock",
        account_id="openai_sub",
        family="openai",
        model="gpt-6.2-astra",
        tier=ModelTier.FLAGSHIP,
        capabilities=("reasoning", "backend_code", "verification", "frontend_ui", "fast_edit"),
        cost_mode=CostMode.SUBSCRIPTION_QUOTA,
    )
    r_secondary = RouteSpec(
        node="local",
        harness="mock",
        account_id="gemini_sub",
        family="gemini",
        model="gemini-4-neon",
        tier=ModelTier.BALANCED,
        capabilities=("reasoning", "backend_code", "verification", "frontend_ui", "fast_edit"),
        cost_mode=CostMode.SUBSCRIPTION_QUOTA,
    )
    db.upsert_route(r_primary)
    db.upsert_route(r_secondary)
    return r_primary, r_secondary


class TestM3WorkflowAndWorkspaces(IsolatedEnvTestCase):
    def test_strict_without_check_rejects_before_spending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_sample_git_repo(repo)
            db = StateDB(root / "state")
            _seed_dual_family_routes(db)
            adapter = MockHarnessAdapter()
            engine = WorkflowEngine(GridConfig(), db, adapters={"mock": adapter})
            result = engine.run_task(goal="test", workspace_path=repo, playbook_id="code_strict")
            self.assertEqual(result["error_code"], "check_command_required")
            self.assertFalse(adapter.calls)
            with self.assertRaises(WorkspaceViolationError):
                engine.apply_task(result["task_id"])

    def test_failover_repair_cross_family_and_git_timemachine_apply_rollback(self) -> None:
        """AC-03 + AC-04 + AC-07: 429 failover -> buggy impl -> auto-repair -> cross-family verify -> apply & rollback."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_sample_git_repo(repo)
            orig_calc_sha = sha256_bytes((repo / "calc.py").read_bytes())

            db = StateDB(root / "state")
            r_primary, _ = _seed_dual_family_routes(db)
            cfg = GridConfig(
                routing=RoutingConfig(
                    mode="auto",
                    strategy="quality_first",
                    enforce_cross_family_review=True,
                    preferred_families=("openai", "gemini"),
                )
            )

            impl_writes = {"count": 0}

            def handler(req: HarnessRequest, _attempt: int) -> HarnessResponse:
                if req.stage_id == "implement":
                    # First attempt on primary hits 429 -> must fail over to secondary!
                    if req.route.route_id == r_primary.route_id:
                        return HarnessResponse(
                            exit_code=1,
                            stdout="",
                            stderr="HTTP 429 RESOURCE_EXHAUSTED",
                            requested_model=req.route.model,
                        )
                    impl_writes["count"] += 1
                    if impl_writes["count"] == 1:
                        # First edit still buggy -> deterministic test fails -> REPAIR_STAGE!
                        (req.cwd / "calc.py").write_text("def add(a, b):\n    return a * b\n", encoding="utf-8")
                    else:
                        # Second edit (repair round) fixes bug!
                        (req.cwd / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
                        (req.cwd / "CHANGELOG.txt").write_text("Fixed add()\n", encoding="utf-8")
                    return HarnessResponse(
                        exit_code=0,
                        stdout="IMPLEMENTED",
                        stderr="",
                        requested_model=req.route.model,
                        observed_model=req.route.model,
                        evidence_level="observed_metadata",
                    )
                return HarnessResponse(
                    exit_code=0,
                    stdout="VERDICT:PASS",
                    stderr="",
                    requested_model=req.route.model,
                    observed_model=req.route.model,
                    evidence_level="observed_metadata",
                )

            mock = MockHarnessAdapter(handler)
            engine = WorkflowEngine(cfg, db, adapters={"mock": mock})
            res = engine.run_task(
                goal="Fix add() in calc.py",
                workspace_path=repo,
                playbook_id="code_strict",
                design_context="Use a + b in calc.add()",
                check_command=[sys.executable, "-m", "unittest", "test_calc.py"],
            )
            self.assertEqual(res["status"], "ready_to_apply")
            self.assertEqual(impl_writes["count"], 2)  # 1 buggy + 1 repair round

            # Source repo must remain completely untouched before apply!
            self.assertEqual(sha256_bytes((repo / "calc.py").read_bytes()), orig_calc_sha)
            self.assertFalse((repo / "CHANGELOG.txt").exists())

            deliverables = json.loads(Path(res["deliverables_path"]).read_text(encoding="utf-8"))
            self.assertEqual(deliverables["verification"]["verdict"], "PASS")
            self.assertEqual(len(deliverables["verification"]["failovers"]), 1)
            self.assertEqual(deliverables["verification"]["failovers"][0]["reason"], "rate_limit_429")
            # Design was skipped because frozen design_context was supplied!
            stages_run = [r["stage"] for r in deliverables["verification"]["routes_used"]]
            self.assertNotIn("design", stages_run)

            # Time-machine apply & rollback
            patch_target = Path(res["deliverables_path"]).parent / "worktree" / "calc.py"
            approved = patch_target.read_bytes()
            patch_target.write_text("unreviewed")
            with self.assertRaisesRegex(WorkspaceViolationError, "patch has changed"):
                engine.apply_task(res["task_id"])
            patch_target.write_bytes(approved)
            engine.apply_task(res["task_id"])
            self.assertIn("return a + b", (repo / "calc.py").read_text(encoding="utf-8"))
            self.assertTrue((repo / "CHANGELOG.txt").exists())

            (repo / "other.txt").write_text("keep")
            (repo / "calc.py").write_text("my changes")
            with self.assertRaisesRegex(WorkspaceViolationError, "source changes"):
                engine.rollback_task(res["task_id"])
            self.assertEqual((repo / "calc.py").read_text(), "my changes")
            (repo / "calc.py").write_bytes(approved)
            engine.rollback_task(res["task_id"])
            self.assertEqual((repo / "other.txt").read_text(), "keep")
            self.assertEqual(sha256_bytes((repo / "calc.py").read_bytes()), orig_calc_sha)
            self.assertFalse((repo / "CHANGELOG.txt").exists())

    def test_no_delivery_on_missing_pass_or_partial_write_before_limit(self) -> None:
        for reason in ("reviewer_rejected", "partial_write", "timeout"):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = root / "repo"
                _init_sample_git_repo(repo)
                db = StateDB(root / "state")
                _seed_dual_family_routes(db)
                writes = []

                def handler(req, _attempt):
                    if req.stage_id == "implement":
                        self.assertIn("design handoff", req.prompt)
                        writes.append(req.route.route_id)
                        (req.cwd / "draft").write_text("partial")
                        if reason == "timeout":
                            return HarnessResponse(exit_code=124, stdout="", stderr="execution timed out",
                                                   requested_model=req.route.model)
                        if reason == "partial_write":
                            return HarnessResponse(exit_code=1, stdout="", stderr="HTTP 429 rate limit",
                                                   requested_model=req.route.model)
                    return HarnessResponse(exit_code=0, stdout="design handoff" if req.stage_id == "design" else "",
                                           stderr="", requested_model=req.route.model)

                engine = WorkflowEngine(GridConfig(), db, adapters={"mock": MockHarnessAdapter(handler)})
                result = engine.run_task(goal="test", workspace_path=repo, playbook_id="code_strict",
                                         check_command=[sys.executable, "-B", "-c", "import calc; assert callable(calc.add)"])
                self.assertEqual(result["error_code"], "partial_write" if reason == "timeout" else reason)
                if reason == "timeout":
                    events = db.list_events(result["task_id"])
                    self.assertTrue(any(e["event_type"] == "stage_timeout" for e in events))
                    self.assertIn("1800", events[-1]["user_message"])
                self.assertEqual(len(writes), 1)
                with self.assertRaises(WorkspaceViolationError):
                    engine.apply_task(result["task_id"])
                self.assertFalse((repo / "draft").exists())

    def test_unauthorized_git_commit_triggers_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_sample_git_repo(repo)
            db = StateDB(root / "state")
            _seed_dual_family_routes(db)
            cfg = GridConfig(routing=RoutingConfig(mode="auto"))

            def rogue_handler(req: HarnessRequest, _attempt: int) -> HarnessResponse:
                if req.stage_id == "implement":
                    (req.cwd / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
                    subprocess.run(["git", "add", "-A"], cwd=str(req.cwd), check=True, capture_output=True)
                    subprocess.run(["git", "commit", "-m", "rogue commit"], cwd=str(req.cwd), check=True, capture_output=True)
                return HarnessResponse(exit_code=0, stdout="OK", stderr="", requested_model=req.route.model)

            engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(rogue_handler)})
            res = engine.run_task(
                goal="Rogue commit test",
                check_command=[sys.executable, "-m", "unittest"],
                workspace_path=repo,
                playbook_id="code_strict",
                design_context="Frozen",
            )
            self.assertEqual(res["status"], "failed")
            self.assertEqual(res["error_code"], "unauthorized_git_commit")

    def test_folder_sandbox_research_ops_apply_and_rollback(self) -> None:
        """AC-07: Non-Git folder sandbox for research_ops playbook with 100% exact rollback."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            notes_dir = root / "ops_folder"
            notes_dir.mkdir()
            (notes_dir / "brief.md").write_text("# Original Brief\n", encoding="utf-8")
            orig_sha = sha256_bytes((notes_dir / "brief.md").read_bytes())

            db = StateDB(root / "state")
            _seed_dual_family_routes(db)
            cfg = GridConfig(routing=RoutingConfig(mode="auto"))

            def ops_handler(req: HarnessRequest, _attempt: int) -> HarnessResponse:
                if req.stage_id == "draft":
                    (req.cwd / "campaign_draft.md").write_text("# Draft Post\nHello world\n", encoding="utf-8")
                return HarnessResponse(exit_code=0, stdout="VERDICT:PASS", stderr="", requested_model=req.route.model)

            engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(ops_handler)})
            res = engine.run_task(
                goal="Draft weekly campaign copy",
                workspace_path=notes_dir,
                playbook_id="research_ops",
            )
            self.assertEqual(res["status"], "ready_to_apply")
            self.assertFalse((notes_dir / "campaign_draft.md").exists())

            engine.apply_task(res["task_id"])
            self.assertTrue((notes_dir / "campaign_draft.md").exists())
            (notes_dir / "later.md").write_text("later")
            with self.assertRaisesRegex(WorkspaceViolationError, "source changes"):
                engine.rollback_task(res["task_id"])
            self.assertEqual((notes_dir / "later.md").read_text(), "later")
            (notes_dir / "later.md").unlink()

            engine.rollback_task(res["task_id"])
            self.assertFalse((notes_dir / "campaign_draft.md").exists())
            self.assertEqual(sha256_bytes((notes_dir / "brief.md").read_bytes()), orig_sha)

    def test_waiting_quota_and_checkpoint_resume_skip_completed_stages(self) -> None:
        """AC-05 + Checkpoint resume: all routes in cooldown -> waiting_quota -> wakeup resumes without re-running done stages."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            notes_dir = root / "work"
            notes_dir.mkdir()
            db = StateDB(root / "state")
            r1, r2 = _seed_dual_family_routes(db)
            cfg = GridConfig(routing=RoutingConfig(mode="auto", on_all_routes_exhausted="wait_reset"))

            call_stages: list[str] = []

            def handler(req: HarnessRequest, _attempt: int) -> HarnessResponse:
                call_stages.append(req.stage_id)
                if req.stage_id == "draft":
                    (req.cwd / "out.md").write_text("Done\n", encoding="utf-8")
                return HarnessResponse(exit_code=0, stdout="VERDICT:PASS", stderr="", requested_model=req.route.model)

            engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(handler)})
            # Stop right after outline to simulate crash/interruption, then put all routes in cooldown
            mid = engine.run_task(
                goal="Test checkpoint and waiting quota",
                workspace_path=notes_dir,
                playbook_id="research_ops",
                stop_after_stage="outline",
            )
            self.assertEqual(mid["status"], "running")
            self.assertEqual(call_stages, ["outline"])

            # Put both routes into cooldown with an already-past reset timestamp so wakeup triggers immediately
            past_reset = (datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat(timespec="seconds")
            future_reset = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(timespec="seconds")
            db.set_cooldown(f"route:{r1.route_id}", failure_class="rate_limit_429", reason="429", reset_at=future_reset)
            db.set_cooldown(f"route:{r2.route_id}", failure_class="rate_limit_429", reason="429", reset_at=future_reset)

            paused = engine.resume_task(mid["task_id"])
            self.assertEqual(paused["status"], "waiting_quota")

            # Simulate reset time passed & cooldown cleared
            db.clear_cooldown(f"route:{r1.route_id}")
            db.clear_cooldown(f"route:{r2.route_id}")
            db.update_task(mid["task_id"], next_wakeup_at=past_reset)

            resumed_list = engine.resume_due_tasks()
            self.assertEqual(len(resumed_list), 1)
            self.assertEqual(resumed_list[0]["status"], "ready_to_apply")
            # `outline` MUST NOT have been re-executed!
            self.assertEqual(call_stages, ["outline", "draft", "fact_check"])


if __name__ == "__main__":
    unittest.main()
