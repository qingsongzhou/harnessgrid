"""Text confirmation for hosts without a usable MCP Apps renderer."""

from __future__ import annotations

import fcntl
from typing import Any, Mapping

from .security import atomic_write_json, sha256_json


CHAT_TOOL = {
    "name": "hgrid_chat_plan",
    "description": (
        "Use action=mode to inspect interaction, mode=chat for invisible cards or mobile, "
        "mode=plugin only on explicit request to restore cards. Never confirms a task. "
        "For mobile or text conversations use create with plan (hgrid_plan arguments) to preview without a card. "
        "Show user_message. Use show for the same plan_id without changing interaction mode, edit to revise, cancel to discard. "
        "Confirm once on explicit execution approval. After requested edits, confirm the returned preview without asking again only for the exact approved lineup, unchanged scope, backups and costs. Otherwise present it and wait. "
        "Copy preview_id from that preview. Never silently refresh a stale approval. "
        "Set approve_metered only with separate explicit authorization for the listed charges."
    ),
    "inputSchema": {
        "type": "object", "required": ["action"], "additionalProperties": False,
        "properties": {
            "plan_id": {"type": "string"},
            "preview_id": {"type": "string"},
            "action": {"type": "string", "enum": ["create", "show", "edit", "cancel", "confirm", "mode"]},
            "mode": {"type": "string", "enum": ["chat", "plugin"]},
            "plan": {"type": "object", "required": ["goal", "workspace_path"],
                     "description": "Preview only. Same arguments as hgrid_plan without execute_defaults or request_id."},
            "workflow_mode": {"type": "string", "enum": ["relay", "council"]},
            "pinned_routes": {"type": "object", "additionalProperties": {"type": "string"}},
            "fallback_routes": {"type": "object", "additionalProperties": {
                "type": "array", "items": {"type": "string"}, "maxItems": 4}},
            "approve_metered": {"type": "boolean"},
        },
    },
}


def error(code, message):
    return {"ok": False, "error": code, "user_message": message}


def preview(plan):
    mode = plan.get("workflow_mode") or plan["playbook_id"]
    label = {"relay": "串行接力", "council": "并行议会", "custom": "自定义"}.get(mode, mode)
    if mode == "custom":
        label += "并行" if plan["workflow"].get("parallel") else "串行"
    lines = [f"待确认 · {label} · {plan['plan_id']} v{plan['plan_revision']}",
             f"目标：{plan['goal']}", f"工作区：{plan['workspace_path']}"]
    if plan.get("check_command"):
        lines.append(f"验证命令：{plan['check_command']}")
    dossier = plan.get("council_dossier")
    if isinstance(dossier, Mapping):
        ta = dossier.get("task_analysis") or {}
        lines.append(
            f"任务分析：{ta.get('primary_label_zh', ta.get('primary_category', '通用'))} · "
            f"难度 {ta.get('final_level', 'L1')}"
        )
        epu = ta.get("epu") or {}
        epu_hits = [
            *(epu.get("reasons", {}).get("E") or ()),
            *(epu.get("reasons", {}).get("P") or ()),
            *(epu.get("reasons", {}).get("U") or ()),
        ]
        if epu_hits:
            lines.append("分级依据：" + "；".join(epu_hits))
        d_res = dossier.get("d_reservation") or {}
        if d_res.get("rationale_zh"):
            lines.append("裁决席 D 依据：" + str(d_res["rationale_zh"]))
        ab_alloc = dossier.get("ab_allocation") or {}
        if ab_alloc.get("complementarity_zh"):
            lines.append("A/B 互补分工：" + str(ab_alloc["complementarity_zh"]))
        c_gate = dossier.get("c_gate") or {}
        c_prop = c_gate.get("proposal")
        lines.append("C 席状态：" + ("开启" if c_gate.get("enabled") else "关闭"))
        if isinstance(c_prop, Mapping) and not c_gate.get("enabled"):
            lines.append("C 席缺口建议：" + str(c_prop.get("incremental_cost_notice_zh") or ""))
        bq = dossier.get("budget_and_quota") or {}
        if bq.get("status_zh"):
            lines.append("预算与配额：" + str(bq["status_zh"]))
        unmet = dossier.get("unverified_and_unmet") or []
        if unmet:
            lines.append("未验证与待补项：" + "；".join(str(u) for u in unmet))
        if ta.get("single_route_hint"):
            lines.append("提示：" + str(ta["single_route_hint"]))
    elif (plan.get("recommendation") or {}).get("summary_zh"):
        lines.append("任务分析：" + plan["recommendation"]["summary_zh"])
    costs = plan["route_cost_modes"]
    metered = []

    def display(route):
        if not route:
            return "待选择"
        name = route.rsplit(":", 1)[-1]
        if costs.get(route) == "metered_api":
            metered.append(route)
            return f"{name}（按量计费，{route}）"
        return f"{name}（{route.split(':')[2]}）" if route.count(":") >= 3 else name

    shared = {}
    seat_routes = {}
    for row in plan["roster"]:
        primary = plan.get("pinned_routes", {}).get(row["stage_id"], row.get("route_id"))
        if plan.get("council_dossier") and primary and primary != "__skip__":
            shared.setdefault(row.get("model") or primary.rsplit(":", 1)[-1], []).append(row["stage_id"])
        if primary == "__skip__" or (row.get("skipped") and not primary):
            detail = "跳过"
            seat_routes[row["stage_id"]] = []
        else:
            seat_routes[row["stage_id"]] = [primary, *(r for r in row.get("fallback_route_ids", []) if r != primary)]
            detail = display(primary)
            backups = [display(r) for r in row.get("fallback_route_ids", []) if r != primary]
            detail += "，替补 " + (" → ".join(backups) or "无")
        lines.append(f"{row['stage_id']} · {detail}")
    for model, seats in shared.items():
        if len(seats) > 1:
            lines.append(f"{'、'.join(seats)} 使用同一模型 {model}，独立上下文，判断仍可能相关。")
    lines.extend(s.replace("在卡片手动确认", "在对话中确认") for s in plan.get("risk_notices", []))
    if metered:
        lines.append("包含按量计费模型，需明确授权费用。")
    lines.append("尚未执行。可回复确认执行、调整席位模型或替补、切换模式、取消。")
    return {"ok": True, "view": "plan", "interaction": "chat", "plan_id": plan["plan_id"],
            "task_id": plan["task_id"], "plan_revision": plan["plan_revision"],
            "preview_id": sha256_json(plan)[:32], "requires_metered_approval": bool(metered),
            "user_message": "\n".join(lines), "routes": costs, "seat_routes": seat_routes}


