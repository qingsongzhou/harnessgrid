"""Chapter 6 Adjudicator-First Council Scheduler & Legacy Offline Comparator.

Order of operations (Section 6.3-6.7):
1. Validate user constraints, input capabilities, billing authorization, cooldowns, quota pools & concurrency.
   Preserve manual pins; surface hard-threshold conflicts explicitly instead of silently overwriting.
2. Qualify and reserve Adjudicator D first (primary + independent/shared-pool backup classification).
   Enforce 20-sample cold-start gate (L1/L2 provisional low-confidence; L3/L4 pending human approval, never
   labeled qualified without evidence) and 2-point calibrated quality tie-break window.
3. Jointly allocate Analysts A and B in remaining pool capacity, requiring distinct models, prioritizing
   cross-family & cross-pool failure independence, specialist capability union, and level-appropriate economy.
4. Keep Analyst C closed by default (even on L4); propose C with incremental cost notice only when a 3rd
   perspective fills a concrete gap, requiring explicit user authorization and re-confirmation.
5. Validate backups jointly and precompute coordinated reroute plans when D failover would collide with A/B.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from ..config import GridConfig
from ..contracts import (
    CostMode,
    ModelTier,
    QuotaFreshness,
    QuotaTier,
    RouteSpec,
    StageRequirement,
)
from ..workflow.council_taxonomy import (
    COUNCIL_TASK_CATEGORIES,
    LEVEL_ORDER,
    CouncilTaskAnalysis,
    analyze_council_task,
)
from ..workflow.playbooks import PlaybookSpec
from .selector import CandidateExclusion, RankedRoute, SelectionDecision, SmartSelector, quota_headroom, shared_pool_states
from .state_db import StateDB

COUNCIL_SCHEDULER_VERSION = "council_scheduler.v1"
MIN_CALIBRATED_SAMPLES = 20
ADJUDICATOR_TIE_WINDOW = 2.0

ADJUDICATOR_TOTAL_FLOORS: Mapping[str, float] = {
    "L1": 70.0,
    "L2": 78.0,
    "L3": 85.0,
    "L4": 90.0,
}

ANALYST_COMPETENCE_FLOORS: Mapping[str, float] = {
    "L1": 60.0,
    "L2": 70.0,
    "L3": 78.0,
    "L4": 85.0,
}

_TIER_RANK = {
    ModelTier.ECONOMY_FAST: 0,
    ModelTier.BALANCED: 1,
    ModelTier.FLAGSHIP: 2,
}


def _pool_max_concurrency(config: GridConfig, route: RouteSpec) -> int:
    acc = config.accounts.get(route.account_id)
    if acc is not None and acc.pool_concurrency is not None:
        return int(acc.pool_concurrency)
    return int(config.routing.max_pool_concurrency)


def _channel_display(config: GridConfig, route: RouteSpec) -> str:
    acc = config.accounts.get(route.account_id)
    if acc and acc.display_name:
        return acc.display_name
    return f"{route.harness} / {route.account_id}"


def evaluate_seat_evidence(
    route: RouteSpec,
    task_analysis: CouncilTaskAnalysis,
    *,
    seat_role: str,
    seat_evaluations: Mapping[str, Mapping[str, Any]],
    scoreboard_stats: Mapping[str, Mapping[str, Any]],
    in_user_chain: bool,
) -> dict[str, Any]:
    """Assemble version-isolated capability & blind-eval evidence for (model, harness, category, seat).

    Strictly prohibits fabricating numeric quality scores when blind-eval sample_count == 0.
    """
    weights = task_analysis.category_weights
    per_cat: dict[str, Mapping[str, Any] | None] = {}
    sample_counts: list[int] = []
    critical_errors = 0
    latest_date: str | None = None

    for cat_id in weights:
        key = f"{route.model}|{route.harness}|{cat_id}|{seat_role}"
        rec = seat_evaluations.get(key)
        per_cat[cat_id] = rec
        cnt = int(rec.get("sample_count", 0)) if rec else 0
        sample_counts.append(cnt)
        if rec:
            critical_errors += int(rec.get("critical_errors", 0))
            ev_at = rec.get("last_evaluated_at")
            if isinstance(ev_at, str) and ev_at and (latest_date is None or ev_at > latest_date):
                latest_date = ev_at

    min_samples = min(sample_counts) if sample_counts else 0
    sb = scoreboard_stats.get(route.route_id) or {}
    win_rate = float(sb.get("win_rate", 0.5))
    total_runs = int(sb.get("total_runs", 0))
    avg_duration_ms = float(sb.get("avg_duration_ms", 0.0))

    sources: list[str] = ["config_tag"]
    if in_user_chain:
        sources.append("user_preference")
    if total_runs > 0:
        sources.append("execution_stability_general")

    if min_samples <= 0:
        return {
            "model_version": route.model,
            "harness": route.harness,
            "seat_role": seat_role,
            "status": "provisional",
            "status_label_zh": "暂定",
            "sample_count": 0,
            "min_required_samples": MIN_CALIBRATED_SAMPLES,
            "last_evaluated_at": None,
            "mean_score": None,
            "score_interval": None,
            "subscores": {},
            "critical_errors": 0,
            "evidence_sources": sources,
            "stability_win_rate": round(win_rate, 4),
            "stability_runs": total_runs,
            "avg_duration_ms": round(avg_duration_ms, 1),
        }

    sources.insert(0, "blind_eval")
    # Aggregate weighted subscores across primary/secondary categories (70/30 or 70/15/15)
    agg_subscores: dict[str, float] = {}
    weighted_low = 0.0
    weighted_high = 0.0
    has_bounds = True
    for cat_id, w in weights.items():
        rec = per_cat[cat_id] or {}
        subs = rec.get("subscores") or {}
        for sk, sv in subs.items():
            agg_subscores[sk] = agg_subscores.get(sk, 0.0) + w * float(sv)
        if rec.get("score_lower") is not None and rec.get("score_upper") is not None:
            weighted_low += w * float(rec["score_lower"])
            weighted_high += w * float(rec["score_upper"])
        else:
            has_bounds = False

    agg_subscores = {k: round(v, 2) for k, v in agg_subscores.items()}
    if seat_role == "adjudicator" and {
        "evidence_verification",
        "logic_counterexample",
        "conflict_resolution",
        "uncertainty_deferral",
        "domain_understanding",
    } <= agg_subscores.keys():
        weighted_total: float | None = round(
            0.25 * agg_subscores["evidence_verification"]
            + 0.25 * agg_subscores["logic_counterexample"]
            + 0.20 * agg_subscores["conflict_resolution"]
            + 0.15 * agg_subscores["uncertainty_deferral"]
            + 0.15 * agg_subscores["domain_understanding"],
            2,
        )
    elif seat_role == "analyst" and "domain_competence" in agg_subscores:
        trace = agg_subscores.get("evidence_traceability", agg_subscores["domain_competence"])
        weighted_total = round(0.5833 * agg_subscores["domain_competence"] + 0.4167 * trace, 2)
    else:
        means = [
            w * float((per_cat[cid] or {}).get("mean_score", 0.0))
            for cid, w in weights.items()
            if (per_cat[cid] or {}).get("mean_score") is not None
        ]
        weighted_total = round(sum(means), 2) if len(means) == len(weights) else None

    if critical_errors > 0 and LEVEL_ORDER[task_analysis.final_level] >= 3:
        status = "blocked_critical_error"
        label_zh = "存在高风险关键错误（阻断）"
    elif min_samples < MIN_CALIBRATED_SAMPLES:
        status = "insufficient_samples"
        label_zh = f"样本不足（{min_samples}/{MIN_CALIBRATED_SAMPLES}，暂定）"
    else:
        status = "calibrated"
        label_zh = "已盲测校准"

    return {
        "model_version": route.model,
        "harness": route.harness,
        "seat_role": seat_role,
        "status": status,
        "status_label_zh": label_zh,
        "sample_count": min_samples,
        "min_required_samples": MIN_CALIBRATED_SAMPLES,
        "last_evaluated_at": latest_date,
        "mean_score": weighted_total,
        "score_interval": [round(weighted_low, 2), round(weighted_high, 2)] if has_bounds else None,
        "subscores": agg_subscores,
        "critical_errors": critical_errors,
        "evidence_sources": sources,
        "stability_win_rate": round(win_rate, 4),
        "stability_runs": total_runs,
        "avg_duration_ms": round(avg_duration_ms, 1),
    }


def _check_calibrated_adjudicator_floor(
    evidence: Mapping[str, Any],
    level: str,
) -> tuple[bool, str | None]:
    """Validate Section 6.4 adjudicator total and subscore floors when calibrated."""
    if evidence["status"] == "blocked_critical_error":
        return False, "adjudicator_critical_error_blocked"
    if evidence["status"] != "calibrated":
        return True, None
    floor = ADJUDICATOR_TOTAL_FLOORS[level]
    sub_floor = floor - 5.0
    total = evidence.get("mean_score")
    if total is None or float(total) < floor:
        return False, f"below_adjudicator_total_floor:{total}<{floor}"
    subs = evidence.get("subscores") or {}
    for key in ("evidence_verification", "logic_counterexample", "uncertainty_deferral"):
        if key in subs and float(subs[key]) < sub_floor:
            return False, f"below_adjudicator_subscore_floor:{key}={subs[key]}<{sub_floor}"
    return True, None


def _check_calibrated_analyst_floor(
    evidence: Mapping[str, Any],
    level: str,
) -> tuple[bool, str | None]:
    if evidence["status"] == "blocked_critical_error":
        return False, "analyst_critical_error_blocked"
    if evidence["status"] != "calibrated":
        return True, None
    floor = ANALYST_COMPETENCE_FLOORS[level]
    subs = evidence.get("subscores") or {}
    comp = subs.get("domain_competence", evidence.get("mean_score"))
    if comp is not None and float(comp) < floor:
        return False, f"below_analyst_competence_floor:{comp}<{floor}"
    return True, None


def _chain_rank_bonus(route_id: str, chain: Sequence[str], *, max_bonus: float = 14.0, step: float = 2.5) -> float:
    if route_id not in chain:
        return 0.0
    idx = list(chain).index(route_id)
    return round(max(1.5, max_bonus - idx * step), 2)


def _family_pref_bonus(family: str, preferred_families: Sequence[str], *, weight: float = 3.0) -> float:
    if not preferred_families:
        return round(0.5 * weight, 2)
    if family in preferred_families:
        idx = list(preferred_families).index(family)
        return round(max(0.2, 1.0 - idx * 0.2) * weight, 2)
    return 0.0


def _fresh_quota_tiebreak(route: RouteSpec, eff_tier: QuotaTier) -> float:
    """Section 6.4: when quota_freshness is 'unknown' (or stale), disable abundant bonus completely."""
    if route.cost_mode != CostMode.SUBSCRIPTION_QUOTA:
        return 0.0
    if route.quota_freshness != QuotaFreshness.FRESH.value:
        return 0.0
    headroom = quota_headroom(route)
    return headroom + (2.0 if headroom >= 0 and eff_tier == QuotaTier.ABUNDANT else 0.0)


def _score_cold_start_adjudicator(
    route: RouteSpec,
    eff_tier: QuotaTier,
    task_analysis: CouncilTaskAnalysis,
    config: GridConfig,
    evidence: Mapping[str, Any],
    *,
    strategy: str,
) -> tuple[float, dict[str, float]]:
    """Provisional cold-start ranking index for D (never inherits implementer abundant/coding biases)."""
    level = task_analysis.final_level
    if strategy == "speed_first" and level == "L1":
        tier_map = {ModelTier.ECONOMY_FAST: 28.0, ModelTier.BALANCED: 30.0, ModelTier.FLAGSHIP: 18.0}
    elif level == "L1" and strategy != "quality_first":
        tier_map = {ModelTier.BALANCED: 30.0, ModelTier.FLAGSHIP: 23.0, ModelTier.ECONOMY_FAST: 10.0}
    else:
        tier_map = {ModelTier.FLAGSHIP: 34.0, ModelTier.BALANCED: 20.0, ModelTier.ECONOMY_FAST: 6.0}
    s_tier = tier_map[route.tier]

    req_caps = task_analysis.adjudicator_required_capabilities
    rcaps = set(route.capabilities)
    matched = sum(1 for c in req_caps if c in rcaps)
    s_cap = round(26.0 * (matched / max(1, len(req_caps))), 2)
    s_struct = 3.5 if ("architecture" in rcaps and "architecture" not in req_caps) else 0.0

    d_chain = (
        config.routing.council_chains.get("decision")
        or config.routing.role_chains.get("adjudicator")
        or ()
    )
    s_chain = _chain_rank_bonus(route.route_id, d_chain, max_bonus=14.0, step=2.5)
    s_fam = _family_pref_bonus(route.family, config.routing.preferred_families, weight=2.5)
    s_stab = round(4.0 * float(evidence["stability_win_rate"]), 2)
    s_quota = _fresh_quota_tiebreak(route, eff_tier)
    if eff_tier == QuotaTier.SCARCE and strategy != "quality_first":
        s_quota -= 8.0

    total = round(s_tier + s_cap + s_struct + s_chain + s_fam + s_stab + s_quota, 4)
    return total, {
        "tier_fit": s_tier,
        "adjudication_tag_fit": s_cap,
        "structural_check_tag": s_struct,
        "decision_chain_pref": s_chain,
        "family_pref": s_fam,
        "execution_stability": s_stab,
        "fresh_quota_bonus": s_quota,
    }


def _weighted_analyst_tag_fit(route: RouteSpec, task_analysis: CouncilTaskAnalysis) -> float:
    rcaps = set(route.capabilities)
    score = 0.0
    for cid, w in task_analysis.category_weights.items():
        req = COUNCIL_TASK_CATEGORIES[cid].analyst_capabilities
        hit = sum(1 for c in req if c in rcaps) / max(1, len(req))
        score += w * hit
    if task_analysis.d_requires_vision and "multimodal" in rcaps:
        score = min(1.15, score + 0.15)
    if task_analysis.prefers_long_context and "long_context" in rcaps:
        score = min(1.15, score + 0.12)
    return round(score, 4)


def _needs_flagship_specialist_analyst(task_analysis: CouncilTaskAnalysis, *, strategy: str) -> bool:
    if strategy == "quality_first":
        return LEVEL_ORDER[task_analysis.final_level] >= 2
    if LEVEL_ORDER[task_analysis.final_level] < 3:
        return False
    if task_analysis.final_level == "L4":
        return True
    active = {task_analysis.primary_category, *task_analysis.secondary_categories}
    return bool(active & {"source_architecture", "fault_reliability", "implementation_review"})


def _score_analyst_pair_economy(
    ra: RouteSpec,
    rb: RouteSpec,
    task_analysis: CouncilTaskAnalysis,
    *,
    needs_flagship_specialist: bool,
    strategy: str,
) -> float:
    """Section 6.4: economy is subordinate to quality floor; choose lowest-burn pair meeting level floor."""
    level = task_analysis.final_level
    tiers = (ra.tier, rb.tier)
    if strategy == "quality_first":
        return float(sum({ModelTier.FLAGSHIP: 12.0, ModelTier.BALANCED: 8.0, ModelTier.ECONOMY_FAST: 2.0}[t] for t in tiers))
    if level == "L1":
        per = {ModelTier.ECONOMY_FAST: 12.0, ModelTier.BALANCED: 10.5, ModelTier.FLAGSHIP: -4.0}
        base = per[ra.tier] + per[rb.tier]
        # Prefer 1 economy_fast + 1 balanced so at least one seat has balanced depth without burning flagship
        if set(tiers) == {ModelTier.ECONOMY_FAST, ModelTier.BALANCED}:
            base += 4.5
        return base
    if level == "L2":
        per = {ModelTier.BALANCED: 14.0, ModelTier.FLAGSHIP: 4.5, ModelTier.ECONOMY_FAST: 2.0}
        return per[ra.tier] + per[rb.tier]
    # L3 / L4
    if needs_flagship_specialist:
        if set(tiers) == {ModelTier.FLAGSHIP, ModelTier.BALANCED}:
            return 26.0
        if tiers == (ModelTier.FLAGSHIP, ModelTier.FLAGSHIP):
            return 19.0
        if tiers == (ModelTier.BALANCED, ModelTier.BALANCED):
            return 11.0
        return -6.0
    else:
        if tiers == (ModelTier.BALANCED, ModelTier.BALANCED):
            return 26.0
        if set(tiers) == {ModelTier.FLAGSHIP, ModelTier.BALANCED}:
            return 16.0
        if tiers == (ModelTier.FLAGSHIP, ModelTier.FLAGSHIP):
            return 10.0
        return -6.0


def _independent_backups(primary: RouteSpec, candidates: Sequence[RankedRoute]) -> list[RankedRoute]:
    """Keep quality order within each group of equally independent backups."""
    pools = {primary.effective_quota_pool_id}
    families = {primary.family}
    remaining = list(candidates)
    ordered = []
    while remaining:
        best = max(remaining, key=lambda item: (
            item.route.cost_mode == CostMode.SUBSCRIPTION_QUOTA,
            item.route.effective_quota_pool_id not in pools,
            item.route.effective_quota_pool_id != primary.effective_quota_pool_id,
            item.route.family not in families,
            item.route.family != primary.family,
        ))
        remaining.remove(best)
        ordered.append(best)
        pools.add(best.route.effective_quota_pool_id)
        families.add(best.route.family)
    return ordered


def build_legacy_council_roster(
    config: GridConfig,
    state_db: StateDB,
    *,
    pinned_routes: Mapping[str, str] | None = None,
    confirmed_routes: Mapping[str, Sequence[str]] | None = None,
    strategy_override: str | None = None,
    subscriptions_only: bool = True,
    now_dt: datetime | None = None,
    routing_snapshot: Mapping[str, Any] | None = None,
    decision_collector: dict[str, SelectionDecision] | None = None,
) -> list[dict[str, Any]]:
    """True pre-Chapter-6 sequential council roster builder (decision=implementer, no goal taxonomy).

    Preserved verbatim so offline comparison and `council_roster_policy = 'legacy' | 'preview_only_compare'`
    execute the exact pre-Chapter-6 baseline logic without hardcoding expected outputs.
    """
    legacy_stages = (
        StageRequirement(
            stage_id="analyst_a",
            role_type="architect",
            write_mode="read_only",
            required_capabilities=("reasoning",),
            preferred_tier=ModelTier.FLAGSHIP,
            parallel_group="analysts",
            diversify_within_group=True,
        ),
        StageRequirement(
            stage_id="analyst_b",
            role_type="architect",
            write_mode="read_only",
            required_capabilities=("reasoning",),
            preferred_tier=ModelTier.BALANCED,
            parallel_group="analysts",
            diversify_within_group=True,
        ),
        StageRequirement(
            stage_id="analyst_c",
            role_type="architect",
            write_mode="read_only",
            required_capabilities=("reasoning",),
            preferred_tier=ModelTier.BALANCED,
            parallel_group="analysts",
            diversify_within_group=True,
        ),
        StageRequirement(
            stage_id="decision",
            role_type="implementer",
            write_mode="read_only",
            required_capabilities=("reasoning", "architecture"),
            preferred_tier=ModelTier.FLAGSHIP,
            collect_from_group="analysts",
            max_repairs=1,
        ),
    )
    selector = SmartSelector(config, state_db)
    snap = routing_snapshot if routing_snapshot is not None else state_db.get_routing_snapshot(
        now_dt=now_dt, only_usable=True
    )
    pool = [r for r in snap["routes"] if r.cost_mode == CostMode.SUBSCRIPTION_QUOTA] if subscriptions_only else None
    pins = dict(pinned_routes or {})
    roster: list[dict[str, Any]] = []
    group_families: dict[str, list[str]] = {}
    used_accounts: list[str] = []

    for st in legacy_stages:
        pin = pins.get(st.stage_id)
        cfg_chain = config.routing.council_chains.get(st.stage_id, ())
        skip_by_pin = st.stage_id == "analyst_c" and pin == "__skip__"
        skip_by_cfg = st.stage_id == "analyst_c" and pin is None and cfg_chain == ("__skip__",)
        if skip_by_pin or skip_by_cfg:
            roster.append(
                {
                    "stage_id": st.stage_id,
                    "title": st.stage_id,
                    "role_type": st.role_type,
                    "parallel_group": st.parallel_group,
                    "collect_from_group": st.collect_from_group,
                    "skipped": True,
                    "route_id": None,
                    "model": "skipped",
                    "family": "none",
                    "harness": "host",
                }
            )
            continue

        ex_fams: list[str] = []
        if st.parallel_group and st.diversify_within_group and not pin:
            ex_fams.extend(group_families.get(st.parallel_group, ()))
        route_ids = (confirmed_routes or {}).get(st.stage_id)
        avoid_accs = tuple(used_accounts) if not pin else ()
        req = replace(
            st,
            exclude_families=tuple(ex_fams),
            avoid_accounts=avoid_accs,
            pinned_route_id=pin,
            confirmed_route_ids=tuple(route_ids) if route_ids is not None else None,
        )
        decision = selector.select_routes(
            req,
            candidates=pool,
            strategy_override=strategy_override,
            now_dt=now_dt,
            allow_metered=not subscriptions_only,
            routing_snapshot=snap,
        )
        if decision_collector is not None:
            decision_collector[st.stage_id] = decision
        ranked = decision.ranked
        if ranked:
            top = ranked[0].route
            if top.account_id and top.account_id not in used_accounts:
                used_accounts.append(top.account_id)
            if st.parallel_group and top.family not in group_families.setdefault(st.parallel_group, []):
                group_families[st.parallel_group].append(top.family)
            roster.append(
                {
                    "stage_id": st.stage_id,
                    "title": st.stage_id,
                    "role_type": st.role_type,
                    "parallel_group": st.parallel_group,
                    "collect_from_group": st.collect_from_group,
                    "skipped": False,
                    "route_id": top.route_id,
                    "account_id": top.account_id,
                    "model": top.model,
                    "family": top.family,
                    "harness": top.harness,
                    "tier": top.tier.value,
                    "score": ranked[0].score,
                    "scarce_exemption": ranked[0].scarce_exemption,
                    "fallback_route_ids": [
                        item.route.route_id
                        for item in _independent_backups(top, ranked[1:])
                        if (not subscriptions_only or item.route.cost_mode == CostMode.SUBSCRIPTION_QUOTA)
                    ],
                }
            )
        else:
            roster.append(
                {
                    "stage_id": st.stage_id,
                    "title": st.stage_id,
                    "role_type": st.role_type,
                    "parallel_group": st.parallel_group,
                    "collect_from_group": st.collect_from_group,
                    "skipped": False,
                    "route_id": None,
                    "model": "unavailable",
                    "family": "none",
                    "harness": "none",
                    "requires_confirmation": decision.requires_confirmation,
                    "confirmation_reason": decision.confirmation_reason,
                }
            )
    return roster


def compare_council_rosters(
    legacy_roster: Sequence[Mapping[str, Any]],
    new_roster: Sequence[Mapping[str, Any]],
    *,
    route_by_id: Mapping[str, RouteSpec],
    task_analysis: CouncilTaskAnalysis,
    active_policy: str,
) -> dict[str, Any]:
    """Build factual offline diff between legacy v2 and adjudicator-first v3 rosters (Section 6.7-6.8)."""
    leg_map = {str(r["stage_id"]): r for r in legacy_roster}
    new_map = {str(r["stage_id"]): r for r in new_roster}

    def _seat_brief(row: Mapping[str, Any] | None) -> dict[str, Any]:
        if not row or row.get("skipped"):
            return {"skipped": True, "route_id": None, "model": "skipped", "tier": None, "backups": []}
        rid = row.get("route_id")
        spec = route_by_id.get(str(rid)) if rid else None
        return {
            "skipped": False,
            "route_id": rid,
            "model": row.get("model"),
            "family": row.get("family"),
            "harness": row.get("harness"),
            "tier": spec.tier.value if spec else row.get("tier"),
            "backups": list(row.get("fallback_route_ids") or [])[:3],
        }

    def _count_abd_flagships(rmap: Mapping[str, Mapping[str, Any]]) -> int:
        cnt = 0
        for sid in ("analyst_a", "analyst_b", "decision"):
            row = rmap.get(sid)
            if not row or row.get("skipped") or not row.get("route_id"):
                continue
            spec = route_by_id.get(str(row["route_id"]))
            if (spec and spec.tier == ModelTier.FLAGSHIP) or row.get("tier") == ModelTier.FLAGSHIP.value:
                cnt += 1
        return cnt

    changed_seats: list[str] = []
    diff_reasons: dict[str, str] = {}
    for sid in ("decision", "analyst_a", "analyst_b", "analyst_c"):
        lb = _seat_brief(leg_map.get(sid))
        nb = _seat_brief(new_map.get(sid))
        if lb["route_id"] != nb["route_id"] or lb["skipped"] != nb["skipped"]:
            changed_seats.append(sid)
            if sid == "decision":
                if task_analysis.d_requires_vision and nb["model"] == lb["model"]:
                    diff_reasons[sid] = "截图评审要求 D 原生读图，保留具备 multimodal 标签的旗舰裁决"
                elif task_analysis.final_level == "L1":
                    diff_reasons[sid] = (
                        "旧排班将 D 视作 implementer 叠加充沛配额与通用编码链偏置且与 A 同模型；"
                        "新排班改用独立 adjudicator 角色，L1 原文核对不默认烧旗舰并消除 A/D 自审盲点"
                    )
                else:
                    diff_reasons[sid] = (
                        "旧排班将 D 标为 implementer 导致同模型复选；新排班启用独立 adjudicator 角色、"
                        "禁用未知新鲜度充沛加分，优先保障裁决席判断力与异构独立性"
                    )
            elif sid in {"analyst_a", "analyst_b"}:
                diff_reasons[sid] = (
                    f"在优先预留 D（{new_map.get('decision', {}).get('model')}）后，按 "
                    f"{task_analysis.primary_label_zh}（{task_analysis.final_level}）专业门槛与跨家族/独立配额池联合分配"
                )
            elif sid == "analyst_c":
                diff_reasons[sid] = "C 席遵循显式授权与缺口补充原则，不默认越权开启"

    leg_d = leg_map.get("decision", {}).get("route_id")
    leg_a = leg_map.get("analyst_a", {}).get("route_id")
    new_d = new_map.get("decision", {}).get("route_id")
    new_a = new_map.get("analyst_a", {}).get("route_id")
    new_b = new_map.get("analyst_b", {}).get("route_id")

    return {
        "active_execution_policy": active_policy,
        "legacy": {sid: _seat_brief(leg_map.get(sid)) for sid in ("analyst_a", "analyst_b", "analyst_c", "decision")},
        "adjudicator_first": {
            sid: _seat_brief(new_map.get(sid)) for sid in ("analyst_a", "analyst_b", "analyst_c", "decision")
        },
        "changed_seats": changed_seats,
        "diff_reasons": diff_reasons,
        "legacy_self_adjudication": bool(leg_d and leg_d == leg_a),
        "new_self_adjudication": bool(new_d and new_d in {new_a, new_b}),
        "abd_flagship_seats_before": _count_abd_flagships(leg_map),
        "abd_flagship_seats_after": _count_abd_flagships(new_map),
        "tier_count_disclaimer_zh": "仅统计 A/B/D 三席本地档次（flagship 席数），不换算实际费用或宣称节省额度比例。",
    }


def schedule_adjudicator_first_council(
    config: GridConfig,
    state_db: StateDB,
    playbook: PlaybookSpec,
    *,
    goal: str,
    pinned_routes: Mapping[str, str] | None = None,
    confirmed_routes: Mapping[str, Sequence[str]] | None = None,
    strategy_override: str | None = None,
    subscriptions_only: bool = True,
    now_dt: datetime | None = None,
    routing_snapshot: Mapping[str, Any] | None = None,
    provided_inputs: Mapping[str, Any] | None = None,
    read_only_requested: bool = False,
    explicit_council_requested: bool = False,
) -> dict[str, Any]:
    """Execute Chapter 6 D-first joint council scheduling offline on a single routing snapshot."""
    ref_dt = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    selector = SmartSelector(config, state_db)
    snap = routing_snapshot if routing_snapshot is not None else state_db.get_routing_snapshot(
        now_dt=ref_dt, only_usable=True
    )
    all_routes: list[RouteSpec] = list(snap["routes"])
    pool_states = shared_pool_states(all_routes, snap["pool_states"])
    cooldowns = snap["cooldowns"]
    daily_spend = snap["daily_spend"]
    scoreboard_stats = snap.get("scoreboard_stats") or {}
    active_leases: Mapping[str, int] = snap.get("active_pool_leases") or {}
    seat_evaluations: Mapping[str, Mapping[str, Any]] = snap.get("seat_evaluations") or {}

    task_analysis = analyze_council_task(
        goal,
        read_only_requested=read_only_requested,
        explicit_council_requested=explicit_council_requested,
        provided_inputs=provided_inputs,
    )
    strategy = strategy_override or config.routing.strategy
    pins = dict(pinned_routes or {})
    stage_by_id = {s.stage_id: s for s in playbook.stages}
    route_by_id = {r.route_id: r for r in all_routes}

    # Determine C enablement (6.3.4: closed by default when configured __skip__; L4 never auto-adds C)
    c_pin = pins.get("analyst_c")
    c_cfg_chain = config.routing.council_chains.get("analyst_c", ())
    c_skipped = bool(c_pin == "__skip__" or (c_pin is None and c_cfg_chain == ("__skip__",)))

    # If execution-time confirmed_routes are already locked in, honor them strictly with eligibility check
    if confirmed_routes:
        stage_decisions: dict[str, SelectionDecision] = {}
        roster: list[dict[str, Any]] = []
        for st in playbook.stages:
            if st.stage_id == "analyst_c" and (c_skipped and st.stage_id not in confirmed_routes):
                roster.append(
                    {
                        "stage_id": st.stage_id,
                        "title": st.title or st.stage_id,
                        "role_type": st.role_type,
                        "parallel_group": st.parallel_group,
                        "collect_from_group": st.collect_from_group,
                        "skipped": True,
                        "route_id": None,
                        "model": "skipped",
                        "family": "none",
                        "harness": "host",
                    }
                )
                continue
            c_ids = confirmed_routes.get(st.stage_id)
            req = replace(st, confirmed_route_ids=tuple(c_ids) if c_ids is not None else None, pinned_route_id=pins.get(st.stage_id))
            dec = selector.select_routes(
                req,
                candidates=[r for r in all_routes if (not subscriptions_only or r.cost_mode == CostMode.SUBSCRIPTION_QUOTA)],
                strategy_override=strategy_override,
                now_dt=ref_dt,
                allow_metered=not subscriptions_only,
                routing_snapshot=snap,
            )
            stage_decisions[st.stage_id] = dec
            if dec.ranked:
                top = dec.ranked[0].route
                roster.append(
                    {
                        "stage_id": st.stage_id,
                        "title": st.title or st.stage_id,
                        "role_type": st.role_type,
                        "parallel_group": st.parallel_group,
                        "collect_from_group": st.collect_from_group,
                        "skipped": False,
                        "route_id": top.route_id,
                        "account_id": top.account_id,
                        "model": top.model,
                        "family": top.family,
                        "harness": top.harness,
                        "tier": top.tier.value,
                        "score": dec.ranked[0].score,
                        "scarce_exemption": dec.ranked[0].scarce_exemption,
                        "fallback_route_ids": [item.route.route_id for item in dec.ranked[1:]],
                    }
                )
            else:
                roster.append(
                    {
                        "stage_id": st.stage_id,
                        "title": st.title or st.stage_id,
                        "role_type": st.role_type,
                        "parallel_group": st.parallel_group,
                        "collect_from_group": st.collect_from_group,
                        "skipped": False,
                        "route_id": None,
                        "model": "unavailable",
                        "family": "none",
                        "harness": "none",
                        "requires_confirmation": dec.requires_confirmation,
                        "confirmation_reason": dec.confirmation_reason,
                    }
                )
        return {
            "scheduler_version": COUNCIL_SCHEDULER_VERSION,
            "task_analysis": task_analysis,
            "roster": roster,
            "stage_decisions": stage_decisions,
            "dossier": {"scheduler_version": COUNCIL_SCHEDULER_VERSION, "task_analysis": task_analysis.to_dict()},
            "risk_notices": [],
            "requires_qualification_approval": LEVEL_ORDER[task_analysis.final_level] >= 3,
        }

    # --- Step 1: Hard Eligibility & Pool Concurrency Pre-Filter ---
    base_eligible: list[tuple[RouteSpec, QuotaTier]] = []
    base_exclusions: list[CandidateExclusion] = []
    deferred_metered: list[RouteSpec] = []
    accounts_with_named_models = {
        (r.harness, r.account_id) for r in all_routes if r.usable and r.model != "default"
    }
    pinned_route_values = set(pins.values())

    for r in all_routes:
        if (
            r.model == "default"
            and (r.harness, r.account_id) in accounts_with_named_models
            and r.route_id not in pinned_route_values
        ):
            acc_cfg = config.accounts.get(r.account_id)
            if acc_cfg is None or "default" not in acc_cfg.models:
                base_exclusions.append(
                    CandidateExclusion(
                        r.route_id,
                        "synthetic_default_superseded_by_named_model",
                        r.effective_quota_pool_id,
                        r.quota_tier.value,
                    )
                )
                continue
        ok, reason = selector._is_eligible(
            r,
            now_dt=ref_dt,
            allow_metered=not subscriptions_only,
            pool_states=pool_states,
            cooldowns=cooldowns,
            daily_spend=daily_spend,
        )
        if not ok:
            if reason == "metered_not_authorized":
                deferred_metered.append(r)
            base_exclusions.append(
                CandidateExclusion(r.route_id, reason or "ineligible", r.effective_quota_pool_id, r.quota_tier.value)
            )
            continue
        eff_tier, _ = selector._effective_quota_tier(r, pool_states, now_dt=ref_dt)
        pool_id = r.effective_quota_pool_id
        if active_leases.get(pool_id, 0) >= _pool_max_concurrency(config, r):
            base_exclusions.append(
                CandidateExclusion(r.route_id, "pool_concurrency_full", pool_id, eff_tier.value)
            )
            continue
        base_eligible.append((r, eff_tier))

    d_chain = config.routing.council_chains.get("decision") or config.routing.role_chains.get("adjudicator") or ()
    a_chain = config.routing.council_chains.get("analyst_a") or ()
    b_chain = config.routing.council_chains.get("analyst_b") or ()

    has_reasoning_candidate = any("reasoning" in x.capabilities for x, _ in base_eligible)
    rcaps_by_id: dict[str, frozenset[str]] = {r.route_id: frozenset(r.capabilities) for r, _ in base_eligible}
    rpool_by_id: dict[str, str] = {r.route_id: r.effective_quota_pool_id for r, _ in base_eligible}
    pool_avail_by_id: dict[str, int] = {}
    for r, _ in base_eligible:
        pid = rpool_by_id[r.route_id]
        if pid not in pool_avail_by_id:
            pool_avail_by_id[pid] = _pool_max_concurrency(config, r) - active_leases.get(pid, 0)
    ana_tag_fit_by_id: dict[str, float] = {
        r.route_id: _weighted_analyst_tag_fit(r, task_analysis) for r, _ in base_eligible
    }

    # Precompute version-isolated evidence for every eligible route on adjudicator & analyst roles
    d_ev_map: dict[str, dict[str, Any]] = {}
    ana_ev_map: dict[str, dict[str, Any]] = {}
    for r, _ in base_eligible:
        d_ev_map[r.route_id] = evaluate_seat_evidence(
            r,
            task_analysis,
            seat_role="adjudicator",
            seat_evaluations=seat_evaluations,
            scoreboard_stats=scoreboard_stats,
            in_user_chain=(r.route_id in d_chain),
        )
        ana_ev_map[r.route_id] = evaluate_seat_evidence(
            r,
            task_analysis,
            seat_role="analyst",
            seat_evaluations=seat_evaluations,
            scoreboard_stats=scoreboard_stats,
            in_user_chain=(r.route_id in a_chain or r.route_id in b_chain),
        )

    pin_conflicts: list[dict[str, Any]] = []
    unmet_requirements: list[str] = list(task_analysis.missing_decisive_evidence)
    correlation_warnings: list[str] = []
    risk_notices: list[str] = []

    # --- Step 2: Build Adjudicator D Candidate Set & Reserve D First ---
    d_pin = pins.get("decision")
    d_excluded: list[CandidateExclusion] = list(base_exclusions)
    d_pre_scarce: list[tuple[RouteSpec, QuotaTier, dict[str, Any]]] = []

    for r, eff_tier in base_eligible:
        ev = d_ev_map[r.route_id]
        if d_pin == r.route_id:
            # Manual pin is ALWAYS preserved for display; check hard conflicts explicitly (6.3.1 & 6.7)
            if task_analysis.d_requires_vision and "multimodal" not in r.capabilities:
                pin_conflicts.append(
                    {
                        "stage_id": "decision",
                        "route_id": r.route_id,
                        "model": r.model,
                        "code": "pinned_adjudicator_missing_multimodal",
                        "message_zh": (
                            f"手动锁定的裁决席 D（{r.model}）缺少读图（multimodal）标签，"
                            "与截图亲审硬门槛冲突；已保留手动选择但需补充完整转写或改选读图模型后确认。"
                        ),
                    }
                )
            ok_cal, cal_reason = _check_calibrated_adjudicator_floor(ev, task_analysis.final_level)
            if not ok_cal:
                pin_conflicts.append(
                    {
                        "stage_id": "decision",
                        "route_id": r.route_id,
                        "model": r.model,
                        "code": cal_reason or "pinned_below_quality_floor",
                        "message_zh": f"手动锁定的裁决席 D（{r.model}）未达到 {task_analysis.final_level} 裁决质量门槛（{cal_reason}），请核对后处理。",
                    }
                )
            d_pre_scarce.append((r, eff_tier, ev))
            continue

        if d_pin is not None:
            d_excluded.append(CandidateExclusion(r.route_id, "not_pinned_route", r.effective_quota_pool_id, eff_tier.value))
            continue

        if task_analysis.d_requires_vision and "multimodal" not in r.capabilities:
            d_excluded.append(
                CandidateExclusion(
                    r.route_id,
                    "missing_required_input_capability:multimodal",
                    r.effective_quota_pool_id,
                    eff_tier.value,
                )
            )
            continue
        if "reasoning" not in rcaps_by_id[r.route_id] and has_reasoning_candidate:
            d_excluded.append(
                CandidateExclusion(r.route_id, "capability_mismatch:reasoning", rpool_by_id[r.route_id], eff_tier.value)
            )
            continue
        ok_cal, cal_reason = _check_calibrated_adjudicator_floor(ev, task_analysis.final_level)
        if not ok_cal:
            d_excluded.append(
                CandidateExclusion(r.route_id, cal_reason or "below_quality_floor", r.effective_quota_pool_id, eff_tier.value)
            )
            continue
        d_pre_scarce.append((r, eff_tier, ev))

    if d_pin and not d_pre_scarce:
        # Pinned D route is completely unavailable/in cooldown/unusable
        pin_conflicts.append(
            {
                "stage_id": "decision",
                "route_id": d_pin,
                "model": route_by_id[d_pin].model if d_pin in route_by_id else d_pin,
                "code": "pinned_adjudicator_unavailable",
                "message_zh": f"手动锁定的裁决席 D（{d_pin}）当前不可用或处于冷却/未授权按量状态，请调整后再确认。",
            }
        )

    non_scarce_d = [
        item for item in d_pre_scarce if not (item[0].cost_mode == CostMode.SUBSCRIPTION_QUOTA and item[1] == QuotaTier.SCARCE)
    ]
    d_qualified_pool: list[tuple[RouteSpec, QuotaTier, dict[str, Any]]] = []
    d_scarce_deferred: list[RouteSpec] = []
    for r, eff_tier, ev in d_pre_scarce:
        if d_pin == r.route_id:
            d_qualified_pool.append((r, eff_tier, ev))
            continue
        if r.cost_mode == CostMode.SUBSCRIPTION_QUOTA and eff_tier == QuotaTier.SCARCE and strategy != "quality_first":
            if non_scarce_d:
                d_excluded.append(
                    CandidateExclusion(
                        r.route_id,
                        "scarce_excluded_non_scarce_adjudicator_available",
                        r.effective_quota_pool_id,
                        eff_tier.value,
                    )
                )
                continue
            d_scarce_deferred.append(r)
        d_qualified_pool.append((r, eff_tier, ev))

    # Rank D candidates (calibrated 2-point tie-break window vs cold-start provisional suitability)
    all_d_calibrated = bool(d_qualified_pool) and all(item[2]["status"] == "calibrated" for item in d_qualified_pool)
    d_ranked_items: list[tuple[RankedRoute, QuotaTier, dict[str, Any]]] = []
    if all_d_calibrated:
        top_cal_score = max(float(item[2]["mean_score"] or 0.0) for item in d_qualified_pool)
        for r, eff_tier, ev in d_qualified_pool:
            q_score = float(ev["mean_score"] or 0.0)
            within_tie = (top_cal_score - q_score) <= ADJUDICATOR_TIE_WINDOW + 1e-9
            econ = _fresh_quota_tiebreak(r, eff_tier) + (2.0 if r.tier == ModelTier.BALANCED else 0.0)
            stab = float(ev["stability_win_rate"])
            lat_bonus = round(max(0.0, 2.0 - float(ev["avg_duration_ms"]) / 120000.0), 3)
            sort_score = round(
                (100.0 if within_tie else q_score) + 0.5 * stab + 0.2 * econ + 0.1 * lat_bonus,
                4,
            )
            d_ranked_items.append(
                (
                    RankedRoute(
                        route=r,
                        score=q_score,
                        breakdown={
                            "calibrated_quality": q_score,
                            "within_2pt_tie_window": 1.0 if within_tie else 0.0,
                            "stability_tiebreak": round(stab, 3),
                            "economy_tiebreak": round(econ, 3),
                            "sort_key": sort_score,
                        },
                    ),
                    eff_tier,
                    ev,
                )
            )
        d_ranked_items.sort(
            key=lambda x: (
                x[0].breakdown["within_2pt_tie_window"],
                x[0].breakdown["sort_key"],
                x[0].score,
                x[0].route.route_id,
            ),
            reverse=True,
        )
    else:
        for r, eff_tier, ev in d_qualified_pool:
            if d_pin == r.route_id:
                d_ranked_items.append((RankedRoute(r, 100.0, {"pinned": 100.0}), eff_tier, ev))
                continue
            idx_score, bdown = _score_cold_start_adjudicator(
                r, eff_tier, task_analysis, config, ev, strategy=strategy
            )
            d_ranked_items.append((RankedRoute(r, idx_score, bdown), eff_tier, ev))
        d_ranked_items.sort(
            key=lambda x: (
                1 if x[0].route.cost_mode == CostMode.SUBSCRIPTION_QUOTA else 0,
                x[0].score,
                x[0].route.route_id,
            ),
            reverse=True,
        )

    # --- Step 3: Helper to jointly allocate Analysts A and B (and optional C) given a reserved D ---
    needs_flagship_ana = _needs_flagship_specialist_analyst(task_analysis, strategy=strategy)

    def _allocate_analysts_for_d(
        d_route: RouteSpec | None,
        *,
        extra_excluded_pools: frozenset[str] = frozenset(),
        ignore_pins: bool = False,
    ) -> dict[str, Any]:
        eff_a_pin = None if ignore_pins else pins.get("analyst_a")
        eff_b_pin = None if ignore_pins else pins.get("analyst_b")
        eff_c_pin = None if ignore_pins else (None if c_skipped else c_pin)

        ana_excluded: list[CandidateExclusion] = []
        ana_candidates: list[tuple[RouteSpec, QuotaTier, dict[str, Any]]] = []
        pre_scarce_ana: list[tuple[RouteSpec, QuotaTier, dict[str, Any]]] = []

        for r, eff_tier in base_eligible:
            if r.effective_quota_pool_id in extra_excluded_pools:
                ana_excluded.append(
                    CandidateExclusion(r.route_id, "pool_unavailable_in_reroute", r.effective_quota_pool_id, eff_tier.value)
                )
                continue
            is_pinned_here = r.route_id in {eff_a_pin, eff_b_pin, eff_c_pin}
            ev = ana_ev_map[r.route_id]
            if not is_pinned_here:
                if "reasoning" not in rcaps_by_id[r.route_id] and has_reasoning_candidate:
                    ana_excluded.append(
                        CandidateExclusion(
                            r.route_id,
                            "capability_mismatch:reasoning",
                            rpool_by_id[r.route_id],
                            eff_tier.value,
                        )
                    )
                    continue
                if task_analysis.requires_dual_vision and "multimodal" not in rcaps_by_id[r.route_id]:
                    ana_excluded.append(
                        CandidateExclusion(
                            r.route_id,
                            "missing_required_input_capability:multimodal",
                            rpool_by_id[r.route_id],
                            eff_tier.value,
                        )
                    )
                    continue
                ok_cal, cal_reason = _check_calibrated_analyst_floor(ev, task_analysis.final_level)
                if not ok_cal:
                    ana_excluded.append(
                        CandidateExclusion(
                            r.route_id, cal_reason or "below_analyst_floor", rpool_by_id[r.route_id], eff_tier.value
                        )
                    )
                    continue
            pre_scarce_ana.append((r, eff_tier, ev))

        non_scarce_ana = [
            item
            for item in pre_scarce_ana
            if not (item[0].cost_mode == CostMode.SUBSCRIPTION_QUOTA and item[1] == QuotaTier.SCARCE)
        ]
        # Distinct non-scarce families available outside D's family
        non_scarce_distinct_fams = {
            item[0].family for item in non_scarce_ana if (d_route is None or item[0].model != d_route.model)
        }

        for r, eff_tier, ev in pre_scarce_ana:
            is_pinned_here = r.route_id in {eff_a_pin, eff_b_pin, eff_c_pin}
            if is_pinned_here:
                ana_candidates.append((r, eff_tier, ev))
                continue
            if r.cost_mode == CostMode.SUBSCRIPTION_QUOTA and eff_tier == QuotaTier.SCARCE and strategy != "quality_first":
                # Allow scarce analyst exemption ONLY if non-scarce pool cannot even supply 2 families
                if len(non_scarce_ana) >= 2 and len(non_scarce_distinct_fams) >= 2:
                    ana_excluded.append(
                        CandidateExclusion(
                            r.route_id,
                            "scarce_excluded_healthy_primary_available",
                            r.effective_quota_pool_id,
                            eff_tier.value,
                        )
                    )
                    continue
            ana_candidates.append((r, eff_tier, ev))

        d_pool_id = rpool_by_id[d_route.route_id] if d_route is not None else None

        def _pool_fits_pair(pa: str, pb: str) -> bool:
            if pa == pb:
                need = 3 if d_pool_id == pa else 2
                return pool_avail_by_id.get(pa, config.routing.max_pool_concurrency) >= need
            need_a = 2 if d_pool_id == pa else 1
            if pool_avail_by_id.get(pa, config.routing.max_pool_concurrency) < need_a:
                return False
            need_b = 2 if d_pool_id == pb else 1
            return pool_avail_by_id.get(pb, config.routing.max_pool_concurrency) >= need_b

        def _pool_fits(selected_routes: Sequence[RouteSpec]) -> bool:
            counts: dict[str, int] = {}
            if d_pool_id is not None:
                counts[d_pool_id] = 1
            for sr in selected_routes:
                sp = rpool_by_id.get(sr.route_id) or sr.effective_quota_pool_id
                counts[sp] = counts.get(sp, 0) + 1
            for pid, used in counts.items():
                avail = pool_avail_by_id.get(pid)
                if avail is None:
                    sample_r = next((sr for sr in selected_routes if sr.effective_quota_pool_id == pid), d_route)
                    max_c = _pool_max_concurrency(config, sample_r) if sample_r is not None else config.routing.max_pool_concurrency
                    avail = max_c - active_leases.get(pid, 0)
                if used > avail:
                    return False
            return True

        # Check specialist availability among candidates distinct from D
        non_d_cands = [item[0] for item in ana_candidates if (d_route is None or item[0].model != d_route.model)]
        pool_has_mm = any("multimodal" in r.capabilities for r in non_d_cands)
        pool_has_lc = any("long_context" in r.capabilities for r in non_d_cands)
        pool_has_flagship = any(r.tier == ModelTier.FLAGSHIP for r in non_d_cands)
        distinct_models_outside_d = len({r.model for r in non_d_cands})
        total_distinct_models = len({item[0].model for item in ana_candidates})

        # Special check: requires_dual_vision needs 2 distinct multimodal analysts distinct from D (or >=2 distinct total)
        if task_analysis.requires_dual_vision and not (eff_a_pin and eff_b_pin):
            mm_outside_d = [r for r in non_d_cands if "multimodal" in r.capabilities and _pool_fits([r])]
            if len({r.model for r in mm_outside_d}) < 2:
                # Cannot form two independent visual witnesses distinct from D! Do NOT fake a 3rd visual model.
                chosen_a = mm_outside_d[0] if mm_outside_d else None
                return {
                    "valid_pair": False,
                    "unmet_code": "insufficient_multimodal_models",
                    "unmet_reason_zh": (
                        "任务要求两路分析席与裁决席均独立直接读图，但当前可用非稀缺候选池仅具备 "
                        f"{1 + len({r.model for r in mm_outside_d}) if d_route and 'multimodal' in d_route.capabilities else len({r.model for r in mm_outside_d})} "
                        "个不同读图模型，无法凑齐 3 个独立读图席位，已暂停等待补充文字转写或调整席位。"
                    ),
                    "route_a": chosen_a,
                    "route_b": None,
                    "route_c": None,
                    "pair_score": 0.0,
                    "pair_breakdown": {},
                    "ana_candidates": ana_candidates,
                    "ana_excluded": ana_excluded,
                }

        best_pair: tuple[RouteSpec, RouteSpec] | None = None
        best_score = -1e9
        best_bdown: dict[str, float] = {}

        for ra, ta, eva in ana_candidates:
            if eff_a_pin and ra.route_id != eff_a_pin:
                continue
            for rb, tb, evb in ana_candidates:
                if eff_b_pin and rb.route_id != eff_b_pin:
                    continue
                if not (eff_a_pin and eff_b_pin):
                    if total_distinct_models >= 2 and (ra.route_id == rb.route_id or ra.model == rb.model):
                        continue
                    if distinct_models_outside_d >= 2 and d_route is not None:
                        if ((ra.model == d_route.model and not (eff_a_pin and d_pin))
                                or (rb.model == d_route.model and not (eff_b_pin and d_pin))):
                            continue
                pa_id = rpool_by_id[ra.route_id]
                pb_id = rpool_by_id[rb.route_id]
                if not _pool_fits_pair(pa_id, pb_id):
                    continue

                caps_a = rcaps_by_id[ra.route_id]
                caps_b = rcaps_by_id[rb.route_id]
                union_caps = caps_a | caps_b
                if not (eff_a_pin or eff_b_pin):
                    if "multimodal" in task_analysis.specialist_analyst_capabilities and pool_has_mm:
                        if "multimodal" not in union_caps:
                            continue
                    if "long_context" in task_analysis.specialist_analyst_capabilities and pool_has_lc:
                        if "long_context" not in union_caps:
                            continue
                    if needs_flagship_ana and pool_has_flagship:
                        if ModelTier.FLAGSHIP not in (ra.tier, rb.tier):
                            continue

                s_ab_fam = 30.0 if ra.family != rb.family else 0.0
                s_ab_pool = 6.0 if pa_id != pb_id else 0.0
                s_d_indep = 0.0
                if d_route is not None:
                    for sr, sp_id in ((ra, pa_id), (rb, pb_id)):
                        if sr.model != d_route.model:
                            s_d_indep += 6.0
                        if sr.family != d_route.family:
                            s_d_indep += 10.0
                        if sp_id != d_pool_id:
                            s_d_indep += 6.0

                spec_caps = task_analysis.specialist_analyst_capabilities
                if spec_caps:
                    cov = sum(1 for c in spec_caps if c in union_caps) / len(spec_caps)
                else:
                    cov = 1.0
                s_spec = round(20.0 * cov, 2)

                fit_a = ana_tag_fit_by_id[ra.route_id]
                fit_b = ana_tag_fit_by_id[rb.route_id]
                s_fit = round(12.0 * (fit_a + fit_b) / 2.0, 2)
                s_comp = 5.0 if caps_a != caps_b else 0.0
                s_econ = _score_analyst_pair_economy(
                    ra,
                    rb,
                    task_analysis,
                    needs_flagship_specialist=needs_flagship_ana,
                    strategy=strategy,
                )

                # Seat slot alignment: put specialist / higher-tier / analyst_a chain on A, challenger / analyst_b chain on B
                s_slot = (
                    0.25 * _chain_rank_bonus(ra.route_id, a_chain, max_bonus=8.0, step=1.5)
                    + 0.25 * _chain_rank_bonus(rb.route_id, b_chain, max_bonus=8.0, step=1.5)
                    + 0.4 * _family_pref_bonus(ra.family, config.routing.preferred_families, weight=2.0)
                    + (1.5 if _TIER_RANK[ra.tier] > _TIER_RANK[rb.tier] else 0.0)
                    + (1.5 if ("multimodal" in ra.capabilities and "multimodal" not in rb.capabilities) else 0.0)
                    + (1.5 if ("long_context" in ra.capabilities and "long_context" not in rb.capabilities) else 0.0)
                )
                s_stab = round(2.0 * (float(eva["stability_win_rate"]) + float(evb["stability_win_rate"])), 2)
                s_quota = _fresh_quota_tiebreak(ra, ta) + _fresh_quota_tiebreak(rb, tb)

                # If calibrated blind-eval data exists for analysts, incorporate 6.4 calibrated quality directly
                s_cal = 0.0
                if eva["status"] == "calibrated" and evb["status"] == "calibrated":
                    s_cal = 0.35 * (float(eva["mean_score"] or 0.0) + float(evb["mean_score"] or 0.0))

                total = round(
                    s_ab_fam + s_ab_pool + s_d_indep + s_spec + s_fit + s_comp + s_econ + s_slot + s_stab + s_quota + s_cal,
                    4,
                )
                tie_key = (total, ra.route_id, rb.route_id)
                best_key = (best_score, best_pair[0].route_id, best_pair[1].route_id) if best_pair else (-1e10, "", "")
                if tie_key > best_key:
                    best_score = total
                    best_pair = (ra, rb)
                    best_bdown = {
                        "cross_family_ab": s_ab_fam,
                        "independent_pool_ab": s_ab_pool,
                        "independence_from_d": s_d_indep,
                        "specialist_union": s_spec,
                        "category_tag_fit": s_fit,
                        "complementarity": s_comp,
                        "level_economy": s_econ,
                        "slot_alignment": round(s_slot, 2),
                        "stability": s_stab,
                        "fresh_quota": s_quota,
                    }

        if best_pair is None:
            return {
                "valid_pair": False,
                "unmet_code": "no_feasible_analyst_pair",
                "unmet_reason_zh": "预留 D 席位后剩余可用模型或配额池并发不足以组成有效 A/B 分析组合。",
                "route_a": None,
                "route_b": None,
                "route_c": None,
                "pair_score": 0.0,
                "pair_breakdown": {},
                "ana_candidates": ana_candidates,
                "ana_excluded": ana_excluded,
            }

        ra_win, rb_win = best_pair
        rc_win: RouteSpec | None = None
        if not c_skipped or eff_c_pin:
            used_models = {ra_win.model, rb_win.model} | ({d_route.model} if d_route else set())
            used_fams = {ra_win.family, rb_win.family}
            c_pool: list[tuple[float, RouteSpec]] = []
            for rc, tc, evc in ana_candidates:
                if eff_c_pin and rc.route_id != eff_c_pin:
                    continue
                if not eff_c_pin and total_distinct_models >= 3 and rc.model in {ra_win.model, rb_win.model}:
                    continue
                if not _pool_fits([ra_win, rb_win, rc]):
                    continue
                c_sc = (
                    (25.0 if rc.family not in used_fams else 0.0)
                    + (12.0 if rc.model not in used_models else 0.0)
                    + 10.0 * _weighted_analyst_tag_fit(rc, task_analysis)
                    + _fresh_quota_tiebreak(rc, tc)
                    + 2.0 * float(evc["stability_win_rate"])
                )
                c_pool.append((round(c_sc, 4), rc))
            c_pool.sort(key=lambda item: (item[0], item[1].route_id), reverse=True)
            if c_pool:
                rc_win = c_pool[0][1]

        return {
            "valid_pair": True,
            "unmet_code": None,
            "unmet_reason_zh": None,
            "route_a": ra_win,
            "route_b": rb_win,
            "route_c": rc_win,
            "pair_score": best_score,
            "pair_breakdown": best_bdown,
            "ana_candidates": ana_candidates,
            "ana_excluded": ana_excluded,
        }

    # --- Step 2b: Try D candidates in quality/provisional order (only swap within equivalent qualified tier if needed) ---
    chosen_d_ranked: RankedRoute | None = None
    chosen_d_ev: dict[str, Any] | None = None
    chosen_ab: dict[str, Any] | None = None

    if d_ranked_items:
        top_d_tier = d_ranked_items[0][0].route.tier
        top_d_score = d_ranked_items[0][0].score
        for r_item, eff_t, ev in d_ranked_items:
            # 6.3.2: only swap D within equivalent qualified range if top D cannot form a valid council
            same_equiv_band = (
                d_pin == r_item.route.route_id
                or (all_d_calibrated and (top_d_score - r_item.score) <= ADJUDICATOR_TIE_WINDOW + 1e-9)
                or (not all_d_calibrated and r_item.route.tier == top_d_tier)
            )
            trial = _allocate_analysts_for_d(r_item.route)
            if chosen_d_ranked is None:
                chosen_d_ranked = r_item
                chosen_d_ev = ev
                chosen_ab = trial
            if trial["valid_pair"] and same_equiv_band:
                chosen_d_ranked = r_item
                chosen_d_ev = ev
                chosen_ab = trial
                break
    else:
        chosen_ab = _allocate_analysts_for_d(None)

    d_route = chosen_d_ranked.route if chosen_d_ranked else None
    a_route: RouteSpec | None = chosen_ab["route_a"] if chosen_ab else None
    b_route: RouteSpec | None = chosen_ab["route_b"] if chosen_ab else None
    c_route: RouteSpec | None = chosen_ab["route_c"] if chosen_ab else None

    if chosen_ab and not chosen_ab["valid_pair"] and chosen_ab.get("unmet_reason_zh"):
        unmet_requirements.append(str(chosen_ab["unmet_reason_zh"]))

    # Validate analyst manual pins for conflicts (6.3.1)
    owners: dict[str, str] = {}
    for sid, selected in (("decision", d_route), ("analyst_a", a_route),
                          ("analyst_b", b_route), ("analyst_c", c_route)):
        route = route_by_id.get(pins.get(sid)) or selected
        if route is None:
            continue
        previous = owners.setdefault(route.model, sid)
        if previous != sid:
            if pins.get(sid) == route.route_id and pins.get(previous) in route_by_id and (
                route_by_id[pins[previous]].model == route.model
            ):
                risk_notices.append(
                    f"{previous} 与 {sid} 手动指定同一模型 {route.model}，使用独立上下文，判断仍可能相关。"
                )
                continue
            pin_conflicts.append({
                "stage_id": sid, "route_id": route.route_id, "model": route.model,
                "code": "pinned_model_collision",
                "message_zh": f"{previous} 与 {sid} 重复使用 {route.model}，请为独立席位选择不同模型。",
            })
    for sid, pin_id in (("analyst_a", pins.get("analyst_a")), ("analyst_b", pins.get("analyst_b"))):
        if pin_id and pin_id not in {r.route_id for r, _ in base_eligible}:
            pin_conflicts.append(
                {
                    "stage_id": sid,
                    "route_id": pin_id,
                    "model": route_by_id[pin_id].model if pin_id in route_by_id else pin_id,
                    "code": "pinned_analyst_unavailable",
                    "message_zh": f"手动锁定的席位 {sid}（{pin_id}）当前不可用、冷却中或属未授权按量线路，请处理后确认。",
                }
            )

    # Check family & shared-pool correlation warnings (6.3.3 & 6.7)
    if d_route is not None:
        for sid, sr in (("analyst_a", a_route), ("analyst_b", b_route), ("analyst_c", c_route)):
            if sr is None:
                continue
            if sr.model == d_route.model:
                correlation_warnings.append(
                    f"裁决席 D 与 {sid} 复用了同一模型（{d_route.model}），存在严重同源盲点相关性（仅单模型池或手动锁定时出现）。"
                )
            elif sr.family == d_route.family:
                correlation_warnings.append(
                    f"裁决席 D（{d_route.model}）与 {sid}（{sr.model}）同属 {d_route.family} 家族，已优先预留 D 配额并提示同家族盲点相关性。"
                )
            elif sr.effective_quota_pool_id == d_route.effective_quota_pool_id:
                correlation_warnings.append(
                    f"裁决席 D（{d_route.model}）与 {sid}（{sr.model}）共享配额池 {d_route.effective_quota_pool_id}，已优先保障 D 席位配额。"
                )

    # Check non-visual witness disclosure on screenshot/UI tasks (6.7 Case 4)
    seat_witness_notes: dict[str, str] = {}
    if task_analysis.d_requires_vision:
        for sid, sr in (("analyst_a", a_route), ("analyst_b", b_route), ("analyst_c", c_route)):
            if sr is None:
                continue
            if "multimodal" in sr.capabilities:
                seat_witness_notes[sid] = "具备 multimodal 标签，可在宿主附图时直接核查界面截图与视觉状态"
            else:
                seat_witness_notes[sid] = "不含 multimodal 读图标签：仅核对交互规范与等价文字/状态记录，不能充当第二个目视证人"
        if any("multimodal" not in sr.capabilities for sr in (a_route, b_route) if sr is not None):
            unmet_requirements.append(
                "部分分析席无读图能力，仅在提供交互规范或等价状态文字记录时有效，不能充当第二个目视证人。"
            )

    # --- Step 4: Analyst C Gap-Only Proposal (6.3.4: never auto-opened even on L4) ---
    c_proposal: dict[str, Any] | None = None
    if c_skipped and d_route and a_route and b_route:
        used_families = {d_route.family, a_route.family, b_route.family}
        # Only propose C when a genuine 3rd analyst family / specialist route exists AND task has L4 risk or >=2 categories
        if task_analysis.final_level == "L4" or len(task_analysis.category_weights) >= 2:
            unused_candidates = [
                (r, eff_t)
                for r, eff_t in base_eligible
                if r.family not in {a_route.family, b_route.family}
                and r.model not in {d_route.model, a_route.model, b_route.model}
            ]
            # Sort preferring flagship for L4 / long_context
            unused_candidates.sort(
                key=lambda item: (
                    1 if item[0].family not in used_families else 0,
                    _TIER_RANK[item[0].tier],
                    _weighted_analyst_tag_fit(item[0], task_analysis),
                    item[0].route_id,
                ),
                reverse=True,
            )
            if unused_candidates:
                prop_r, prop_t = unused_candidates[0]
                is_scarce = prop_t == QuotaTier.SCARCE
                c_proposal = {
                    "auto_enabled": False,
                    "currently_skipped": True,
                    "suggested_route_id": prop_r.route_id,
                    "suggested_model": prop_r.model,
                    "suggested_family": prop_r.family,
                    "quota_tier": prop_t.value,
                    "gap_filled_zh": (
                        f"可引入第 3 种异构家族（{prop_r.family} / {prop_r.model}）补充独立故障/边界反证视角"
                    ),
                    "incremental_cost_notice_zh": (
                        f"当前 C 席保持关闭（L4 亦不自动加席）；若手动启用 {prop_r.model}，将额外消耗 1 路"
                        + ("稀缺第三方分割配额池额度，" if is_scarce else "独立订阅额度，")
                        + "并递增计划版本重新确认。"
                    ),
                }

    # --- Step 5: Coordinated Backups & D-Failover Reroute Plans (6.3.5 & 6.7 counterfactual) ---
    d_backups_detail: list[dict[str, Any]] = []
    d_fallback_ids: list[str] = []
    if d_route is not None:
        active_analyst_models = {r.model: sid for sid, r in (("analyst_a", a_route), ("analyst_b", b_route)) if r}
        # Keep D backups in true judgment-quality order; within the same tier band, prefer independent pool
        raw_d_backups = [item for item in d_ranked_items if item[0].route.route_id != d_route.route_id]
        enforce_d_tier_floor = (not all_d_calibrated) and LEVEL_ORDER[task_analysis.final_level] >= 2

        def _d_backup_priority(item: tuple[RankedRoute, QuotaTier, dict[str, Any]]) -> tuple:
            br = item[0].route
            meets_tier = not enforce_d_tier_floor or _TIER_RANK[br.tier] >= _TIER_RANK[d_route.tier]
            return (meets_tier, meets_tier and br.model not in active_analyst_models)

        # Preserve the tier floor and active-seat constraints ahead of diversity.
        independent = _independent_backups(d_route, [item[0] for item in raw_d_backups])
        by_route = {item[0].route.route_id: item for item in raw_d_backups}
        raw_d_backups = [by_route[item.route.route_id] for item in independent]
        raw_d_backups.sort(key=_d_backup_priority, reverse=True)
        for b_ranked, b_tier, _ in raw_d_backups[:4]:
            br = b_ranked.route
            meets_d_tier = (not enforce_d_tier_floor) or (_TIER_RANK[br.tier] >= _TIER_RANK[d_route.tier])
            same_pool = br.effective_quota_pool_id == d_route.effective_quota_pool_id
            colliding_seat = active_analyst_models.get(br.model)
            reroute_plan: dict[str, Any] | None = None
            if colliding_seat and meets_d_tier:
                # Counterfactual check: if D's primary pool fails and D switches to br (e.g. Carbon), can A/B reroute cleanly?
                reroute_trial = _allocate_analysts_for_d(
                    br,
                    extra_excluded_pools=frozenset({d_route.effective_quota_pool_id}),
                    ignore_pins=True,
                )
                if reroute_trial["valid_pair"] and reroute_trial["route_a"] and reroute_trial["route_b"]:
                    reroute_plan = {
                        "requires_roster_reroute": True,
                        "colliding_seat": colliding_seat,
                        "new_decision": br.route_id,
                        "new_analyst_a": reroute_trial["route_a"].route_id,
                        "new_analyst_b": reroute_trial["route_b"].route_id,
                        "note_zh": (
                            f"{br.model} 当前担任 {colliding_seat}：仅可在开跑前重排（改由 {reroute_trial['route_a'].model} / "
                            f"{reroute_trial['route_b'].model} 担任分析席）；若分析席已出报告后 D 故障，严禁静默自审，须保留报告等待或请求独立复核。"
                        ),
                    }
                else:
                    reroute_plan = {
                        "requires_roster_reroute": True,
                        "pause_required": True,
                        "colliding_seat": colliding_seat,
                        "note_zh": (
                            f"{br.model} 当前担任 {colliding_seat}，且原 D 渠道故障后剩余候选无法满足专业分析门槛，届时将保留报告并暂停确认。"
                        ),
                    }
            # Only put non-colliding routes that meet D's tier floor into automatic runtime fallback_route_ids!
            if not colliding_seat and meets_d_tier:
                d_fallback_ids.append(br.route_id)
            d_backups_detail.append(
                {
                    "route_id": br.route_id,
                    "model": br.model,
                    "tier": br.tier.value,
                    "meets_d_tier_floor": meets_d_tier,
                    "quota_pool_id": br.effective_quota_pool_id,
                    "pool_independence": "shared_pool_with_primary" if same_pool else "independent_pool",
                    "pool_note_zh": (
                        (f"低于 {task_analysis.final_level} 裁决档位门槛（不自动降档替补）；" if not meets_d_tier else "")
                        + (
                            f"与主选 D 共享配额池（{br.effective_quota_pool_id}），仅适用于单模型不可用，渠道级限流时非独立替补"
                            if same_pool
                            else f"独立配额池（{br.effective_quota_pool_id}）替补"
                        )
                    ),
                    "quota_tier": b_tier.value,
                    "collides_with_active_analyst": colliding_seat,
                    "reroute_plan": reroute_plan,
                }
            )

    # Build individual analyst ranked lists & non-colliding fallbacks for SelectionDecision audit compatibility
    ana_candidates_all = chosen_ab["ana_candidates"] if chosen_ab else []
    ana_excluded_all = base_exclusions + (chosen_ab["ana_excluded"] if chosen_ab else [])

    def _build_analyst_decision(
        seat_id: str,
        chosen_route: RouteSpec | None,
        partner_routes: Sequence[RouteSpec | None],
        chain: Sequence[str],
    ) -> SelectionDecision:
        if chosen_route is None:
            return SelectionDecision(
                ranked=[],
                excluded=ana_excluded_all,
                requires_confirmation=True,
                confirmation_reason=(chosen_ab or {}).get("unmet_code") or "no_eligible_analyst",
                rule_version=COUNCIL_SCHEDULER_VERSION,
            )
        partner_models = {pr.model for pr in partner_routes if pr is not None}
        partner_fams = {pr.family for pr in partner_routes if pr is not None}
        d_model = d_route.model if d_route else None
        ranked_list: list[RankedRoute] = [
            RankedRoute(
                chosen_route,
                round(float((chosen_ab or {}).get("pair_score", 100.0)), 4),
                dict((chosen_ab or {}).get("pair_breakdown") or {"selected_joint_pair": 100.0}),
            )
        ]
        is_sole_visual_witness = bool(
            task_analysis.d_requires_vision
            and "multimodal" in chosen_route.capabilities
            and not any("multimodal" in pr.capabilities for pr in partner_routes if pr is not None)
        )
        is_sole_long_context = bool(
            task_analysis.prefers_long_context
            and "long_context" in chosen_route.capabilities
            and not any("long_context" in pr.capabilities for pr in partner_routes if pr is not None)
        )
        others: list[RankedRoute] = []
        for r, eff_t, ev in ana_candidates_all:
            if r.route_id == chosen_route.route_id:
                continue
            # Never auto-failover an analyst onto D's model or the active partner analyst's model when alternatives exist
            if r.model in partner_models or (d_model and r.model == d_model):
                continue
            if (task_analysis.requires_dual_vision or is_sole_visual_witness) and "multimodal" not in r.capabilities:
                continue
            if is_sole_long_context and "long_context" not in r.capabilities:
                continue
            sc = (
                (20.0 if r.family not in partner_fams else 0.0)
                + (10.0 if (not d_route or r.family != d_route.family) else 0.0)
                + 15.0 * _weighted_analyst_tag_fit(r, task_analysis)
                + 0.3 * _chain_rank_bonus(r.route_id, chain, max_bonus=8.0, step=1.5)
                + 2.0 * float(ev["stability_win_rate"])
                + _fresh_quota_tiebreak(r, eff_t)
            )
            others.append(
                RankedRoute(
                    r,
                    round(sc, 4),
                    {
                        "cross_family": 20.0 if r.family not in partner_fams else 0.0,
                        "tag_fit": round(15.0 * _weighted_analyst_tag_fit(r, task_analysis), 2),
                        "stability": round(2.0 * float(ev["stability_win_rate"]), 2),
                    },
                )
            )
        others.sort(key=lambda item: (item.score, item.route.route_id), reverse=True)
        ranked_list.extend(_independent_backups(chosen_route, others))
        return SelectionDecision(
            ranked=ranked_list,
            excluded=ana_excluded_all,
            requires_confirmation=False,
            rule_version=COUNCIL_SCHEDULER_VERSION,
        )

    # Adjudicator SelectionDecision
    d_requires_conf = bool(
        not d_ranked_items and (d_scarce_deferred or deferred_metered)
    ) or bool(pin_conflicts)
    d_conf_reason = (
        pin_conflicts[0]["code"]
        if pin_conflicts
        else (
            "only_metered_candidates_remaining"
            if (not d_ranked_items and deferred_metered)
            else ("only_scarce_candidates_remaining" if (not d_ranked_items and d_scarce_deferred) else None)
        )
    )
    # Order d_decision.ranked so primary D is [0], followed by non-colliding backups first
    d_ordered_ranked: list[RankedRoute] = []
    if chosen_d_ranked is not None:
        d_ordered_ranked.append(chosen_d_ranked)
        by_rid = {item[0].route.route_id: item[0] for item in d_ranked_items}
        for fid in d_fallback_ids:
            if fid in by_rid:
                d_ordered_ranked.append(by_rid[fid])
        for item, _, _ in d_ranked_items:
            if item.route.route_id not in {x.route.route_id for x in d_ordered_ranked}:
                d_ordered_ranked.append(item)

    stage_decisions = {
        "analyst_a": _build_analyst_decision("analyst_a", a_route, [b_route, c_route], a_chain),
        "analyst_b": _build_analyst_decision("analyst_b", b_route, [a_route, c_route], b_chain),
        "decision": SelectionDecision(
            ranked=d_ordered_ranked,
            excluded=d_excluded,
            requires_confirmation=d_requires_conf,
            confirmation_reason=d_conf_reason,
            deferred_scarce_candidates=tuple(d_scarce_deferred),
            deferred_metered_candidates=tuple(deferred_metered),
            rule_version=COUNCIL_SCHEDULER_VERSION,
        ),
    }
    if not c_skipped:
        stage_decisions["analyst_c"] = _build_analyst_decision(
            "analyst_c", c_route, [a_route, b_route], config.routing.council_chains.get("analyst_c", ())
        )

    # Qualification status & risk notices (6.4 cold-start gate)
    d_ev = chosen_d_ev or (d_ev_map.get(d_route.route_id) if d_route else None)
    is_high_risk_level = LEVEL_ORDER[task_analysis.final_level] >= 3
    d_is_calibrated = bool(d_ev and d_ev["status"] == "calibrated")
    requires_qualification_approval = bool(
        (is_high_risk_level and not d_is_calibrated)
        or pin_conflicts
        or (chosen_ab and not chosen_ab["valid_pair"])
        or d_route is None
    )
    if d_route is None:
        d_qual_status = "unavailable"
        d_qual_label_zh = "无合格可用裁决候选"
    elif any(c["stage_id"] == "decision" for c in pin_conflicts):
        d_qual_status = "manual_pin_conflict"
        d_qual_label_zh = "手动锁定与硬门槛冲突（待用户确认处理）"
    elif d_is_calibrated:
        d_qual_status = "qualified_calibrated"
        d_qual_label_zh = f"已通过盲测门槛（样本 n={d_ev['sample_count']}）"
    elif is_high_risk_level:
        d_qual_status = "pending_human_approval"
        d_qual_label_zh = (
            f"待人工确认资格（{task_analysis.final_level} 任务，盲测样本 "
            f"{d_ev['sample_count'] if d_ev else 0}/{MIN_CALIBRATED_SAMPLES}，未实测不得标为合格）"
        )
    else:
        d_qual_status = "provisional_low_confidence"
        d_qual_label_zh = f"冷启动暂定（{task_analysis.final_level} 低置信度按配置偏好与能力标签暂排）"

    for conflict in pin_conflicts:
        risk_notices.append(conflict["message_zh"])
    if is_high_risk_level and not d_is_calibrated and d_route is not None:
        risk_notices.append(
            f"{task_analysis.final_level} 高复杂度/高风险议会：裁决席 {d_route.model} 当前盲测样本不足 "
            f"（{d_ev['sample_count'] if d_ev else 0}/{MIN_CALIBRATED_SAMPLES}，状态：暂定），仅提供候选与理由，需人工确认资格后启动。"
        )
    for cw in correlation_warnings:
        risk_notices.append(cw)
    if chosen_ab and not chosen_ab["valid_pair"] and chosen_ab.get("unmet_reason_zh"):
        risk_notices.append(str(chosen_ab["unmet_reason_zh"]))

    # Explainable "why not X" notes (Section 6.6: explaining "why not Carbon" is more useful than raw totals)
    why_not_notes: list[str] = []
    excluded_reason_by_id = {ex.route_id: ex.reason for ex in d_excluded}
    for r in all_routes:
        if d_route and r.route_id == d_route.route_id:
            continue
        if r.model in {"gemini-4-carbon", "gpt-6.3-astra", "grok-4.7", "claude-opus-5-5"}:
            ex_r = excluded_reason_by_id.get(r.route_id)
            if ex_r == "missing_required_input_capability:multimodal":
                why_not_notes.append(
                    f"为什么不用 {r.model} 做 D：任务需裁决席亲看截图（multimodal），该模型当前能力标签不含读图。"
                )
            elif ex_r and "scarce_excluded" in ex_r:
                why_not_notes.append(
                    f"为什么默认不用 {r.model}：属于稀缺分割配额池（scarce），在常规订阅候选可用时受硬过滤保护。"
                )
            elif ex_r == "metered_not_authorized":
                why_not_notes.append(f"为什么不用 {r.model}：按量计费线路在仅用订阅模式下已硬排除。")
            elif d_route and r.model == "gemini-4-carbon" and d_route.model != "gemini-4-carbon":
                if a_route and a_route.model == "gemini-4-carbon":
                    why_not_notes.append(
                        f"为什么不用 gemini-4-carbon 做 D：本地裁决偏好链优先预留 {d_route.model} 做独立裁决，"
                        "将具备 long_context 与源码架构标签的 Carbon 留给分析席 A 并避免同模型自审。"
                    )
                else:
                    why_not_notes.append(
                        f"为什么不用 gemini-4-carbon 做 D：{task_analysis.final_level} 任务下未知配额新鲜度不授予充沛加分，"
                        + (
                            "L1 原文核对无需动用旗舰模型。"
                            if task_analysis.final_level == "L1"
                            else f"优先采纳本地裁决链靠前的 {d_route.model}，且本任务无需跨库源码旗舰分析。"
                        )
                    )
            elif d_route and r.model == "gpt-6.3-astra" and d_route.model != "gpt-6.3-astra" and not ex_r:
                why_not_notes.append(
                    f"为什么不用 gpt-6.3-astra 做 D：{task_analysis.final_level} 简单原文核对优先采用均衡档 {d_route.model}（暂定）；"
                    "若需保守旗舰把关可在卡片切换候补 gpt-6.3-astra。"
                )

    # Assemble roster rows matching PlaybookSpec stage order
    selected_by_stage: dict[str, RouteSpec | None] = {
        "analyst_a": a_route,
        "analyst_b": b_route,
        "analyst_c": None if c_skipped else c_route,
        "decision": d_route,
    }
    roster_out: list[dict[str, Any]] = []
    for st in playbook.stages:
        sid = st.stage_id
        if sid == "analyst_c" and c_skipped:
            roster_out.append(
                {
                    "stage_id": sid,
                    "title": st.title or sid,
                    "role_type": st.role_type,
                    "parallel_group": st.parallel_group,
                    "collect_from_group": st.collect_from_group,
                    "skipped": True,
                    "route_id": None,
                    "model": "skipped",
                    "family": "none",
                    "harness": "host",
                }
            )
            continue

        chosen_r = selected_by_stage.get(sid)
        dec_obj = stage_decisions.get(sid)
        if chosen_r is not None and dec_obj is not None:
            fb_ids = (
                d_fallback_ids[:2]
                if sid == "decision"
                else [
                    item.route.route_id
                    for item in dec_obj.ranked[1:]
                    if (not subscriptions_only or item.route.cost_mode == CostMode.SUBSCRIPTION_QUOTA)
                ][:2]
            )
            roster_out.append(
                {
                    "stage_id": sid,
                    "title": st.title or sid,
                    "role_type": st.role_type,
                    "parallel_group": st.parallel_group,
                    "collect_from_group": st.collect_from_group,
                    "skipped": False,
                    "route_id": chosen_r.route_id,
                    "account_id": chosen_r.account_id,
                    "model": chosen_r.model,
                    "family": chosen_r.family,
                    "harness": chosen_r.harness,
                    "tier": chosen_r.tier.value,
                    "score": dec_obj.ranked[0].score if dec_obj.ranked else 0.0,
                    "scarce_exemption": dec_obj.ranked[0].scarce_exemption if dec_obj.ranked else False,
                    "fallback_route_ids": fb_ids,
                    "qualification_status": d_qual_status if sid == "decision" else (
                        ana_ev_map[chosen_r.route_id]["status"] if chosen_r.route_id in ana_ev_map else "provisional"
                    ),
                    "visual_witness": ("multimodal" in chosen_r.capabilities) if task_analysis.d_requires_vision else None,
                }
            )
        else:
            roster_out.append(
                {
                    "stage_id": sid,
                    "title": st.title or sid,
                    "role_type": st.role_type,
                    "parallel_group": st.parallel_group,
                    "collect_from_group": st.collect_from_group,
                    "skipped": False,
                    "route_id": None,
                    "model": "unavailable",
                    "family": "none",
                    "harness": "none",
                    "requires_confirmation": True,
                    "confirmation_reason": (
                        dec_obj.confirmation_reason
                        if dec_obj and dec_obj.confirmation_reason
                        else ((chosen_ab or {}).get("unmet_code") or "no_eligible_candidate")
                    ),
                }
            )

    all_unknown_freshness = all(r.quota_freshness == QuotaFreshness.UNKNOWN.value for r, _ in base_eligible)
    top_d_candidates_view = [
        {
            "route_id": item.route.route_id,
            "model": item.route.model,
            "channel_label": _channel_display(config, item.route),
            "family": item.route.family,
            "tier": item.route.tier.value,
            "quota_tier": eff_t.value,
            "quota_pool_id": item.route.effective_quota_pool_id,
            "rank_index_or_score": item.score,
            "score_is_calibrated_blind_eval": ev["status"] == "calibrated",
            "breakdown": dict(item.breakdown),
            "evidence": ev,
        }
        for item, eff_t, ev in d_ranked_items[:3]
    ]

    d_rationale_zh = (
        f"无可用合格裁决模型（{d_conf_reason or '请检查配额或输入能力门槛'}）"
        if d_route is None
        else (
            f"先预留 {d_route.model}（{_channel_display(config, d_route)}，配额池 {d_route.effective_quota_pool_id}）担任独立裁决 D；"
            f"依据：{('手动锁定' if d_pin == d_route.route_id else 'D 裁决配置链偏好 + ' + '/'.join(task_analysis.adjudicator_required_capabilities) + ' 标签匹配')}，"
            f"资格状态：{d_qual_label_zh}。"
        )
    )

    ab_complementarity_zh = (
        "分析席未完整就绪，需补齐缺失能力或调整约束后确认。"
        if (a_route is None or b_route is None)
        else (
            f"A 席 {a_route.model}（{a_route.family}，{'/'.join(a_route.capabilities)}）与 "
            f"B 席 {b_route.model}（{b_route.family}，{'/'.join(b_route.capabilities)}）"
            f"{'跨家族独立作答同一完整问题' if a_route.family != b_route.family else '独立作答同一完整问题'}；"
            f"关注点覆盖：{'；'.join(task_analysis.analyst_focus_zh)}。"
        )
    )

    dossier: dict[str, Any] = {
        "scheduler_version": COUNCIL_SCHEDULER_VERSION,
        "taxonomy_version": task_analysis.taxonomy_version,
        "task_analysis": task_analysis.to_dict(),
        "d_reservation": {
            "route_id": d_route.route_id if d_route else None,
            "model": d_route.model if d_route else None,
            "channel_label": _channel_display(config, d_route) if d_route else None,
            "reserved_quota_pool_id": d_route.effective_quota_pool_id if d_route else None,
            "qualification_status": d_qual_status,
            "qualification_label_zh": d_qual_label_zh,
            "rationale_zh": d_rationale_zh,
            "evidence": d_ev,
            "backups": d_backups_detail,
            "top_candidates": top_d_candidates_view,
            "excluded": [
                {
                    "route_id": ex.route_id,
                    "reason": ex.reason,
                    "quota_pool_id": ex.quota_pool_id,
                    "quota_tier": ex.quota_tier,
                }
                for ex in d_excluded
            ],
        },
        "ab_allocation": {
            "analyst_a": (
                {
                    "route_id": a_route.route_id,
                    "model": a_route.model,
                    "family": a_route.family,
                    "tier": a_route.tier.value,
                    "quota_pool_id": a_route.effective_quota_pool_id,
                    "evidence": ana_ev_map.get(a_route.route_id),
                    "witness_note_zh": seat_witness_notes.get("analyst_a"),
                }
                if a_route
                else None
            ),
            "analyst_b": (
                {
                    "route_id": b_route.route_id,
                    "model": b_route.model,
                    "family": b_route.family,
                    "tier": b_route.tier.value,
                    "quota_pool_id": b_route.effective_quota_pool_id,
                    "evidence": ana_ev_map.get(b_route.route_id),
                    "witness_note_zh": seat_witness_notes.get("analyst_b"),
                }
                if b_route
                else None
            ),
            "pair_score": (chosen_ab or {}).get("pair_score"),
            "pair_breakdown": (chosen_ab or {}).get("pair_breakdown"),
            "complementarity_zh": ab_complementarity_zh,
            "same_complete_question_enforced": True,
        },
        "c_gate": {
            "enabled": not c_skipped,
            "route_id": c_route.route_id if (not c_skipped and c_route) else None,
            "model": c_route.model if (not c_skipped and c_route) else None,
            "proposal": c_proposal,
        },
        "budget_and_quota": {
            "subscriptions_only": subscriptions_only,
            "abundant_bonus_disabled_due_to_unknown_freshness": all_unknown_freshness,
            "savings_percentage_claimed": None,
            "status_zh": (
                "仅使用包月订阅池（不提前扣费）；所有候选实时余量新鲜度未知（unknown），已禁用充沛额度加分，不输出虚假节省比例。"
                if (subscriptions_only and all_unknown_freshness)
                else ("仅使用包月订阅池（预留为排班约束，不提前扣费）。" if subscriptions_only else "已允许按量候选参与。")
            ),
        },
        "why_not": why_not_notes,
        "pin_conflicts": pin_conflicts,
        "correlation_warnings": correlation_warnings,
        "unverified_and_unmet": list(
            dict.fromkeys(
                [
                    *(
                        [
                            f"裁决与领域分项质量尚无实测盲测样本（当前 0/{MIN_CALIBRATED_SAMPLES}，显示为「暂定」；历史 general 执行记录仅代表稳定性）"
                        ]
                        if not d_is_calibrated
                        else []
                    ),
                    *unmet_requirements,
                ]
            )
        ),
        "requires_qualification_approval": requires_qualification_approval,
    }

    return {
        "scheduler_version": COUNCIL_SCHEDULER_VERSION,
        "task_analysis": task_analysis,
        "roster": roster_out,
        "stage_decisions": stage_decisions,
        "dossier": dossier,
        "risk_notices": list(dict.fromkeys(risk_notices)),
        "requires_qualification_approval": requires_qualification_approval,
    }
