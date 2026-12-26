"""Four-signal autonomous capability-based route selector."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Sequence

from ..config import AccountConfig, GridConfig
from ..contracts import CostMode, ModelTier, QuotaTier, RouteSpec, StageRequirement
from .state_db import StateDB


@dataclass(frozen=True)
class RankedRoute:
    route: RouteSpec
    score: float
    breakdown: Mapping[str, float]
    single_family_fallback: bool = False


class SmartSelector:
    """Ranks candidate routes using capability coverage, strategy, cross-family diversity,
    family preference, and Laplace-smoothed local historical pass rate.
    """

    def __init__(self, config: GridConfig, state_db: StateDB) -> None:
        self.config = config
        self.state_db = state_db

    def _is_eligible(self, route: RouteSpec, *, now_dt: datetime | None = None) -> tuple[bool, str | None]:
        if not route.usable:
            return False, "route_unusable"
        if self.state_db.get_active_cooldown(f"route:{route.route_id}", now_dt=now_dt):
            return False, "route_cooldown"
        if self.state_db.get_active_cooldown(f"account:{route.account_id}", now_dt=now_dt):
            return False, "account_cooldown"

        acc: AccountConfig | None = self.config.accounts.get(route.account_id)
        if acc is not None:
            if not acc.enabled:
                return False, "account_disabled"
            if route.cost_mode == CostMode.METERED_API and acc.daily_budget is not None:
                reserve = acc.attempt_reserve if acc.attempt_reserve is not None else 0.0
                summary = self.state_db.get_daily_spend_summary(acc.account_id)
                if summary["committed"] + reserve > acc.daily_budget + 1e-9:
                    return False, "daily_budget_exhausted"
        return True, None

    @staticmethod
    def _score_capability(route: RouteSpec, stage: StageRequirement) -> float:
        if not stage.required_capabilities:
            return 1.0
        route_caps = set(route.capabilities)
        matched = sum(1 for cap in stage.required_capabilities if cap in route_caps)
        return matched / len(stage.required_capabilities)

    @staticmethod
    def _score_strategy(route: RouteSpec, stage: StageRequirement, strategy: str) -> float:
        if strategy == "quota_saver":
            if route.cost_mode == CostMode.SUBSCRIPTION_QUOTA:
                return 1.0
            if route.tier == ModelTier.ECONOMY_FAST:
                return 0.6
            return 0.2
        if strategy == "quality_first":
            return {ModelTier.FLAGSHIP: 1.0, ModelTier.BALANCED: 0.6, ModelTier.ECONOMY_FAST: 0.2}[route.tier]
        if strategy == "speed_first":
            return {ModelTier.ECONOMY_FAST: 1.0, ModelTier.BALANCED: 0.7, ModelTier.FLAGSHIP: 0.3}[route.tier]
        # balanced
        if stage.role_type in {"architect", "verifier"}:
            return {ModelTier.FLAGSHIP: 1.0, ModelTier.BALANCED: 0.85, ModelTier.ECONOMY_FAST: 0.45}[route.tier]
        if route.cost_mode == CostMode.SUBSCRIPTION_QUOTA:
            return 0.9
        return {ModelTier.ECONOMY_FAST: 0.95, ModelTier.BALANCED: 0.8, ModelTier.FLAGSHIP: 0.5}[route.tier]

    def _score_preference(self, route: RouteSpec) -> float:
        prefs = self.config.routing.preferred_families
        if not prefs:
            return 0.5
        if route.family in prefs:
            idx = prefs.index(route.family)
            return max(0.2, 1.0 - (idx * 0.2))
        return 0.0

    def _score_role_chain(self, route: RouteSpec, stage: StageRequirement) -> float:
        chains = self.config.routing.role_chains
        if not chains:
            return 0.0
        chain = chains.get(stage.stage_id) or chains.get(stage.role_type) or ()
        if route.route_id in chain:
            idx = chain.index(route.route_id)
            return round(max(0.5, 3.0 - idx * 0.5), 2)
        return 0.0

    @staticmethod
    def _score_quota_affinity(
        route: RouteSpec,
        stage: StageRequirement,
        strategy: str,
        *,
        has_non_scarce_diverse: bool,
    ) -> float:
        """Protect scarce sub-allocated subscription models (e.g. Claude inside Google AI Pro)
        on routine implementation/UI steps while exempting them for high-leverage cross-family
        verification or heterogeneous council review when no abundant alternative exists.
        """
        if route.cost_mode != CostMode.SUBSCRIPTION_QUOTA or strategy == "quality_first":
            return 0.0
        q = route.quota_tier
        if q == QuotaTier.STANDARD:
            return 0.0
        if q == QuotaTier.ABUNDANT:
            if stage.role_type == "implementer" or stage.write_mode == "sandbox_write":
                return 6.0
            return 4.0
        # QuotaTier.SCARCE
        needs_diversity = bool(stage.exclude_families) and (
            stage.role_type in {"verifier", "reviewer"} or stage.diversify_within_group
        )
        if needs_diversity and route.family not in set(stage.exclude_families) and not has_non_scarce_diverse:
            # High-leverage exemption: use scarce cross-family model when it is the only diverse choice
            return 0.0
        if stage.role_type == "implementer" or stage.write_mode == "sandbox_write":
            return -16.0
        if "frontend_ui" in stage.required_capabilities and "architecture" not in stage.required_capabilities:
            return -12.0
        return -8.0

    def rank_routes(
        self,
        stage: StageRequirement,
        candidates: Sequence[RouteSpec] | None = None,
        *,
        task_category: str = "general",
        strategy_override: str | None = None,
        now_dt: datetime | None = None,
    ) -> list[RankedRoute]:
        pool = list(candidates) if candidates is not None else self.state_db.list_routes(only_usable=True)

        if stage.confirmed_route_ids is not None:
            by_id = {route.route_id: route for route in pool}
            return [
                RankedRoute(by_id[route_id], 100.0, {"confirmed": 1.0})
                for route_id in stage.confirmed_route_ids
                if route_id in by_id
                and by_id[route_id].cost_mode == CostMode.SUBSCRIPTION_QUOTA
                and self._is_eligible(by_id[route_id], now_dt=now_dt)[0]
            ]

        # Pinned mode: exact route match only
        if stage.pinned_route_id:
            pinned = [r for r in pool if r.route_id == stage.pinned_route_id]
            eligible_pinned: list[RankedRoute] = []
            for r in pinned:
                ok, _ = self._is_eligible(r, now_dt=now_dt)
                if ok:
                    eligible_pinned.append(RankedRoute(route=r, score=100.0, breakdown={"pinned": 100.0}))
            return eligible_pinned

        eligible: list[RouteSpec] = []
        for r in pool:
            ok, _ = self._is_eligible(r, now_dt=now_dt)
            if ok:
                eligible.append(r)

        if not eligible:
            return []

        strategy = strategy_override or self.config.routing.strategy
        enforce_div = bool(stage.exclude_families) and (
            stage.diversify_within_group
            or (
                self.config.routing.enforce_cross_family_review
                and stage.role_type in {"verifier", "reviewer"}
            )
        )
        excluded_set = set(stage.exclude_families)
        has_diverse_candidate = any(r.family not in excluded_set for r in eligible)
        has_non_scarce_diverse = any(
            r.family not in excluded_set
            and r.cost_mode == CostMode.SUBSCRIPTION_QUOTA
            and r.quota_tier != QuotaTier.SCARCE
            for r in eligible
        )
        prefer_sub = self.config.routing.prefer_subscription_over_metered
        avoid_accs = set(stage.avoid_accounts)
        has_alt_account = False
        if avoid_accs:
            has_sub = any(r.cost_mode == CostMode.SUBSCRIPTION_QUOTA for r in eligible)
            if prefer_sub and has_sub:
                has_alt_account = any(
                    r.cost_mode == CostMode.SUBSCRIPTION_QUOTA and r.account_id not in avoid_accs
                    for r in eligible
                )
            else:
                has_alt_account = any(r.account_id not in avoid_accs for r in eligible)

        ranked: list[RankedRoute] = []
        for r in eligible:
            s_cap = self._score_capability(r, stage)
            s_strat = self._score_strategy(r, stage, strategy)
            s_pref = self._score_preference(r)
            s_hist = self.state_db.get_smoothed_win_rate(r.route_id, task_category=task_category)

            single_family_fallback = False
            if enforce_div:
                if r.family not in excluded_set:
                    s_div = 1.0
                else:
                    s_div = 0.0
                    if not has_diverse_candidate:
                        single_family_fallback = True
            else:
                s_div = 1.0

            account_spread = -6.0 if (has_alt_account and r.account_id in avoid_accs) else 0.0
            quota_affinity = self._score_quota_affinity(
                r, stage, strategy, has_non_scarce_diverse=has_non_scarce_diverse
            )
            role_chain_bonus = self._score_role_chain(r, stage)

            total = (
                40.0 * s_cap
                + 25.0 * s_strat
                + 20.0 * s_div
                + 10.0 * s_pref
                + 5.0 * s_hist
                + account_spread
                + quota_affinity
                + role_chain_bonus
            )
            ranked.append(
                RankedRoute(
                    route=r,
                    score=round(total, 4),
                    breakdown={
                        "capability": round(40.0 * s_cap, 2),
                        "strategy": round(25.0 * s_strat, 2),
                        "diversity": round(20.0 * s_div, 2),
                        "preference": round(10.0 * s_pref, 2),
                        "history": round(5.0 * s_hist, 2),
                        "account_spread": account_spread,
                        "quota_affinity": quota_affinity,
                        "role_chain": role_chain_bonus,
                    },
                    single_family_fallback=single_family_fallback,
                )
            )

        # Hard guarantees:
        # 1. When cross-family verification is active and diverse routes exist, diverse families outrank same-family.
        # 2. When prefer_subscription_over_metered is enabled, healthy subscription plans strictly outrank metered APIs
        #    so zero-marginal-cost subscriptions are exhausted before paid per-token APIs step in as backup.
        ranked.sort(
            key=lambda item: (
                1 if (enforce_div and has_diverse_candidate and item.route.family not in excluded_set) else 0,
                1 if (prefer_sub and item.route.cost_mode == CostMode.SUBSCRIPTION_QUOTA) else 0,
                item.score,
                item.route.route_id,
            ),
            reverse=True,
        )
        return ranked
