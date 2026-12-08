"""Human-friendly dual-tone event translator for Studio GUI and assistant surfaces."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from ..contracts import ClassifiedFailure, FailureBucket

ROLE_LABELS_CN = {
    "architect": "架构/规划",
    "implementer": "构建/实现",
    "verifier": "跨家族验收",
    "deterministic_gate": "自动验收门禁",
}


def humanize_execution_plan(
    playbook_id: str,
    title: str,
    roster: Sequence[Mapping[str, Any]],
) -> str:
    """Format a clear upfront collaboration roster showing parallel vs synthesis/serial assignments."""
    lines = [f"【HarnessGrid 协作排班｜{playbook_id}（{title}）】"]
    parallel_groups: dict[str, list[Mapping[str, Any]]] = {}
    serial_items: list[Mapping[str, Any]] = []
    for item in roster:
        pg = item.get("parallel_group")
        if pg:
            parallel_groups.setdefault(str(pg), []).append(item)
        else:
            serial_items.append(item)

    for grp, members in parallel_groups.items():
        parts = [
            f"{m['stage_id']}={m['model']} ({m['harness']})"
            for m in members
        ]
        lines.append(f"- 并行独立决策（{grp}，互不干扰）：{' | '.join(parts)}")

    for item in serial_items:
        stage_id = str(item["stage_id"])
        if item.get("skipped"):
            lines.append(f"- {stage_id}：沿用已冻结设计（跳过）")
            continue
        if item.get("collect_from_group"):
            label = f"综合决策（汇总 {item['collect_from_group']}）"
        else:
            label = ROLE_LABELS_CN.get(str(item.get("role_type", "")), stage_id)
        lines.append(f"- {label}（{stage_id}）：{item['model']} ({item['harness']})")

    return "\n".join(lines)


def humanize_stage_start(stage_id: str, role_type: str, model: str, family: str) -> str:
    role_cn = ROLE_LABELS_CN.get(role_type, stage_id)
    return f"正在由「{role_cn}」（{family} / {model}）执行阶段 {stage_id}…"


def humanize_stage_completed(stage_id: str, model: str, family: str, duration_ms: int) -> str:
    sec = duration_ms / 1000.0
    return f"阶段 {stage_id} 已完成（{family} / {model}，耗时 {sec:.1f}s）。"


def humanize_stage_failed(
    stage_id: str,
    model: str,
    family: str,
    error_code: str,
    stderr_excerpt: str = "",
) -> str:
    detail = f"：{stderr_excerpt[:160]}" if stderr_excerpt else ""
    return f"阶段 {stage_id} 执行失败（{family} / {model}，{error_code}{detail}）。"


def humanize_quorum_degraded(
    succeeded_ids: Sequence[str],
    failed_items: Sequence[Mapping[str, Any]],
) -> str:
    absent = "、".join(
        f"{f['stage_id']}({f.get('model', '?')}: {f.get('error_code', 'failed')})"
        for f in failed_items
    )
    return (
        f"并行专家席位触发法定人数降级：已完成 {', '.join(succeeded_ids)}，"
        f"缺席 {absent}；将基于已完成的 {len(succeeded_ids)} 份独立报告继续综合决策。"
    )


def humanize_failover(failed_route_id: str, next_route_id: str | None, failure: ClassifiedFailure) -> str:
    if next_route_id:
        return (
            f"当前 AI 通道 {failed_route_id} 暂时不可用（{failure.code}），已自动无缝切换至备用通道 {next_route_id} 继续处理。"
        )
    return f"所有可用 AI 通道当前均处于冷却或限流状态（{failure.code}），正在按策略等待恢复。"


def humanize_repair(stage_id: str, repair_round: int, max_repairs: int, reason: str) -> str:
    return f"自动质检在 {stage_id} 阶段发现问题（{reason}），正在自动进行第 {repair_round}/{max_repairs} 轮修复…"


def humanize_failure(failure: ClassifiedFailure) -> str:
    if failure.bucket == FailureBucket.FAIL_CLOSED:
        return f"安全边界或文件完整性保护已触发（{failure.code}），任务已安全暂停，原始文件未受任何影响。"
    if failure.bucket == FailureBucket.REPAIR_STAGE:
        return f"自动质检未通过且已达到最大自动修复次数（{failure.code}），已保留沙盒现场供查看。"
    return f"当前无可用 AI 通道（{failure.code}），任务已暂停等待恢复。"
