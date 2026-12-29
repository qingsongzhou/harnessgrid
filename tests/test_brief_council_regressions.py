"""Subscription-only council regression cases. These tests never call a provider."""

import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from harnessgrid.config import GridConfig
from harnessgrid.contracts import CostMode, QuotaTier, RouteSpec
from harnessgrid.control import decision_summary
from harnessgrid.router.classifier import classify_failure
from harnessgrid.router.council_scheduler import _independent_backups
from harnessgrid.router.discovery import evaluate_quota_snapshot
from harnessgrid.router.selector import RankedRoute, SmartSelector, shared_pool_states
from harnessgrid.router.state_db import StateDB
from harnessgrid.workflow.engine import WorkflowEngine


class TestCouncilQuota(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.db = StateDB(root.name)
        self.engine = WorkflowEngine(GridConfig(), self.db, runs_dir=Path(root.name) / "runs")
        self.now = datetime.now(timezone.utc)
        self.end = (self.now + timedelta(hours=3)).isoformat()
        self.route = RouteSpec("local", "fake", "sub", "one", "primary",
                               cost_mode=CostMode.SUBSCRIPTION_QUOTA, quota_pool_id="sub:pool",
                               quota_reset_at=self.end, remaining_fraction=.005, quota_freshness="fresh")
        self.db.upsert_route(self.route)

    def test_low_pool_excludes_siblings_and_expires_at_reset(self):
        selector = SmartSelector(GridConfig(), self.db)
        sibling = replace(self.route, model="sibling", remaining_fraction=.7)
        for left in (.005, .01):
            pool = shared_pool_states([sibling, replace(self.route, remaining_fraction=left)], {})
            self.assertEqual(selector._is_eligible(sibling, pool_states=pool, cooldowns={}),
                             (False, "quota_critical"))
        self.assertTrue(selector._is_eligible(replace(sibling, remaining_fraction=.011),
                                             pool_states={}, cooldowns={})[0])
        args = dict(quota_pool_id="sub:pool", static_tier=QuotaTier.STANDARD, static_source="static_rule",
                    cost_mode=CostMode.SUBSCRIPTION_QUOTA, prior_pool_state={
                        "observed_at": (self.now - timedelta(hours=1)).isoformat(),
                        "reset_at": self.end, "remaining_fraction": .005})
        stale = evaluate_quota_snapshot(**args, now_dt=self.now)
        self.assertEqual((stale.remaining_fraction, stale.reset_at), (.005, self.end))
        self.assertIsNone(evaluate_quota_snapshot(**args, now_dt=self.now + timedelta(hours=4)).remaining_fraction)

    def test_fallback_uses_independent_pools_before_same_pool(self):
        def ranked(model, pool, family):
            return RankedRoute(replace(self.route, model=model, quota_pool_id=pool,
                                       family=family, remaining_fraction=.7), 1, {})

        candidates = [ranked("same", "sub:pool", "one"), ranked("related", "second", "one"),
                      ranked("other", "second", "two"), ranked("third", "third", "three")]
        result = _independent_backups(self.route, candidates)
        self.assertEqual([item.route.model for item in result], ["other", "third", "related", "same"])

    def test_credit_exhaustion_uses_window_and_ignores_unrelated_cooldown(self):
        failure = classify_failure(exit_code=1, stderr=(
            "Your AI credits balance is too low to continue.\nRESOURCE_EXHAUSTED (code 429)"))
        self.assertEqual(failure.code, "quota_exhausted")
        self.db.set_cooldown("account:unrelated", failure_class="rate_limit_429",
                             reason="other", reset_at=(self.now + timedelta(minutes=1)).isoformat())
        self.engine._record_cooldown(self.route, failure)
        self.assertTrue(self.db.get_quota_pool_state("sub:pool")["exhausted"])
        self.assertEqual(self.engine._earliest_cooldown_reset([self.route.route_id]),
                         (self.end, "quota_exhausted"))

    def test_429_temporary_and_no_estimated_reset_for_unknown_hard_limit(self):
        temporary = classify_failure(exit_code=1, stderr="HTTP 429: too many requests")
        self.assertEqual(temporary.code, "rate_limit_429")
        route = replace(self.route, quota_reset_at=None, remaining_fraction=.7)
        self.db.upsert_route(route)
        self.engine._record_cooldown(route, temporary)
        end, reason = self.engine._earliest_cooldown_reset([route.route_id])
        self.assertEqual(reason, "rate_limit_429")
        self.assertLess(datetime.fromisoformat(end), self.now + timedelta(minutes=6))
        hard = classify_failure(exit_code=1, stderr="429 usage limit reached")
        self.engine._record_cooldown(route, hard)
        self.assertEqual(self.engine._earliest_cooldown_reset([route.route_id]), (None, "quota_exhausted"))

    def test_explicit_reset_wins_over_previously_recorded_window(self):
        reset = (self.now + timedelta(hours=4)).isoformat()
        failure = classify_failure(exit_code=1, stderr='{"error":"quota_exhausted","reset_time":"' + reset + '"}')
        self.engine._record_cooldown(self.route, failure)
        self.assertEqual(self.engine._earliest_cooldown_reset([self.route.route_id]),
                         (reset, "quota_exhausted"))


class TestDecisionPresentation(unittest.TestCase):
    def test_unabridged_delivery_with_inline_markdown(self):
        answer = "1. **首句**。\n2. " + "完整内容" * 420 + "。\n3. `code`。"
        for heading in ("核心结论", "最终交付", "Conclusion"):
            report = "OUTCOME: SYNTHESIZE\n## " + heading + "\n" + answer + "\n## 依据\n后续说明"
            self.assertEqual(decision_summary(report, 65536, formatted=True), answer)
