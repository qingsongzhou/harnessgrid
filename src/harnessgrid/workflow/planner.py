"""Zero-latency pre-card workflow planner: mode detection and adaptive relay stage pruning."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping, Sequence

CANONICAL_RELAY_STAGES: tuple[tuple[str, str, str], ...] = (
    ("ui_design", "UI 交互设计", "architect"),
    ("arch_design", "架构设计", "architect"),
    ("implement", "研发实现", "implementer"),
    ("verify", "测试", "verifier"),
)

_EXPLICIT_COUNCIL_RE = re.compile(
    r"并行决策|并行评估|并行评审|路评审|独立评审|多视角|议会模式"
    r"|多模型.{0,6}(?:评审|对比|分析|建议|优化|评估)"
    r"|\bcouncil(?:\s+mode|\s+decision)?\b",
    re.IGNORECASE,
)

_EXPLICIT_RELAY_RE = re.compile(
    r"接力实现|级联实现|串行实现|按顺序实现|直接修改代码|直接写代码|动手实现"
    r"|修\s*bug|修复\s*bug|\brelay(?:\s+mode)?\b",
    re.IGNORECASE,
)

_COUNCIL_INTENT_RE = re.compile(
    r"并行决策|并行评估|并行评审|路评审|独立评审|多视角|多模型.{0,6}(?:评审|对比|分析|建议|优化|评估)"
    r"|(?:优化|改进|润色|重构|升级).{0,12}(?:描述|简介|文案|方案|建议|文档|说明|介绍|README|About)"
    r"|给出.{0,8}(?:优化|改进|对比|评审|设计|选型)?方案"
    r"|评估|评测|对比|比较|评审|诊断|选型|决策|利弊|权衡|可行性"
    r"|\b(?:council|compare|comparison|evaluat\w*|assess\w*|review|audit|propos\w*|recommend\w*|optimi[sz]\w*)\b",
    re.IGNORECASE,
)

_GENERIC_RELAY_ONLY_RE = re.compile(
    r"^[\s，,。!！.：:]*(?:接力实现|级联实现|串行实现|按顺序实现|relay)[\s，,。!！.：:]*$",
    re.IGNORECASE,
)

_FAST_FIX_RE = re.compile(
    r"修\s*bug|修复|报错|异常|崩溃|卡死|超时|失败|回归|单测|单元测试|补.{0,6}测试"
    r"|错别字|拼写|配置项|参数微调|版本号|小改|微调"
    r"|\b(?:bug|bugfix|hotfix|fix|typo|flaky|patch|regression|unit\s*test)\b",
    re.IGNORECASE,
)

_EXPLICIT_DESIGN_REQUEST_RE = re.compile(
    r"架构设计|系统设计|UI\s*设计|界面设计|交互设计|全栈|从零(?:设计|构建|开发)"
    r"|\b(?:architecture\s+design|ui\s+design|ux\s+design|full[- ]?stack)\b",
    re.IGNORECASE,
)

_UI_SIGNAL_RE = re.compile(
    r"(?:\bUI\b|\bUX\b|界面|交互|样式|配色|主题|深色模式|浅色模式|卡片|弹窗|模态框|按钮|布局|前端|视觉|排版|图标|动画|响应式"
    r"|\bCSS\b|\bHTML\b|\bDOM\b|\bfrontend\b|\blayout\b|\bstyling\b|\btheme\b|\bmodal\b|\bbutton\b|\bwidget\b)",
    re.IGNORECASE,
)

_ARCH_BACKEND_SIGNAL_RE = re.compile(
    r"(?:架构|重构|后端|数据库|SQLite|账本|路由|选择器|引擎|调度|并发|状态机|死锁|协议|契约|守护进程|探测|配额|沙箱|鉴权|迁移"
    r"|\bCLI\b|\bMCP\b|\bAPI\b|\bworktree\b|\bdaemon\b|\brouter\b|\bselector\b|\bengine\b|\bledger\b"
    r"|\brefactor\w*\b|\bbackend\b|\bdatabase\b|\bschema\b|\bprotocol\b|\bconcurrency\b|\bmigration\b)",
    re.IGNORECASE,
)


def looks_like_council_goal(goal: str) -> bool:
    """Determine whether an untagged goal asks for multi-model council decision vs implementation."""
    if not goal:
        return False
    if _EXPLICIT_RELAY_RE.search(goal) and not _EXPLICIT_COUNCIL_RE.search(goal):
        return False
    if _EXPLICIT_COUNCIL_RE.search(goal):
        return True
    return bool(_COUNCIL_INTENT_RE.search(goal))


def _stages_for_ids(stage_ids: Sequence[str]) -> list[dict[str, str]]:
    wanted = set(stage_ids)
    return [
        {"stage_id": sid, "title": title, "role_type": role}
        for sid, title, role in CANONICAL_RELAY_STAGES
        if sid in wanted
    ]


def recommend_relay_stages(
    goal: str,
    *,
    workspace_path: str | Path | None = None,
    design_context: str | None = None,
    explicit_custom_stages: Sequence[Mapping[str, Any]] | None = None,
    pinned_routes: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Select the minimal sufficient 2-4 stage relay chain based on task characteristics."""
    all_ids = [sid for sid, _, _ in CANONICAL_RELAY_STAGES]
    if explicit_custom_stages is not None:
        active = [str(s.get("stage_id") or f"step_{i + 1}") for i, s in enumerate(explicit_custom_stages)]
        return {
            "mode": "relay",
            "profile": "custom_relay",
            "auto_pruned": False,
            "active_stages": active,
            "skipped_stages": [sid for sid in all_ids if sid not in set(active)],
            "custom_stages": list(explicit_custom_stages),
            "summary_zh": f"自定义级联流程（{len(active)} 个节点）",
            "summary_en": f"Custom relay workflow ({len(active)} stages)",
        }

    text = (goal or "").strip()
    pinned_keys = set((pinned_routes or {}).keys()) & set(all_ids)

    # Generic bare trigger (e.g. "接力实现") or caller explicitly pinned all 4 stages -> full 4-stage relay
    if not text or _GENERIC_RELAY_ONLY_RE.match(text):
        profile = "full_relay"
        chosen_ids = list(all_ids)
        reason_zh = "标准 4 节点级联流程；已按套餐配额丰度分配模型"
        reason_en = "Standard 4-stage relay; models matched by quota abundance"
    elif design_context and str(design_context).strip():
        profile = "fast_impl"
        chosen_ids = ["implement", "verify"]
        reason_zh = "已有冻结设计上下文，已自动省去 UI 与架构设计（2 节点极速落地）"
        reason_en = "Frozen design provided; UI & Architecture auto-skipped (2-stage fast build)"
    else:
        has_ui = bool(_UI_SIGNAL_RE.search(text))
        has_arch = bool(_ARCH_BACKEND_SIGNAL_RE.search(text))
        is_fast_fix = bool(_FAST_FIX_RE.search(text)) and not bool(_EXPLICIT_DESIGN_REQUEST_RE.search(text))

        if is_fast_fix and not (has_ui and has_arch):
            profile = "fast_impl"
            chosen_ids = ["implement", "verify"]
            reason_zh = "定位明确修复/微调任务，已自动省去前置设计（研发实现 → 测试 2 节点）"
            reason_en = "Targeted fix/tweak; design stages auto-skipped (Implement → Verify)"
        elif has_ui and not has_arch:
            profile = "ui_impl"
            chosen_ids = ["ui_design", "implement", "verify"]
            reason_zh = "前端/交互演进任务，已自动省去后端架构设计（3 节点）"
            reason_en = "UI/interaction task; backend Architecture auto-skipped (3 stages)"
        elif has_arch and not has_ui:
            profile = "arch_impl"
            chosen_ids = ["arch_design", "implement", "verify"]
            reason_zh = "架构/后端逻辑任务，无界面改动已自动省去 UI 设计（3 节点）"
            reason_en = "Backend/architecture task; UI Design auto-skipped (3 stages)"
        elif not has_ui and not has_arch:
            # Inspect workspace lightly if available to see if it's pure backend/CLI vs web UI
            has_frontend_files = False
            if workspace_path:
                wp = Path(workspace_path)
                if wp.is_dir():
                    has_frontend_files = any(
                        (wp / marker).exists()
                        for marker in ("index.html", "package.json", "vite.config.ts", "vite.config.js", "next.config.js")
                    )
            if not has_frontend_files:
                profile = "arch_impl"
                chosen_ids = ["arch_design", "implement", "verify"]
                reason_zh = "纯代码/后端仓库任务，已自动省去 UI 设计（3 节点）"
                reason_en = "Non-UI repository task; UI Design auto-skipped (3 stages)"
            else:
                profile = "full_relay"
                chosen_ids = list(all_ids)
                reason_zh = "全栈级联开发（4 节点完整链路）"
                reason_en = "Full-stack 4-stage relay"
        else:
            profile = "full_relay"
            chosen_ids = list(all_ids)
            reason_zh = "同时涉及界面交互与底层架构（4 节点完整链路）"
            reason_en = "Covers both UI & architecture (4-stage full relay)"

    # Never drop a stage that the caller explicitly pinned
    if pinned_keys - set(chosen_ids):
        merged = set(chosen_ids) | pinned_keys
        chosen_ids = [sid for sid in all_ids if sid in merged]
        if len(chosen_ids) == len(all_ids):
            profile = "full_relay"

    skipped_ids = [sid for sid in all_ids if sid not in set(chosen_ids)]
    auto_pruned = len(skipped_ids) > 0
    return {
        "mode": "relay",
        "profile": profile,
        "auto_pruned": auto_pruned,
        "active_stages": chosen_ids,
        "skipped_stages": skipped_ids,
        "custom_stages": _stages_for_ids(chosen_ids),
        "summary_zh": f"智能推荐：级联实现 · {reason_zh}",
        "summary_en": f"Recommended: Relay · {reason_en}",
    }


def build_council_recommendation(*, skip_c: bool = True) -> dict[str, Any]:
    reviewers = 2 if skip_c else 3
    return {
        "mode": "council",
        "profile": "council",
        "auto_pruned": False,
        "active_stages": ["analyst_a", "analyst_b", "decision"] if skip_c else ["analyst_a", "analyst_b", "analyst_c", "decision"],
        "skipped_stages": ["analyst_c"] if skip_c else [],
        "summary_zh": f"智能推荐：并行决策（{reviewers} 路异构独立评审 + 综合裁决；自动优先各套餐充沛主力模型）",
        "summary_en": f"Recommended: Council ({reviewers} diverse reviews + synthesis; abundant subscription quota prioritized)",
    }
