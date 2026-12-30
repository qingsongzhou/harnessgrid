"""Human-friendly bilingual (EN / ZH) dual-tone event translator for Studio GUI and assistant surfaces."""

from __future__ import annotations

import os
from typing import Any, Mapping, Sequence

from ..contracts import ClassifiedFailure, FailureBucket

ROLE_LABELS: dict[str, dict[str, str]] = {
    "zh": {
        "architect": "架构/规划",
        "implementer": "构建/实现",
        "verifier": "跨家族验收",
        "adjudicator": "独立裁决",
        "deterministic_gate": "自动验收门禁",
    },
    "en": {
        "architect": "Architecture / Plan",
        "implementer": "Build / Implement",
        "verifier": "Cross-Family Verify",
        "adjudicator": "Independent Adjudicator",
        "deterministic_gate": "Automated Gate",
    },
}

# Backwards-compatible alias
ROLE_LABELS_CN = ROLE_LABELS["zh"]


def resolve_locale(locale: str | None = None) -> str:
    """Resolve active UI/event language ('en' or 'zh').

    Priority: explicit argument -> HGRID_LANG env -> LC_ALL / LANG env -> 'en'.
    """
    raw = (
        locale
        or os.environ.get("HGRID_LANG")
        or os.environ.get("LC_ALL")
        or os.environ.get("LANG")
        or ""
    ).strip().lower()
    if raw.startswith("zh"):
        return "zh"
    if raw.startswith("en"):
        return "en"
    return "en"


def _is_zh(locale: str | None = None) -> bool:
    return resolve_locale(locale) == "zh"


def humanize_execution_plan(
    playbook_id: str,
    title: str,
    roster: Sequence[Mapping[str, Any]],
    *,
    locale: str | None = None,
) -> str:
    """Format a clear upfront collaboration roster showing parallel vs synthesis/serial assignments."""
    zh = _is_zh(locale)
    lines = [
        f"【HarnessGrid 协作排班｜{playbook_id}（{title}）】"
        if zh
        else f"[HarnessGrid Collaboration Roster | {playbook_id} ({title})]"
    ]
    parallel_groups: dict[str, list[Mapping[str, Any]]] = {}
    serial_items: list[Mapping[str, Any]] = []
    for item in roster:
        pg = item.get("parallel_group")
        if pg:
            parallel_groups.setdefault(str(pg), []).append(item)
        else:
            serial_items.append(item)

    for grp, members in parallel_groups.items():
        active_members = [m for m in members if not m.get("skipped")]
        parts = [f"{m['stage_id']}={m['model']} ({m['harness']})" for m in active_members]
        if zh:
            lines.append(f"- 并行独立决策（{grp}，互不干扰）：{' | '.join(parts)}")
        else:
            lines.append(f"- Parallel independent analysis ({grp}, blind): {' | '.join(parts)}")

    role_map = ROLE_LABELS["zh" if zh else "en"]
    for item in serial_items:
        stage_id = str(item["stage_id"])
        if item.get("skipped"):
            lines.append(
                f"- {stage_id}：沿用已冻结设计（跳过）"
                if zh
                else f"- {stage_id}: reusing frozen design (skipped)"
            )
            continue
        if item.get("collect_from_group"):
            label = (
                f"综合决策（汇总 {item['collect_from_group']}）"
                if zh
                else f"Final synthesis (from {item['collect_from_group']})"
            )
        else:
            label = role_map.get(str(item.get("role_type", "")), stage_id)
        if zh:
            lines.append(f"- {label}（{stage_id}）：{item['model']} ({item['harness']})")
        else:
            lines.append(f"- {label} ({stage_id}): {item['model']} ({item['harness']})")

    return "\n".join(lines)


def humanize_council_fanout(
    count: int,
    assigned_labels: Sequence[str],
    *,
    locale: str | None = None,
) -> str:
    if _is_zh(locale):
        return f"正在并行启动 {count} 位独立专家各自盲审分析（互不干扰）：{'、'.join(assigned_labels)}…"
    return f"Launching {count} independent blind analysts in parallel: {', '.join(assigned_labels)}..."


def humanize_quorum_insufficient(
    succeeded_count: int,
    total_count: int,
    *,
    locale: str | None = None,
) -> str:
    if _is_zh(locale):
        return f"并行分析未达到最低法定人数（成功 {succeeded_count}/{total_count}），任务已停止。请查看 stage_errors.log。"
    return f"Parallel analysis fell below minimum quorum ({succeeded_count}/{total_count} succeeded); task halted. See stage_errors.log."


def humanize_frozen_design_skipped(*, locale: str | None = None) -> str:
    if _is_zh(locale):
        return "已直接沿用主会话确认的冻结设计方案，跳过重复规划。"
    return "Reusing frozen design from host session; skipping redundant planning stage."


