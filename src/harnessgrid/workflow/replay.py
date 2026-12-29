"""Offline deterministic replay for sanitized HarnessGrid decision snapshots (P1-6)."""

from __future__ import annotations

import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ..config import parse_config_mapping
from ..contracts import CostMode, ModelTier, QuotaTier, RouteSpec, StageRequirement
from ..router.selector import SELECTOR_RULE_VERSION, SelectionDecision, SmartSelector
from ..router.state_db import StateDB
from .engine import WorkflowEngine
from .planner import PLANNER_RULE_VERSION, preferred_tier_for_task, safe_plan_workflow
from .playbooks import build_effective_playbook


def _parse_iso_utc(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(timezone.utc)
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return datetime.now(timezone.utc)


def _route_from_snapshot(item: Mapping[str, Any]) -> RouteSpec:
    return RouteSpec(
        node=str(item.get("node", "local")),
        harness=str(item.get("harness", "mock")),
        account_id=str(item.get("account_id", "default")),
        family=str(item.get("family", "generic")),
        model=str(item.get("model", "default")),
        tier=ModelTier(str(item.get("tier", "balanced"))),
        capabilities=tuple(str(c) for c in (item.get("capabilities") or ("backend_code",))),
        cost_mode=CostMode(str(item.get("cost_mode", "subscription_quota"))),
        source=str(item.get("source", "snapshot")),
        usable=bool(item.get("usable", True)),
        quota_tier=QuotaTier(str(item.get("quota_tier", "standard"))),
        quota_pool_id=str(item.get("quota_pool_id", "")),
        quota_source=str(item.get("quota_source", "static_rule")),
        quota_freshness=str(item.get("quota_freshness", "unknown")),
        remaining_fraction=(
            float(item["remaining_fraction"]) if item.get("remaining_fraction") is not None else None
        ),
        quota_observed_at=str(item["quota_observed_at"]) if item.get("quota_observed_at") else None,
        quota_reset_at=str(item["quota_reset_at"]) if item.get("quota_reset_at") else None,
    )


def replay_decision_snapshot(record: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministically replay a sanitized decision record completely offline.

    Uses an ephemeral temporary SQLite store so production state is never mutated,
    and performs zero network, CLI, or LLM calls.
    """
    snapshot = record.get("replay_snapshot")
    if not isinstance(snapshot, Mapping):
        return {
            "ok": False,
            "reproducible": False,
            "error": "missing_replay_snapshot",
        }

    eval_dt = _parse_iso_utc(snapshot.get("evaluated_at") or record.get("created_at"))
    cfg_raw = snapshot.get("config") or {"version": 1, "routing": {"auto_discover_harnesses": False}}
    cfg = parse_config_mapping(cfg_raw)

    with tempfile.TemporaryDirectory(prefix="hgrid_replay_") as tmp:
        db = StateDB(Path(tmp) / "state")
        routes = [_route_from_snapshot(r) for r in (snapshot.get("candidates") or ()) if isinstance(r, Mapping)]
        if routes:
            db.upsert_routes_batch(routes)
        for pool_id, ps in (snapshot.get("pool_states") or {}).items():
            if isinstance(ps, Mapping):
                db.upsert_quota_pool_state(
                    quota_pool_id=str(pool_id),
                    hysteresis_state=str(ps.get("hysteresis_state", "normal")),
                    remaining_fraction=ps.get("remaining_fraction"),
                    observed_at=ps.get("observed_at"),
                    reset_at=ps.get("reset_at"),
                    exhausted=bool(ps.get("exhausted", False)),
                    quota_source=str(ps.get("quota_source", "static_rule")),
                    degrade_reason=ps.get("degrade_reason"),
                )
        for scope_key, cd in (snapshot.get("cooldowns") or {}).items():
            if isinstance(cd, Mapping) and cd.get("reset_at"):
                db.set_cooldown(
                    str(scope_key),
                    failure_class=str(cd.get("failure_class", "rate_limit_429")),
                    reason=str(cd.get("reason", "replayed_cooldown")),
                    reset_at=str(cd["reset_at"]),
                )
        for item in snapshot.get("scoreboard") or ():
            if isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[1], Mapping):
                rid, st = str(item[0]), item[1]
                with db.write_tx() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO route_scoreboard "
                        "(route_id, task_category, success_count, repair_needed_count, rate_limit_count, avg_duration_ms, updated_at) "
                        "VALUES (?, 'general', ?, ?, ?, ?, ?)",
                        (
                            rid,
                            int(st.get("success_count", 0)),
                            int(st.get("repair_needed_count", 0)),
                            int(st.get("rate_limit_count", 0)),
                            float(st.get("avg_duration_ms", 0.0)),
                            eval_dt.isoformat(timespec="seconds"),
                        ),
                    )
        for ev in snapshot.get("seat_evaluations") or ():
            if isinstance(ev, Mapping) and ev.get("model_version") and ev.get("harness"):
                db.upsert_seat_capability_evaluation(
                    model_version=str(ev["model_version"]),
                    harness=str(ev["harness"]),
                    task_category=str(ev.get("task_category", "general")),
                    seat_role=str(ev.get("seat_role", "adjudicator")),
                    sample_count=int(ev.get("sample_count", 0)),
                    last_evaluated_at=ev.get("last_evaluated_at"),
                    mean_score=ev.get("mean_score"),
                    score_lower=ev.get("score_lower"),
                    score_upper=ev.get("score_upper"),
                    subscores=ev.get("subscores"),
                    critical_errors=int(ev.get("critical_errors", 0)),
                    evidence_source=str(ev.get("evidence_source", "blind_eval")),
                )

        # Replay planner if goal_text_sanitized is present
        goal_text = str(snapshot.get("goal_sanitized") or "")
        planner_inputs = snapshot.get("planner_inputs") or {}
        playbook_id = str(snapshot.get("playbook_id", "code_strict"))
        workflow = snapshot.get("workflow")
        eff_host_mode = planner_inputs.get("host_mode_hint")
        if eff_host_mode is None and (
            playbook_id == "council_decision"
            or (isinstance(workflow, Mapping) and workflow.get("workflow_mode") == "council")
        ):
            eff_host_mode = "council"
        replayed_plan = None
        if goal_text or planner_inputs:
            replayed_plan = safe_plan_workflow(
                goal_text,
                design_context="present" if planner_inputs.get("has_design_context") else None,
                check_command=planner_inputs.get("check_command"),
                pinned_routes=planner_inputs.get("pinned_routes"),
                host_mode_hint=eff_host_mode,
                host_profile_hint=planner_inputs.get("host_profile_hint"),
                skip_c=bool(planner_inputs.get("skip_c", True)),
            )

        # Replay per-stage route selection using the shared WorkflowEngine roster builder
        playbook = build_effective_playbook(playbook_id, **(workflow or {}))
        pinned_routes = dict(snapshot.get("pinned_routes") or {})
        strategy_override = snapshot.get("strategy_override")
        subscriptions_only = bool(snapshot.get("subscriptions_only", True))

        replayed_stages: dict[str, Any] = {}
        if playbook.playbook_id == "council_decision":
            eng = WorkflowEngine(cfg, db)
            stage_decs: dict[str, SelectionDecision] = {}
            roster = eng._build_execution_roster(
                playbook,
                pinned_routes=pinned_routes,
                strategy_override=strategy_override,
                has_frozen_design=bool((snapshot.get("planner_inputs") or {}).get("has_design_context")),
                subscriptions_only=subscriptions_only,
                now_dt=eval_dt,
                decision_collector=stage_decs,
                goal=goal_text,
                provided_inputs=snapshot.get("provided_inputs"),
            )
            for st in playbook.stages:
                row = next((r for r in roster if r["stage_id"] == st.stage_id), None)
                if row and row.get("skipped"):
                    replayed_stages[st.stage_id] = {"skipped": True, "primary_route_id": None}
                elif st.stage_id in stage_decs:
                    replayed_stages[st.stage_id] = stage_decs[st.stage_id].to_audit_dict()
                else:
                    replayed_stages[st.stage_id] = {"skipped": False, "primary_route_id": None, "fallback_route_ids": []}
        else:
            selector = SmartSelector(cfg, db)
            pool = [
                r
                for r in db.list_routes(only_usable=True)
                if (not subscriptions_only or r.cost_mode == CostMode.SUBSCRIPTION_QUOTA)
            ]
            group_families: dict[str, list[str]] = {}
            planned_impl_families: list[str] = []
            used_accounts: list[str] = []

            for st in playbook.stages:
                pin = pinned_routes.get(st.stage_id)
                if pin == "__skip__":
                    replayed_stages[st.stage_id] = {"skipped": True, "primary_route_id": None}
                    continue
                ex_fams: list[str] = []
                if st.parallel_group and st.diversify_within_group and not pin:
                    ex_fams.extend(group_families.get(st.parallel_group, ()))
                elif st.role_type == "verifier" and not pin:
                    ex_fams.extend(planned_impl_families)
                avoid_accs = tuple(used_accounts) if not pin else ()
                req = StageRequirement(
                    stage_id=st.stage_id,
                    role_type=st.role_type,
                    write_mode=st.write_mode,
                    required_capabilities=st.required_capabilities,
                    preferred_tier=preferred_tier_for_task(
                        st, snapshot.get("complexity", "standard"), strategy_override or cfg.routing.strategy
                    ),
                    exclude_families=tuple(ex_fams),
                    pinned_route_id=pin,
                    parallel_group=st.parallel_group,
                    collect_from_group=st.collect_from_group,
                    diversify_within_group=st.diversify_within_group,
                    avoid_accounts=avoid_accs,
                    title=st.title,
                )
                dec = selector.select_routes(
                    req,
                    candidates=pool,
                    strategy_override=strategy_override,
                    now_dt=eval_dt,
                    allow_metered=not subscriptions_only,
                )
                if dec.ranked:
                    top = dec.ranked[0].route
                    if top.account_id and top.account_id not in used_accounts:
                        used_accounts.append(top.account_id)
                    if st.parallel_group and top.family not in group_families.setdefault(st.parallel_group, []):
                        group_families[st.parallel_group].append(top.family)
                    if st.write_mode == "sandbox_write" and top.family not in planned_impl_families:
                        planned_impl_families.append(top.family)
                replayed_stages[st.stage_id] = dec.to_audit_dict()

    # Compare recorded vs replayed
    diffs: list[dict[str, Any]] = []
    recorded_mode = record.get("recommended_mode")
    recorded_profile = record.get("recommended_profile")
    if replayed_plan is not None and snapshot.get("planner_auto_applied", True):
        if recorded_mode and replayed_plan["mode"] != recorded_mode:
            diffs.append({"field": "recommended_mode", "recorded": recorded_mode, "replayed": replayed_plan["mode"]})
        if recorded_profile and recorded_profile != "custom_relay" and replayed_plan["profile"] != recorded_profile:
            diffs.append({"field": "recommended_profile", "recorded": recorded_profile, "replayed": replayed_plan["profile"]})

    recorded_stages = record.get("stage_decisions") or {}
    for sid, rec_st in recorded_stages.items():
        if not isinstance(rec_st, Mapping):
            continue
        rep_st = replayed_stages.get(sid)
        if rep_st is None:
            diffs.append({"field": f"stage.{sid}", "recorded": "present", "replayed": "missing"})
            continue
        if rec_st.get("primary_route_id") != rep_st.get("primary_route_id"):
            diffs.append({
                "field": f"stage.{sid}.primary_route_id",
                "recorded": rec_st.get("primary_route_id"),
                "replayed": rep_st.get("primary_route_id"),
            })
        if rec_st.get("fallback_route_ids") != rep_st.get("fallback_route_ids"):
            diffs.append({
                "field": f"stage.{sid}.fallback_route_ids",
                "recorded": rec_st.get("fallback_route_ids"),
                "replayed": rep_st.get("fallback_route_ids"),
            })

    return {
        "ok": True,
        "reproducible": len(diffs) == 0,
        "rule_version": f"{PLANNER_RULE_VERSION}+{SELECTOR_RULE_VERSION}",
        "recorded_rule_version": record.get("rule_version"),
        "record_id": record.get("record_id"),
        "plan_id": record.get("plan_id"),
        "recorded_mode": recorded_mode,
        "replayed_mode": replayed_plan["mode"] if replayed_plan else recorded_mode,
        "recorded_profile": recorded_profile,
        "replayed_profile": replayed_plan["profile"] if replayed_plan else recorded_profile,
        "diffs": diffs,
        "stage_results": replayed_stages,
    }
