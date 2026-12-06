"""Tests for v0.1.1 parallel council_decision mode (A/B/C independent fan-out -> D synthesis fan-in)."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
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


class TestCouncilDecision(unittest.TestCase):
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
                        stdout=f"OPINION_FROM_{req.stage_id.upper()}_BY_{req.route.family.upper()}: recommend option X",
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
            self.assertEqual(res["status"], "ready_to_apply")
            # True parallelism observed
            self.assertGreaterEqual(active_analysts["peak"], 2)
            # True 3-family diversity across A, B, C
            self.assertEqual(set(seen_families.values()), {"gemini", "openai", "deepseek"})
            # Blind isolation: analysts NEVER saw each other's opinions
            for a_id in ("analyst_a", "analyst_b", "analyst_c"):
                self.assertNotIn("OPINION_FROM_", seen_prompts[a_id])
            # Fan-in synthesizer D received ALL 3 independent analyst opinions
            d_prompt = seen_prompts["decision"]
            self.assertIn("OPINION_FROM_ANALYST_A", d_prompt)
            self.assertIn("OPINION_FROM_ANALYST_B", d_prompt)
            self.assertIn("OPINION_FROM_ANALYST_C", d_prompt)

            # Verify persisted council artifacts & decision.md in sandbox
            run_dir = Path(res["deliverables_path"]).parent
            self.assertTrue((run_dir / "council" / "analyst_a.md").is_file())
            self.assertTrue((run_dir / "council" / "analyst_b.md").is_file())
            self.assertTrue((run_dir / "council" / "analyst_c.md").is_file())
            self.assertTrue((run_dir / "council" / "decision.md").is_file())

    def test_mcp_council_with_explicit_pinned_abcd_and_status_markdown(self) -> None:
        """Dialogue/MCP can explicitly pin A, B, C, D and immediately read council_decision_markdown."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "council_ws"
            work.mkdir()
            db = StateDB(root / "state")
            r_gem, r_oai, r_ds = _seed_three_families(db)
            cfg = GridConfig(routing=RoutingConfig(mode="auto"))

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


if __name__ == "__main__":
    unittest.main()