def humanize_waiting_quota(task_id: str = "<task_id>", *, locale: str | None = None) -> str:
    if _is_zh(locale):
        return f"任务已暂停，不会自动重试。额度恢复后请运行 hgrid resume {task_id}。"
    return f"Paused without automatic retries. Once quota is available, run hgrid resume {task_id}."


def humanize_task_headline(goal_excerpt: str, *, checks_run: bool = False, locale: str | None = None) -> str:
    goal_excerpt = " ".join(goal_excerpt.split())
    if len(goal_excerpt) > 160:
        goal_excerpt = goal_excerpt[:160].rsplit(" ", 1)[0] + "…"
    if not checks_run:
        return (f"已完成「{goal_excerpt}」，未运行自动检查" if _is_zh(locale)
                else f"Completed '{goal_excerpt}' (no automated checks run)")
    if _is_zh(locale):
        return f"已完成「{goal_excerpt}」并通过全部自动验收门禁"
    return f"Completed '{goal_excerpt}' and passed all automated verification gates"


def humanize_task_ready(headline: str, *, locale: str | None = None) -> str:
    if _is_zh(locale):
        return f"{headline}。你可以在收件箱预览成果并一键采纳。"
    return f"{headline}. Preview deliverables and apply with one click."


def humanize_applied(*, locale: str | None = None) -> str:
    if _is_zh(locale):
        return "已安全采纳本次成果到你的目标目录（随时支持一键时光机撤回）。"
    return "Safely applied verified changes to target workspace (one-click rollback available anytime)."


def humanize_rolled_back(*, locale: str | None = None) -> str:
    if _is_zh(locale):
        return "已通过时光机一键撤回改动，目标目录已完整恢复到任务前状态。"
    return "Reverted changes via time-machine rollback; target workspace restored to exact pre-task state."


def humanize_stage_start(
    stage_id: str,
    role_type: str,
    model: str,
    family: str,
    *,
    locale: str | None = None,
) -> str:
    zh = _is_zh(locale)
    role_label = ROLE_LABELS["zh" if zh else "en"].get(role_type, stage_id)
    if zh:
        return f"正在由「{role_label}」（{family} / {model}）执行阶段 {stage_id}…"
    return f"Running stage {stage_id} via {role_label} ({family} / {model})..."


def humanize_stage_completed(
    stage_id: str,
    model: str,
    family: str,
    duration_ms: int,
    *,
    locale: str | None = None,
) -> str:
    sec = duration_ms / 1000.0
    if _is_zh(locale):
        return f"阶段 {stage_id} 已完成（{family} / {model}，耗时 {sec:.1f}s）。"
    return f"Stage {stage_id} completed ({family} / {model}, {sec:.1f}s)."


def humanize_stage_failed(
    stage_id: str,
    model: str,
    family: str,
    error_code: str,
    stderr_excerpt: str = "",
    *,
    locale: str | None = None,
) -> str:
    if _is_zh(locale):
        detail = f"：{stderr_excerpt[:160]}" if stderr_excerpt else ""
        return f"阶段 {stage_id} 执行失败（{family} / {model}，{error_code}{detail}）。"
    detail = f": {stderr_excerpt[:160]}" if stderr_excerpt else ""
    return f"Stage {stage_id} failed ({family} / {model}, {error_code}{detail})."


_DECISION_ERRORS = {
    "missing_or_invalid_outcome": ("缺少有效的 OUTCOME", "missing or invalid OUTCOME"),
    "conflicting_outcomes": ("结论相互冲突", "conflicting outcomes"),
    "unsupported_adopted_seat": ("采纳了缺席席位", "adopted an unavailable seat"),
    "unavailable_seat_cited": ("引用了缺席席位", "cited an unavailable seat"),
    "insufficient_synthesized_seats": ("关键依据需引用至少两份有效报告", "cite two available reports in the evidence"),
    "missing_basis_seat_citation": ("关键依据未引用所采纳的报告", "missing citation for the adopted report"),
    "missing_counterevidence": ("缺少具体反证", "missing counterevidence"),
    "missing_evidence_checklist": ("缺少补证清单", "missing evidence checklist"),
}


def humanize_adjudication_resume(task_id: str, *, locale: str | None = None) -> str:
    if _is_zh(locale):
        return f"核对裁决后可用 hgrid resume {task_id} 复用有效报告，继续裁决。"
    return f"Review the verdict, then run hgrid resume {task_id} to reuse valid reports and retry adjudication."