def handle_chat(server, args: Mapping[str, Any]):
    action = args.get("action")
    if action == "create":
        draft = args.get("plan")
        if (set(args) != {"action", "plan"} or not isinstance(draft, dict)
                or {"execute_defaults", "request_id"} & draft.keys()
                or not all(isinstance(draft.get(k), str) and draft[k].strip() for k in ("goal", "workspace_path"))):
            return error("invalid_chat_request", "请提供任务目标和工作区，仅生成预览。")
        result = server._call_tool("hgrid_plan", draft)
        if result.get("ok") and result.get("interaction") != "chat":
            return handle_chat(server, {"action": "show", "plan_id": result["plan_id"]})
        return result
    pid = args.get("plan_id")
    allowed = {"show": set(), "edit": {"workflow_mode", "pinned_routes", "fallback_routes"},
               "cancel": set(), "confirm": {"approve_metered"}}
    if (not isinstance(pid, str) or not isinstance(action, str) or action not in allowed
            or set(args) - {"plan_id", "action", "preview_id"} - allowed[action]):
        return error("invalid_chat_request", "请分别提交修改和确认。")
    ctl = server.control
    if not ctl.load_plan(pid):
        return error("plan_not_found", "找不到排班，请重新预览。")
    path = ctl.engine.runs_dir / "_plans"
    with (path / f"{pid}.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        plan = ctl.load_plan(pid)
        if not plan or plan.get("cancelled"):
            return error("plan_cancelled", "排班已取消，请重新预览。")
        if (not all(plan.get(k) for k in ("plan_revision", "task_id", "goal_digest", "config_digest"))
                or not isinstance(plan.get("route_cost_modes"), dict)
                or set(plan.get("available_route_ids", [])) - plan["route_cost_modes"].keys()):
            return error("incomplete_identity", "旧排班缺少确认信息，请重新生成。")
        view = preview(plan)
        if action != "show" and args.get("preview_id") != view["preview_id"]:
            return error("stale_chat_preview", "目标或排班版本不匹配，请重新展示并确认。")
        if action != "confirm" and (ctl.state_db.get_plan_confirmation(pid) is not None
                                    or (path / f"{pid}.launch.json").exists()):
            return error("plan_already_confirmed", f"排班已确认，请查询任务 {plan['task_id']} 的状态。")
        if action == "cancel":
            atomic_write_json(path / f"{pid}.json", {**plan, "cancelled": True})
            return {"ok": True, "plan_id": pid, "status": "cancelled", "user_message": "已取消排班，未启动任务。"}
        if action != "confirm":
            ok, code, msg, _ = ctl.validate_plan_confirmation(plan)
            if not ok:
                return error(code, msg)
        if action == "show":
            return view
        if action == "edit":
            return edit(ctl, plan, args)
        if view["requires_metered_approval"] and args.get("approve_metered") is not True:
            return error("metered_approval_required", "请明确授权按量计费或改选订阅模型。")
        launch = {key: plan[key] for key in ("plan_id", "task_id", "plan_revision", "goal_digest", "config_digest")}
    # The shared launcher rechecks the snapshot under its own lock and replays receipts.
    result = server._call_tool("hgrid_ui_execute_plan", launch, chat_snapshot=plan)
    if result.get("task_id") and result.get("ok", True):
        note = "已确认过，未重复启动" if result.get("replayed") else "已受理"
        result = {**result, "user_message": f"任务 {result['task_id']} {note}，请查询进度和最终结果。"}
    return result


def edit(ctl, plan, args):
    pid = plan["plan_id"]
    pins, backups = args.get("pinned_routes", {}), args.get("fallback_routes", {})
    if "workflow_mode" in args:
        mode = args["workflow_mode"]
        if mode not in ("relay", "council") or pins or backups:
            return error("invalid_mode_edit", "请先切换模式，再按新席位选模。")
        result = ctl._recompute_plan_locked(pid, workflow_mode=mode)
        return preview(ctl.load_plan(pid)) if result.get("ok") else result
    if (not isinstance(pins, dict) or not isinstance(backups, dict) or not (pins or backups)
            or any(not isinstance(r, str) for r in pins.values())):
        return error("invalid_selection", "请指定席位与候选模型。")
    merged = {**plan["pinned_routes"], **pins}
    try:
        if not ctl.validate_plan_pins(plan, merged)[0]:
            raise ValueError
        primaries, chains = ctl.confirm_plan_routes(plan, merged, backups)
        if any(sid not in chains and backups[sid] != [] for sid in backups):
            raise ValueError
    except ValueError:
        return error("invalid_selection", "席位、主选或替补无效，请从本次候选中重新选择。")
    routes = {r.route_id: r for r in ctl.state_db.list_routes()}
    for row in plan["roster"]:
        sid = row["stage_id"]
        if sid not in primaries:
            continue
        rid = primaries[sid]
        row.update(route_id=rid, skipped=rid == "__skip__", fallback_route_ids=chains.get(sid, [])[1:])
        if sid in pins:
            row["selection_mode"] = "pinned"
            route = routes.get(rid)
            row.update(model=route.model if route else None, harness=route.harness if route else None,
                       family=route.family if route else None, account_id=route.account_id if route else None,
                       channel_label=ctl._channel_label(route.harness, route.account_id) if route else None)
    plan.update(pinned_routes=merged, plan_revision=plan["plan_revision"] + 1)
    if plan.get("playbook_id") == "council_decision":
        # The preview's decision record fixes capabilities and pool identities.
        # confirm_plan_routes above separately checks live eligibility and billing.
        from .workflow.replay import _route_from_snapshot

        record = ctl.state_db.get_decision_record(plan.get("decision_record_id")) or {}
        snapshot = record.get("replay_snapshot") or {}
        frozen = {r.route_id: r for r in map(_route_from_snapshot, snapshot.get("candidates", []))}
        if any(rid not in frozen for chain in chains.values() for rid in chain):
            return error("stale_chat_preview", "候选快照不可用，请重新生成预览。")
        plan["council_comparison"] = None
        dossier = plan.get("council_dossier")
        if dossier and "decision" in chains:
            dossier.pop("offline_comparison", None)
            primary, *alternates = (frozen[rid] for rid in chains["decision"])
            pool = primary.effective_quota_pool_id
            old = dossier.get("d_reservation") or {}
            if primary.route_id != old.get("route_id"):
                old = dossier["d_reservation"] = dict(
                    route_id=primary.route_id, model=primary.model, reserved_quota_pool_id=pool,
                    qualification_status="pending_human_approval",
                    rationale_zh=f"用户指定 {primary.model}，请复核裁决资格及额度。")
                dossier["requires_qualification_approval"] = True
            details = {b["route_id"]: b for b in old.get("backups", [])}
            old["backups"] = []
            for r in alternates:
                same = r.effective_quota_pool_id == pool
                old["backups"].append(details.get(r.route_id) or dict(
                    route_id=r.route_id, model=r.model, quota_pool_id=r.effective_quota_pool_id,
                    pool_independence="shared_pool_with_primary" if same else "independent_pool",
                    pool_note_zh="与主选共享配额池" if same else "独立配额池"))
            dossier["c_gate"] = {"enabled": "analyst_c" in chains}
            if {"analyst_a", "analyst_b"}.intersection(pins):
                allocation = dossier["ab_allocation"]
                notes = []
                for sid, label in (("analyst_a", "A"), ("analyst_b", "B")):
                    route = frozen[chains[sid][0]] if chains.get(sid) else None
                    if not route:
                        allocation[sid] = None
                        continue
                    notes.append(f"{label} 席 {route.model}（{route.family}，{'/'.join(route.capabilities)}）")
                    if route.route_id != (allocation.get(sid) or {}).get("route_id"):
                        allocation[sid] = dict(route_id=route.route_id, model=route.model, family=route.family,
                                               tier=route.tier.value, quota_pool_id=route.effective_quota_pool_id)
                allocation.update(pair_score=None, pair_breakdown=None, complementarity_zh=(
                    " 与 ".join(notes) + "独立回答同一完整问题，交叉核对证据与反例。"
                    if len(notes) == 2 else "分析席未完整就绪，请补齐独立分析席。"))
            dossier["confirmed_routes"] = chains
    atomic_write_json(ctl.engine.runs_dir / "_plans" / f"{pid}.json", plan)
    return preview(plan)
