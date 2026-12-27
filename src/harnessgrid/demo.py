"""60-second zero-API-key interactive demonstration (`hgrid demo`)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

from .config import GridConfig, RoutingConfig
from .contracts import CostMode, HarnessRequest, HarnessResponse, ModelTier, RouteSpec
from .harnesses.mock import MockHarnessAdapter
from .router.state_db import StateDB
from .workflow.engine import WorkflowEngine


def run_zero_key_demo(*, council: bool = False) -> dict[str, Any]:
    """Run an end-to-end local failover + auto-repair + cross-family verification demo with zero API keys."""
    with tempfile.TemporaryDirectory(prefix="hgrid-demo-") as tmp:
        root = Path(tmp)
        repo = root / "sample-app"
        repo.mkdir()
        (repo / "pricing.py").write_text(
            "def apply_discount(price: float, pct: float) -> float:\n"
            "    # Bug: adds discount instead of subtracting\n"
            "    return round(price * (1.0 + pct), 2)\n",
            encoding="utf-8",
        )
        (repo / "test_pricing.py").write_text(
            "import unittest\n"
            "from pricing import apply_discount\n\n"
            "class TestPricing(unittest.TestCase):\n"
            "    def test_ten_percent_off(self):\n"
            "        self.assertEqual(apply_discount(100.0, 0.10), 90.0)\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n",
            encoding="utf-8",
        )
        for cmd in (
            ["git", "init", "-b", "main"],
            ["git", "config", "user.name", "Demo User"],
            ["git", "config", "user.email", "demo@harnessgrid.local"],
            ["git", "add", "-A"],
            ["git", "commit", "-m", "initial buggy pricing"],
        ):
            subprocess.run(cmd, cwd=str(repo), check=True, capture_output=True)

        db = StateDB(root / "state")
        r_primary = RouteSpec(
            node="local",
            harness="mock",
            account_id="demo_openai_sub",
            family="openai",
            model="demo-primary",
            tier=ModelTier.FLAGSHIP,
            capabilities=("reasoning", "backend_code", "verification"),
            cost_mode=CostMode.SUBSCRIPTION_QUOTA,
        )
        r_secondary = RouteSpec(
            node="local",
            harness="mock",
            account_id="demo_gemini_sub",
            family="gemini",
            model="demo-builder",
            tier=ModelTier.BALANCED,
            capabilities=("reasoning", "backend_code", "verification", "frontend_ui"),
            cost_mode=CostMode.SUBSCRIPTION_QUOTA,
        )
        db.upsert_route(r_primary)
        db.upsert_route(r_secondary)
        standby = replace(r_primary, account_id="demo_standby", model="demo-standby")
        reviewer = replace(r_primary, account_id="demo_review", model="demo-reviewer", family="review")
        db.upsert_route(standby)
        db.upsert_route(reviewer)

        cfg = GridConfig(
            routing=RoutingConfig(
                mode="auto",
                strategy="quality_first",
                enforce_cross_family_review=True,
                preferred_families=("openai", "gemini"),
                council_roster_policy="legacy",
            )
        )
        impl_attempts = {"n": 0}

        def demo_handler(req: HarnessRequest, _attempt: int) -> HarnessResponse:
            if council:
                output = {
                    "analyst_a": "Publish a preview for users with two subscriptions.",
                    "analyst_b": "Wait for a clean install and a history audit before publication.",
                    "analyst_c": " ",
                    "decision": "Wait for installation and history checks. Two reviews available. UX review missing.",
                }[req.stage_id]
                return HarnessResponse(exit_code=0, stdout=output, stderr="", requested_model=req.route.model)
            if req.stage_id == "design":
                return HarnessResponse(exit_code=0, stdout="Multiply by (1 - pct).", stderr="",
                                       requested_model=req.route.model)
            if req.stage_id == "implement":
                if "Multiply by (1 - pct)." not in req.prompt:
                    raise RuntimeError("Design did not reach the implementation stage")
                if req.route.route_id in (r_primary.route_id, standby.route_id):
                    return HarnessResponse(
                        exit_code=1,
                        stdout="",
                        stderr="HTTP 429 RESOURCE_EXHAUSTED (simulated primary quota wall)",
                        requested_model=req.route.model,
                    )
                impl_attempts["n"] += 1
                if impl_attempts["n"] == 1:
                    (req.cwd / "pricing.py").write_text(
                        "def apply_discount(price: float, pct: float) -> float:\n"
                        "    return round(price - pct, 2)\n",
                        encoding="utf-8",
                    )
                else:
                    (req.cwd / "pricing.py").write_text(
                        "def apply_discount(price: float, pct: float) -> float:\n"
                        "    return round(price * (1.0 - pct), 2)\n",
                        encoding="utf-8",
                    )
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

        engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(demo_handler)})
        if council:
            result = engine.run_task(
                goal="Assess readiness for an open source release",
                workspace_path=repo, playbook_id="council_decision",
                confirmed_routes={seat: [route.route_id] for seat, route in zip(
                    ("analyst_a", "analyst_b", "analyst_c", "decision"),
                    (r_primary, r_secondary, standby, reviewer), strict=True)},
            )
            reports = engine.runs_dir / result["task_id"] / "council"
            count = len(list(reports.glob("analyst_*.md")))
            return {"ok": count == 2 and result["status"] == "ready_to_apply",
                    "simulated": True, "valid_reviews": count, "total_reviews": 3,
                    "decision": (reports / "decision.md").read_text().strip()}
        original = (repo / "pricing.py").read_bytes()
        result = engine.run_task(
            goal="Fix apply_discount() bug and pass unit tests",
            workspace_path=repo,
            playbook_id="code_strict",
            confirmed_routes={
                "design": [r_primary.route_id],
                "implement": [r_primary.route_id, standby.route_id, r_secondary.route_id],
                "verify": [reviewer.route_id],
            },
            check_command=[sys.executable, "-m", "unittest", "test_pricing.py"],
        )
        events = db.list_events(result["task_id"])
        deliverables = json.loads(Path(result["deliverables_path"]).read_text(encoding="utf-8"))
        proof_text = Path(result["proof_path"]).read_text(encoding="utf-8")
        if (repo / "pricing.py").read_bytes() != original:
            raise RuntimeError("Source changed before approval")
        engine.apply_task(result["task_id"])
        applied = (repo / "pricing.py").read_bytes() != original
        engine.rollback_task(result["task_id"])
        restored = (repo / "pricing.py").read_bytes() == original

        return {
            "ok": result["status"] == "ready_to_apply" and applied and restored,
            "simulated": True,
            "rollback_verified": restored,
            "task_id": result["task_id"],
            "status": result["status"],
            "events": [
                {"seq": e["seq"], "type": e["event_type"], "message": e["user_message"]}
                for e in events
            ],
            "deliverables": deliverables,
            "proof_preview": proof_text.splitlines()[:20],
        }