def humanize_invalid_review(
    stage_id: str,
    reason_code: str = "empty_review",
    *,
    invalid_reasons: Sequence[str] = (),
    locale: str | None = None,
) -> str:
    if reason_code == "invalid_adjudication":
        zh = _is_zh(locale)
        messages = []
        for reason in invalid_reasons:
            code, _, field = reason.partition(":")
            if code == "missing_field":
                messages.append(f"缺少「{field}」" if zh else f"missing {field}")
            elif code == "placeholder_field":
                messages.append(f"「{field}」缺少具体内容" if zh else f"incomplete {field}")
            elif code in _DECISION_ERRORS:
                messages.append(_DECISION_ERRORS[code][0 if zh else 1])
        details = ("，" if zh else ", ").join(dict.fromkeys(messages))
        if zh:
            return "已收到汇总裁决，" + (details or "格式校验未通过") + "。"
        return "Adjudication received. " + (details[:1].upper() + details[1:] if details else "Format validation failed") + "."
    if _is_zh(locale):
        if reason_code == "pending_roster_review":
            return f"阶段 {stage_id} 仍在等待排班确认，未给出有效结论。"
        if reason_code == "preamble_only_review":
            return f"阶段 {stage_id} 仅返回开场白，未收到有效评审，已从汇总人数中剔除。"
        if reason_code == "incomplete_review":
            return f"阶段 {stage_id} 声明评审未完成或未读取指定材料，未收到有效评审，已从汇总人数中剔除。"
        return f"阶段 {stage_id} 返回空内容，未收到有效评审，已从汇总人数中剔除。"
    if reason_code == "pending_roster_review":
        return f"Stage {stage_id} returned a pending roster instead of a completed report."
    if reason_code == "preamble_only_review":
        return f"Stage {stage_id} returned only an opening preamble (no valid review); excluded from quorum."
    if reason_code == "incomplete_review":
        return f"Stage {stage_id} returned an incomplete review without reading the specified sources; excluded from quorum."
    return f"Stage {stage_id} returned an empty response (no valid review); excluded from quorum."


def humanize_quorum_degraded(
    succeeded_ids: Sequence[str],
    failed_items: Sequence[Mapping[str, Any]],
    *,
    locale: str | None = None,
) -> str:
    sep = "、" if _is_zh(locale) else ", "
    absent = sep.join(
        f"{f['stage_id']}({f.get('model', '?')}: {f.get('error_code', 'failed')})"
        for f in failed_items
    )
    if _is_zh(locale):
        return (
            f"并行专家席位触发法定人数降级：已完成 {', '.join(succeeded_ids)}，"
            f"缺席 {absent}；将基于已完成的 {len(succeeded_ids)} 份独立报告继续综合决策。"
        )
    return (
        f"Parallel council quorum degraded: completed {', '.join(succeeded_ids)}, "
        f"absent {absent}; proceeding to synthesis with {len(succeeded_ids)} independent reports."
    )


def humanize_failover(
    failed_route_id: str,
    next_route_id: str | None,
    failure: ClassifiedFailure,
    *,
    locale: str | None = None,
) -> str:
    if _is_zh(locale):
        if next_route_id:
            return (
                f"当前 AI 通道 {failed_route_id} 暂时不可用（{failure.code}），将尝试替补 {next_route_id}。"
            )
        return f"所有可用 AI 通道当前均处于冷却或限流状态（{failure.code}），正在按策略等待恢复。"
    if next_route_id:
        return (
            f"Route {failed_route_id} temporarily unavailable ({failure.code}). Will try {next_route_id}."
        )
    return f"All available AI routes are currently in cooldown or rate-limited ({failure.code}); waiting per policy."


def humanize_repair(
    stage_id: str,
    repair_round: int,
    max_repairs: int,
    reason: str,
    *,
    locale: str | None = None,
) -> str:
    if _is_zh(locale):
        return f"自动质检在 {stage_id} 阶段发现问题（{reason}），正在自动进行第 {repair_round}/{max_repairs} 轮修复…"
    return f"Automated check found an issue in {stage_id} ({reason}); running self-repair round {repair_round}/{max_repairs}..."


def humanize_failure(failure: ClassifiedFailure, *, locale: str | None = None) -> str:
    if _is_zh(locale):
        if failure.bucket == FailureBucket.FAIL_CLOSED:
            return f"安全边界或文件完整性保护已触发（{failure.code}），任务已安全暂停，原始文件未受任何影响。"
        if failure.bucket == FailureBucket.REPAIR_STAGE:
            return f"自动质检未通过且已达到最大自动修复次数（{failure.code}），已保留沙盒现场供查看。"
        return f"当前无可用 AI 通道（{failure.code}），任务已暂停等待恢复。"
    if failure.bucket == FailureBucket.FAIL_CLOSED:
        return f"Safety or workspace integrity guard triggered ({failure.code}); task halted cleanly with source workspace untouched."
    if failure.bucket == FailureBucket.REPAIR_STAGE:
        return f"Automated check failed after maximum self-repair rounds ({failure.code}); sandbox preserved for inspection."
    return f"No healthy AI routes available ({failure.code}); task paused awaiting recovery."
