"""Hard-filter-first, fixed-weight deterministic capability route selector (selector.v2).

Pipeline:
1. Hard eligibility filter (in strict order):
   authorization & account enabled -> fail-closed budget -> capability match ->
   route/account/pool cooldown & exhaustion & concurrency -> scarce quota hard protection
2. Deterministic fixed-weight scoring (capability, strategy, preferred_tier, diversity,
   family preference, quota_affinity, role_chain, account_spread, history)
3. Stable tie-breaker by route_id
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping, Sequence

from ..config import AccountConfig, GridConfig
from ..contracts import (
    CostMode,
    HysteresisState,
    ModelTier,
    QuotaFreshness,
    QuotaTier,
    RouteSpec,
    StageRequirement,
)
from .discovery import QUOTA_CRITICAL_FRACTION
from .state_db import StateDB

SELECTOR_RULE_VERSION = "selector.v3"

_TIER_ORDER = {
    ModelTier.ECONOMY_FAST: 0,
    ModelTier.BALANCED: 1,
    ModelTier.FLAGSHIP: 2,
}


@dataclass(frozen=True)
class RankedRoute:
    route: RouteSpec
    score: float
    breakdown: Mapping[str, float]
    single_family_fallback: bool = False
    scarce_exemption: bool = False


@dataclass(frozen=True)
class CandidateExclusion:
    route_id: str
    reason: str
    quota_pool_id: str = ""
    quota_tier: str = ""


@dataclass(frozen=True)
class SelectionDecision:
    ranked: list[RankedRoute]
    excluded: list[CandidateExclusion]
    requires_confirmation: bool = False
    confirmation_reason: str | None = None
    scarce_exemption_applied: bool = False
    deferred_scarce_candidates: tuple[RouteSpec, ...] = ()
    deferred_metered_candidates: tuple[RouteSpec, ...] = ()
    rule_version: str = SELECTOR_RULE_VERSION

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            "rule_version": self.rule_version,
            "requires_confirmation": self.requires_confirmation,
            "confirmation_reason": self.confirmation_reason,
            "scarce_exemption_applied": self.scarce_exemption_applied,
            "primary_route_id": self.ranked[0].route.route_id if self.ranked else None,
            "fallback_route_ids": [r.route.route_id for r in self.ranked[1:5]],
            "ranked": [
                {
                    "route_id": item.route.route_id,
                    "score": item.score,
                    "breakdown": dict(item.breakdown),
                    "quota_tier": item.route.quota_tier.value,
                    "quota_pool_id": item.route.effective_quota_pool_id,
                    "quota_source": item.route.quota_source,
                    "quota_freshness": item.route.quota_freshness,
                    "single_family_fallback": item.single_family_fallback,
                    "scarce_exemption": item.scarce_exemption,
                }
                for item in self.ranked
            ],
            "excluded": [
                {
                    "route_id": ex.route_id,
                    "reason": ex.reason,
                    "quota_pool_id": ex.quota_pool_id,
                    "quota_tier": ex.quota_tier,
                }
                for ex in self.excluded
            ],
        }


def shared_pool_states(routes: Sequence[RouteSpec], states: Mapping[str, Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """Propagate route observations even for imported snapshots without a pool row."""
    result = dict(states)
    for route in routes:
        if (route.cost_mode == CostMode.SUBSCRIPTION_QUOTA and route.remaining_fraction is not None
                and route.remaining_fraction <= QUOTA_CRITICAL_FRACTION):
            pid = route.effective_quota_pool_id
            row = result.get(pid, {})
            if route.remaining_fraction <= 0:
                result[pid] = {**row, "exhausted": True}
            elif row.get("remaining_fraction") is None or route.remaining_fraction < row["remaining_fraction"]:
                result[pid] = {**row, "remaining_fraction": route.remaining_fraction}
    return result


def quota_headroom(route: RouteSpec) -> float:
    """Prefer more headroom for otherwise comparable routes, conserving the last 20%."""
    left = route.remaining_fraction
    if (route.cost_mode != CostMode.SUBSCRIPTION_QUOTA or route.quota_freshness != QuotaFreshness.FRESH.value
            or left is None or not 0 < left <= 1):
        return 0.0
    # The maximum bonus stays below the gap between adjacent preferred model tiers.
    return round(-6.0 + 15.0 * left if left < .2 else 1.5 * (left - .2) / .8, 5)


class SmartSelector:
    """Ranks candidate routes using strict hard eligibility filtering followed by fixed-weight scoring."""

    def __init__(self, config: GridConfig, state_db: StateDB) -> None:
        self.config = config
        self.state_db = state_db

    def _effective_quota_tier(
        self,
        route: RouteSpec,
        pool_states: Mapping[str, Mapping[str, Any]],
        *,
        now_dt: datetime | None = None,
    ) -> tuple[QuotaTier, bool]:
        """Return (effective_quota_tier, is_exhausted) incorporating pool hysteresis and exhaustion."""
        if route.cost_mode == CostMode.METERED_API:
            return QuotaTier.STANDARD, False
        pool_id = route.effective_quota_pool_id
        ps = pool_states.get(pool_id)

        exhausted = False
        tier = route.quota_tier

        if route.remaining_fraction is not None and route.remaining_fraction <= 0.0:
            exhausted = True
            tier = QuotaTier.SCARCE

        if ps:
            if ps.get("exhausted") or ps.get("remaining_fraction") == 0:
                exhausted = True
                tier = QuotaTier.SCARCE
            elif ps.get("hysteresis_state") in {HysteresisState.DEGRADED.value, HysteresisState.EXHAUSTED.value}:
                tier = QuotaTier.SCARCE

        return tier, exhausted

    def _is_eligible(
        self,
        route: RouteSpec,
        *,
        now_dt: datetime | None = None,
        allow_metered: bool = True,
        strict_metered_budget: bool = False,
        pool_states: Mapping[str, Mapping[str, Any]] | None = None,
        cooldowns: Mapping[str, Mapping[str, Any]] | None = None,
        daily_spend: Mapping[str, Mapping[str, float]] | None = None,
        check_pool_concurrency: bool = False,
    ) -> tuple[bool, str | None]:
        # 1. Authorization & enabled check
        if not route.usable:
            return False, "route_unusable"
        acc: AccountConfig | None = self.config.accounts.get(route.account_id)
        if acc is not None and not acc.enabled:
            return False, "account_disabled"
        if route.cost_mode == CostMode.METERED_API and not allow_metered:
            return False, "metered_not_authorized"

        # 2. Fail-closed budget check for metered APIs
        if route.cost_mode == CostMode.METERED_API:
            if acc is not None:
                if strict_metered_budget and (
                    acc.daily_budget is None
                    or acc.daily_budget <= 0
                    or acc.attempt_reserve is None
                    or acc.attempt_reserve <= 0
                ):
                    return False, "metered_budget_unconfigured"
                if acc.daily_budget is not None:
                    reserve = acc.attempt_reserve if acc.attempt_reserve is not None else 0.0
                    # Must propagate StateStoreUnavailableError (fail-closed)
                    if daily_spend is not None:
                        summary = daily_spend.get(acc.account_id, {"committed": 0.0})
                    else:
                        summary = self.state_db.get_daily_spend_summary(acc.account_id)
                    if summary["committed"] + reserve > acc.daily_budget + 1e-9:
                        return False, "daily_budget_exhausted"
            elif strict_metered_budget:
                return False, "metered_budget_unconfigured"

        # 3. Cooldown & quota exhaustion checks (route, account, and shared quota pool)
        pool_id = route.effective_quota_pool_id
        if pool_states is None and route.cost_mode == CostMode.SUBSCRIPTION_QUOTA:
            # Standalone checks (including immediately before invoke) need sibling observations too.
            snap = self.state_db.get_routing_snapshot(now_dt=now_dt)
            pool_states = shared_pool_states(snap["routes"], snap["pool_states"])
            if cooldowns is None:
                cooldowns = snap["cooldowns"]
        if cooldowns is not None:
            if f"route:{route.route_id}" in cooldowns:
                return False, "route_cooldown"
            if f"account:{route.account_id}" in cooldowns:
                return False, "account_cooldown"
            if f"pool:{pool_id}" in cooldowns:
                return False, "pool_cooldown"
        else:
            if self.state_db.get_active_cooldown(f"route:{route.route_id}", now_dt=now_dt):
                return False, "route_cooldown"
            if self.state_db.get_active_cooldown(f"account:{route.account_id}", now_dt=now_dt):
                return False, "account_cooldown"
            if self.state_db.get_active_cooldown(f"pool:{pool_id}", now_dt=now_dt):
                return False, "pool_cooldown"

        ps_map = pool_states if pool_states is not None else self.state_db.list_quota_pool_states()
        _, exhausted = self._effective_quota_tier(route, ps_map, now_dt=now_dt)
        if exhausted:
            return False, "quota_exhausted"
        if route.cost_mode == CostMode.SUBSCRIPTION_QUOTA and any(
            left is not None and 0 < left <= QUOTA_CRITICAL_FRACTION
            for left in (route.remaining_fraction, ps_map.get(pool_id, {}).get("remaining_fraction"))
        ):
            return False, "quota_critical"

        if check_pool_concurrency:
            max_conc = (
                acc.pool_concurrency
                if (acc is not None and acc.pool_concurrency is not None)
                else self.config.routing.max_pool_concurrency
            )
            if self.state_db.count_active_pool_leases(pool_id, now_dt=now_dt) >= max_conc:
                return False, "pool_concurrency_full"

        return True, None

    @staticmethod
    def _score_capability(route: RouteSpec, stage: StageRequirement) -> float:
        if not stage.required_capabilities:
            return 1.0
        route_caps = set(route.capabilities)
        matched = sum(1 for cap in stage.required_capabilities if cap in route_caps)
        return matched / len(stage.required_capabilities)

    @staticmethod
    def _score_preferred_tier(route: RouteSpec, stage: StageRequirement) -> float:
        diff = abs(_TIER_ORDER[route.tier] - _TIER_ORDER[stage.preferred_tier])
        if diff == 0:
            return 6.0
        if diff == 1:
            return 2.0
        return 0.0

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
        if stage.role_type in {"architect", "verifier", "adjudicator"}:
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
        if stage.role_type == "adjudicator":
            c_chains = self.config.routing.council_chains
            r_chains = self.config.routing.role_chains
            chain = (
                (c_chains.get(stage.stage_id) if c_chains else None)
                or (r_chains.get("adjudicator") if r_chains else None)
                or ()
            )
            if route.route_id in chain:
                idx = chain.index(route.route_id)
                return round(max(0.5, 3.0 - idx * 0.5), 2)
            return 0.0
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
        eff_tier: QuotaTier,
        stage: StageRequirement,
        *,
        scarce_exempted: bool,
    ) -> float:
        """Fixed-weight quota affinity on already-qualified candidates.

        Live remaining-fraction bonus is ONLY awarded when freshness == 'fresh'
        (never on 'stale' or 'unknown').
        """
        if route.cost_mode != CostMode.SUBSCRIPTION_QUOTA:
            return 0.0
        live_bonus = quota_headroom(route)
        if stage.role_type == "adjudicator":
            # Adjudicator never inherits implementer abundant bonus; unknown freshness disables abundant bonus (6.3, 6.4)
            if eff_tier == QuotaTier.SCARCE:
                return 0.0 if scarce_exempted else -8.0
            if route.quota_freshness != QuotaFreshness.FRESH.value:
                return 0.0
            return live_bonus + (2.0 if eff_tier == QuotaTier.ABUNDANT else 0.0)
        if eff_tier == QuotaTier.ABUNDANT:
            base = 6.0 if (stage.role_type == "implementer" or stage.write_mode == "sandbox_write") else 4.0
            return base + live_bonus
        if eff_tier == QuotaTier.STANDARD:
            return live_bonus
        # QuotaTier.SCARCE (only reaches here if exempted or explicitly authorized)
        if scarce_exempted:
            return 0.0
        return -8.0

    def select_routes(
        self,
        stage: StageRequirement,
        candidates: Sequence[RouteSpec] | None = None,
        *,
        task_category: str = "general",
        strategy_override: str | None = None,
        now_dt: datetime | None = None,
        allow_metered: bool = True,
        strict_metered_budget: bool = False,
        allow_scarce_impl: bool = False,
        allow_scarce_verify_exemption: bool = True,
        check_pool_concurrency: bool = False,
        routing_snapshot: Mapping[str, Any] | None = None,
    ) -> SelectionDecision:
        snap = routing_snapshot if routing_snapshot is not None else self.state_db.get_routing_snapshot(
            now_dt=now_dt, task_category=task_category, only_usable=True
        )
        pool = list(candidates) if candidates is not None else list(snap["routes"])
        pool_states = shared_pool_states(snap["routes"], snap["pool_states"])
        if candidates is not None:
            pool_states = shared_pool_states(pool, pool_states)
        cooldowns = snap["cooldowns"]
        win_rates = snap["win_rates"]
        daily_spend = snap["daily_spend"]
        excluded: list[CandidateExclusion] = []

        # Confirmed routes mode (user already explicitly confirmed these routes on card)
        if stage.confirmed_route_ids is not None:
            by_id = {route.route_id: route for route in pool}
            confirmed_ranked: list[RankedRoute] = []
            for route_id in stage.confirmed_route_ids:
                r = by_id.get(route_id)
                if r is None:
                    excluded.append(CandidateExclusion(route_id, "route_missing"))
                    continue
                ok, reason = self._is_eligible(
                    r,
                    now_dt=now_dt,
                    allow_metered=allow_metered,
                    strict_metered_budget=strict_metered_budget,
                    pool_states=pool_states,
                    cooldowns=cooldowns,
                    daily_spend=daily_spend,
                    check_pool_concurrency=check_pool_concurrency,
                )
                if not ok:
                    excluded.append(
                        CandidateExclusion(route_id, reason or "ineligible", r.effective_quota_pool_id, r.quota_tier.value)
                    )
                    continue
                confirmed_ranked.append(RankedRoute(r, 100.0, {"confirmed": 100.0}))
            return SelectionDecision(ranked=confirmed_ranked, excluded=excluded)

        # Pinned mode: exact route match only
        if stage.pinned_route_id:
            pinned = [r for r in pool if r.route_id == stage.pinned_route_id]
            eligible_pinned: list[RankedRoute] = []
            for r in pinned:
                ok, reason = self._is_eligible(
                    r,
                    now_dt=now_dt,
                    allow_metered=allow_metered,
                    strict_metered_budget=strict_metered_budget,
                    pool_states=pool_states,
                    cooldowns=cooldowns,
                    daily_spend=daily_spend,
                    check_pool_concurrency=check_pool_concurrency,
                )
                if ok:
                    eligible_pinned.append(RankedRoute(route=r, score=100.0, breakdown={"pinned": 100.0}))
                else:
                    excluded.append(
                        CandidateExclusion(r.route_id, reason or "ineligible", r.effective_quota_pool_id, r.quota_tier.value)
                    )
            return SelectionDecision(ranked=eligible_pinned, excluded=excluded)

        # Phase 1a: Authorization, budget, health/cooldown/exhaustion
        pre_cap: list[tuple[RouteSpec, QuotaTier]] = []
        deferred_metered: list[RouteSpec] = []
        for r in pool:
            ok, reason = self._is_eligible(
                r,
                now_dt=now_dt,
                allow_metered=allow_metered,
                strict_metered_budget=strict_metered_budget,
                pool_states=pool_states,
                cooldowns=cooldowns,
                daily_spend=daily_spend,
                check_pool_concurrency=check_pool_concurrency,
            )
            if not ok:
                if reason == "metered_not_authorized":
                    deferred_metered.append(r)
                excluded.append(
                    CandidateExclusion(r.route_id, reason or "ineligible", r.effective_quota_pool_id, r.quota_tier.value)
                )
                continue
            eff_tier, _ = self._effective_quota_tier(r, pool_states, now_dt=now_dt)
            pre_cap.append((r, eff_tier))

        # Hard capability match: exclude 0-overlap routes whenever at least one capable route exists
        post_health: list[tuple[RouteSpec, QuotaTier]] = []
        if stage.required_capabilities and any(self._score_capability(r, stage) > 0.0 for r, _ in pre_cap):
            for r, eff_tier in pre_cap:
                if self._score_capability(r, stage) <= 0.0:
                    excluded.append(
                        CandidateExclusion(r.route_id, "capability_mismatch", r.effective_quota_pool_id, eff_tier.value)
                    )
                    continue
                post_health.append((r, eff_tier))
        else:
            post_health = pre_cap

        if not post_health:
            requires_conf = bool(deferred_metered)
            return SelectionDecision(
                ranked=[],
                excluded=excluded,
                requires_confirmation=requires_conf,
                confirmation_reason="only_metered_candidates_remaining" if requires_conf else None,
                deferred_metered_candidates=tuple(deferred_metered),
            )

        # Phase 1b: Hard scarce quota qualification filter (BEFORE scoring! quality_first cannot bypass!)
        is_impl = stage.role_type == "implementer" or stage.write_mode == "sandbox_write"
        is_ui_only = (
            not is_impl
            and "frontend_ui" in stage.required_capabilities
            and "architecture" not in stage.required_capabilities
            and stage.role_type not in {"verifier", "reviewer"}
        )
        enforce_div = bool(stage.exclude_families) and (
            stage.diversify_within_group
            or (self.config.routing.enforce_cross_family_review and stage.role_type in {"verifier", "reviewer"})
        )
        excluded_set = set(stage.exclude_families)

        healthy_normal_subs = [
            (r, t)
            for r, t in post_health
            if r.cost_mode == CostMode.SUBSCRIPTION_QUOTA and t != QuotaTier.SCARCE
        ]
        healthy_non_scarce_diverse = [
            (r, t)
            for r, t in post_health
            if r.family not in excluded_set
            and r.cost_mode == CostMode.SUBSCRIPTION_QUOTA
            and t != QuotaTier.SCARCE
        ]

        qualified: list[tuple[RouteSpec, QuotaTier, bool]] = []
        deferred_scarce: list[RouteSpec] = []
        requires_confirmation = False
        confirmation_reason: str | None = None
        scarce_exemption_applied = False

        for r, eff_tier in post_health:
            if r.cost_mode == CostMode.SUBSCRIPTION_QUOTA and eff_tier == QuotaTier.SCARCE:
                if is_impl:
                    if healthy_normal_subs:
                        excluded.append(
                            CandidateExclusion(
                                r.route_id,
                                "scarce_excluded_healthy_primary_available",
                                r.effective_quota_pool_id,
                                eff_tier.value,
                            )
                        )
                        continue
                    if not allow_scarce_impl:
                        deferred_scarce.append(r)
                        excluded.append(
                            CandidateExclusion(
                                r.route_id,
                                "scarce_impl_requires_confirmation",
                                r.effective_quota_pool_id,
                                eff_tier.value,
                            )
                        )
                        continue
                    qualified.append((r, eff_tier, False))
                    continue

                if enforce_div:
                    is_diverse = r.family not in excluded_set
                    if is_diverse and not healthy_non_scarce_diverse:
                        if allow_scarce_verify_exemption:
                            scarce_exemption_applied = True
                            qualified.append((r, eff_tier, True))
                            continue
                        deferred_scarce.append(r)
                        excluded.append(
                            CandidateExclusion(
                                r.route_id,
                                "scarce_verify_not_authorized",
                                r.effective_quota_pool_id,
                                eff_tier.value,
                            )
                        )
                        continue
                    if healthy_non_scarce_diverse or healthy_normal_subs:
                        excluded.append(
                            CandidateExclusion(
                                r.route_id,
                                "scarce_excluded_non_scarce_available",
                                r.effective_quota_pool_id,
                                eff_tier.value,
                            )
                        )
                        continue

                if is_ui_only and healthy_normal_subs and not allow_scarce_impl:
                    excluded.append(
                        CandidateExclusion(
                            r.route_id,
                            "scarce_excluded_healthy_primary_available",
                            r.effective_quota_pool_id,
                            eff_tier.value,
                        )
                    )
                    continue

                # Other stages (e.g. arch_design / council without exclude_families): exclude scarce if healthy normal sub exists
                if healthy_normal_subs and not allow_scarce_impl:
                    excluded.append(
                        CandidateExclusion(
                            r.route_id,
                            "scarce_excluded_healthy_primary_available",
                            r.effective_quota_pool_id,
                            eff_tier.value,
                        )
                    )
                    continue

            qualified.append((r, eff_tier, False))

        if not qualified and deferred_scarce:
            requires_confirmation = True
            confirmation_reason = "only_scarce_impl_remaining" if is_impl else "only_scarce_candidates_remaining"
        elif not qualified and deferred_metered:
            requires_confirmation = True
            confirmation_reason = "only_metered_candidates_remaining"

        if not qualified:
            return SelectionDecision(
                ranked=[],
                excluded=excluded,
                requires_confirmation=requires_confirmation,
                confirmation_reason=confirmation_reason,
                scarce_exemption_applied=scarce_exemption_applied,
                deferred_scarce_candidates=tuple(deferred_scarce),
                deferred_metered_candidates=tuple(deferred_metered),
            )

        # Phase 2: Deterministic fixed-weight scoring on qualified candidates only
        strategy = strategy_override or self.config.routing.strategy
        has_diverse_candidate = any(r.family not in excluded_set for r, _, _ in qualified)
        prefer_sub = self.config.routing.prefer_subscription_over_metered
        avoid_accs = set(stage.avoid_accounts)
        has_alt_account = False
        if avoid_accs:
            has_sub = any(r.cost_mode == CostMode.SUBSCRIPTION_QUOTA for r, _, _ in qualified)
            if prefer_sub and has_sub:
                has_alt_account = any(
                    r.cost_mode == CostMode.SUBSCRIPTION_QUOTA and r.account_id not in avoid_accs
                    for r, _, _ in qualified
                )
            else:
                has_alt_account = any(r.account_id not in avoid_accs for r, _, _ in qualified)

        ranked: list[RankedRoute] = []
        for r, eff_tier, is_exempt in qualified:
            s_cap = self._score_capability(r, stage)
            s_strat = self._score_strategy(r, stage, strategy)
            s_pref = self._score_preference(r)
            s_hist = win_rates.get(r.route_id, 0.5)
            s_tier = self._score_preferred_tier(r, stage)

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
            quota_affinity = self._score_quota_affinity(r, eff_tier, stage, scarce_exempted=is_exempt)
            role_chain_bonus = self._score_role_chain(r, stage)

            total = (
                40.0 * s_cap
                + 25.0 * s_strat
                + 20.0 * s_div
                + 10.0 * s_pref
                + 5.0 * s_hist
                + s_tier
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
                        "preferred_tier": round(s_tier, 2),
                        "account_spread": account_spread,
                        "quota_affinity": quota_affinity,
                        "role_chain": role_chain_bonus,
                    },
                    single_family_fallback=single_family_fallback,
                    scarce_exemption=is_exempt,
                )
            )

        # Deterministic ordering:
        # 1. Cross-family diverse candidates first when diversity is enforced
        # 2. Subscription plans strictly ahead of metered APIs when prefer_subscription_over_metered
        # 3. Higher fixed-weight score
        # 4. Stable route_id tie-breaker
        ranked.sort(
            key=lambda item: (
                1 if (enforce_div and has_diverse_candidate and item.route.family not in excluded_set) else 0,
                1 if (prefer_sub and item.route.cost_mode == CostMode.SUBSCRIPTION_QUOTA) else 0,
                item.score,
                item.route.route_id,
            ),
            reverse=True,
        )
        return SelectionDecision(
            ranked=ranked,
            excluded=excluded,
            requires_confirmation=requires_confirmation,
            confirmation_reason=confirmation_reason,
            scarce_exemption_applied=scarce_exemption_applied,
            deferred_scarce_candidates=tuple(deferred_scarce),
            deferred_metered_candidates=tuple(deferred_metered),
        )

    def rank_routes(
        self,
        stage: StageRequirement,
        candidates: Sequence[RouteSpec] | None = None,
        *,
        task_category: str = "general",
        strategy_override: str | None = None,
        now_dt: datetime | None = None,
        allow_metered: bool = True,
        allow_scarce_impl: bool = False,
        allow_scarce_verify_exemption: bool = True,
    ) -> list[RankedRoute]:
        return self.select_routes(
            stage,
            candidates=candidates,
            task_category=task_category,
            strategy_override=strategy_override,
            now_dt=now_dt,
            allow_metered=allow_metered,
            allow_scarce_impl=allow_scarce_impl,
            allow_scarce_verify_exemption=allow_scarce_verify_exemption,
        ).ranked
