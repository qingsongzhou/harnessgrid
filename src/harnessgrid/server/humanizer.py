"""Human-friendly dual-tone event translator for Studio GUI and assistant surfaces."""

from __future__ import annotations

from ..contracts import ClassifiedFailure, FailureBucket


def humanize_stage_start(stage_id: str, role_type: str, model: str, family: str) -> str:
    labels = {
        "architect": "规划师",
        "implementer": "构建工程师",
        "verifier": "独立质检员",
        "deterministic_gate": "自动验收门禁",
    }
    role_cn = labels.get(role_type, stage_id)
    return f"正在由「{role_cn}」（{family} / {model}）执行阶段 {stage_id}…"


def humanize_failover(failed_route_id: str, next_route_id: str | None, failure: ClassifiedFailure) -> str:
    if next_route_id:
        return (
            f"当前 AI 通道暂时不可用（{failure.code}），已自动无缝切换至备用通道继续处理，进度未受影响。"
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
