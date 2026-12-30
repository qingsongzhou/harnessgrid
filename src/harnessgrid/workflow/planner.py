"""Zero-latency deterministic pre-card workflow planner (SmartPlanner v2).

Priority order:
1. Explicit user constraints (read-only / no-write / explicit mode / conflict detection)
2. Explicit deliverable and execution action (write/build/fix vs evaluate/diagnose)
3. Validated host mode / relay_profile hints
4. Local deterministic rule matching (dual mode + 4-profile recoverable pruning)
5. Low-confidence conservative fallback / planner-exception fallback to manual card
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..contracts import ModelTier, StageRequirement

PLANNER_RULE_VERSION = "planner.v3"

CANONICAL_RELAY_STAGES: tuple[tuple[str, str, str], ...] = (
    ("ui_design", "UI 交互设计", "architect"),
    ("arch_design", "架构设计", "architect"),
    ("implement", "研发实现", "implementer"),
    ("verify", "测试", "verifier"),
)

VALID_RELAY_PROFILES = frozenset({"fast_impl", "arch_impl", "ui_impl", "full_relay"})
VALID_WORKFLOW_MODES = frozenset({"council", "relay"})

# --- 1. Explicit hard constraints ---
_READ_ONLY_NOUN_RE = re.compile(
    r"只读(?:沙箱|模式|监控|视图|副本|接口|权限|缓存|节点|环节|目录|工作区)"
    r"|只读(?:扫描|核查|检查|读取|查看|访问|盘点|巡检|探查|探测)(?:与[^\n，,。；;]{1,12})?先行"
    r"|\bread[- ]?only\s+(?:sandbox|mode|monitor|view|replica|driver|workspace|reference|cache|panel)\b"
    r"|\bread[- ]?only\s+(?:scan|check|inspection|probe|pass|step)\s+first\b",
    re.IGNORECASE,
)

_READ_ONLY_CONSTRAINT_RE = re.compile(
    r"只(?:要|需|给出)(?:一份)?(?:设计文档|方案|思路|建议)|(?:不允许|禁止)(?:修改|编写|改动)(?:代码|文件)|"
    r"(?:不要|先别|暂不)(?:直接)?(?:动手|动代码|改动|执行|修复)|"
    r"(?:先别|不要|暂不|别|勿)动(?:现有|任何)?(?:实现|文件|仓库|代码|源码|项目)|"
    r"\b(?:without|do\s+not|don['’]?t)\s+(?:edit\w*|implement\w*|chang\w*|writ\w*|apply\w*|touch\w*)\b|"
    r"\b(?:leave|keep)\s+(?:the\s+)?(?:repo(?:sitory)?|project|files?|code(?:base)?|workspace)\s+(?:untouched|unchanged|as[- ]is)\b|"
    r"(?:不要|禁止|暂不|先不|别)(?:实现|开发|执行|重构|写入)|不动源码|只给方案|再决定是否|仅给出.{0,24}(?:建议|思路|方案)|"
    r"只读|仅读|不要修改(?:任何)?(?:代码|文件|仓库)?|不修改(?:任何)?(?:代码|文件)?|不改(?:任何)?(?:代码|文件)"
    r"|不要改(?:代码|文件)|禁止修改|禁止写入|不要写(?:代码|文件)|勿改代码|只做(?:评估|评审|分析|调研|诊断)"
    r"|仅(?:做)?(?:评估|评审|分析|调研|诊断|建议|对比)|先不改(?:代码)?|先别(?:急着)?改|不要直接修改"
    r"|\b(?:read[- ]?only|do\s+not\s+modify|don'?t\s+modify|no\s+code\s+changes?|no\s+edits?|without\s+modifying|audit\s+only|review\s+only|analysis\s+only)\b",
    re.IGNORECASE,
)

_EXPLICIT_COUNCIL_RE = re.compile(
    r"并行决策|并行评估|并行评审|多路评审|路评审|独立评审|多视角|议会模式|开议会"
    r"|多模型.{0,8}(?:评审|对比|分析|建议|优化|评估|决策)"
    r"|\b(?:run\s+council|use\s+council|council\s+mode|council\s+decision)\b",
    re.IGNORECASE,
)

_EXPLICIT_RELAY_RE = re.compile(
    r"接力实现|级联实现|串行实现|按顺序实现|直接修改代码|直接写代码|直接改代码|动手实现|立刻实现"
    r"|\brelay(?:\s+mode)?\b",
    re.IGNORECASE,
)

# Sequential mixed phrasing: compare/evaluate THEN directly implement
_EVAL_THEN_IMPL_RE = re.compile(
    r"(?:评估|评审|审阅|分析|排查).{0,24}(?:后|再|然后)[，, ]*(?:请|立即|直接)?(?:修复|修改|修正)|"
    r"(?:先|在)?(?:评估|比较|对比|评审|调研).{0,24}(?:后(?!端|台)|再|然后)[，, ]*(?:请|立即|直接)?(?:实施|实现|落地|开发|重构|改代码|改造)"
    r"|\b(?:compare|evaluat\w*|assess\w*|review)\b.{0,40}\b(?:then|and\s+then|before)\b.{0,20}\b(?:implement|build|refactor|fix|apply|code)\b",
    re.IGNORECASE,
)

# --- 2. Deliverable & execution action signals ---
_UNCERTAIN_FIX_PHRASE_RE = re.compile(
    r"是否(?:需要|有必要|应该|值得)?(?:修复|修改|改动|重构|改造|迁移)|先(?:查|看|排查|诊断)(?:一下)?原因",
    re.IGNORECASE,
)

_WRITE_ACTION_RE = re.compile(
    r"(?:把|将).{1,36}(?:改正|修正|纠正)|\brename\s+(?:(?:one|a|the|local|single)\s+)*(?:variables?|fields?|functions?|methods?)\b|"
    r"(?:把|将).{1,40}?(?:换|改|替换)(?:为|成|到)|"
    r"\b(?:correct|remove|change|replace|edit)\s+(?:(?:the|a|an)\s+)?(?:typos?|spelling|text|labels?|wording|copy)\b|"
    r"^(?:请)?(?:仅|只|直接)?(?:修改|更新|调整)(?!建议|方案|意见|记录)|"
    r"^(?:请)?(?:改正|修正|修改版本|搭建|补.{0,6}单测|把.{1,24}改[为到成])|"
    r"(?:^|[^不勿禁别未])(?:修复|修\s*bug|改\s*bug|解决.{0,8}(?:bug|报错|异常|崩溃|超时|死锁|问题)|实现|开发|编写|新增|添加|补充|构建|重构|改造|迁移|接入|落地|集成|补齐|修改代码|改代码|写单测|补单测|补测试|修复测试|调优样式|优化布局|改一下|改个|微调|升级.{0,10}(?:协议|接口|组件|引擎|架构|样式|布局))"
    r"|\b(?:implement|build|develop|create|add|refactor|migrate|integrate|fix|bugfix|hotfix|patch|write\s+(?:code|tests?)|update\s+(?:ui|css|layout|code|schema|api)|refine)\b",
    re.IGNORECASE,
)

_DIAGNOSTIC_ONLY_RE = re.compile(
    r"(?:诊断|排查|定位|查明|分析).{0,28}(?:为什么|原因|故障|根因|瓶颈|异常|崩溃|超时|死锁|慢|失败|卡在)"
    r"|是否(?:需要)?修复(?:尚)?不明确|先(?:查|看|排查|诊断)原因"
    r"|\b(?:diagnos\w*|troubleshoot\w*|investigat\w*|root\s+cause)\b",
    re.IGNORECASE,
)

_COUNCIL_INTENT_RE = re.compile(
    r"并行决策|并行评估|并行评审|路评审|独立评审|多视角|多模型.{0,8}(?:评审|对比|分析|建议|优化|评估)"
    r"|(?:优化|改进|润色|升级).{0,12}(?:描述|简介|文案|方案|建议|文档|说明|介绍|README|About)"
    r"|给出.{0,10}(?:优化|改进|对比|评审|设计|选型|改造)?方案"
    r"|评估|评测|对比|比较|评审|审查|选型|决策|利弊|权衡|可行性|调研|对标|风险分析|架构评估"
    r"|\b(?:council|compare|comparison|evaluat\w*|assess\w*|review|audit|propos\w*|recommend\w*|trade[- ]?offs?|feasibility|benchmark\s+analysis)\b",
    re.IGNORECASE,
)

_GENERIC_RELAY_ONLY_RE = re.compile(
    r"^[\s，,。!！.：:]*(?:接力实现|级联实现|串行实现|按顺序实现|relay)[\s，,。!！.：:]*$",
    re.IGNORECASE,
)

# --- 3. Relay profile signals ---
_FAST_FIX_RE = re.compile(
    r"(?:按钮|菜单|提示|标签|弹窗)文案|"
    r"修\s*bug|修复|报错|异常|崩溃|卡死|超时|失败|回归|单测|单元测试|补.{0,6}测试"
    r"|错别字|拼写|配置项|参数微调|版本号|小改|微调|空指针|边界条件|日志文案|拼写错误|单点|小\s*bug"
    r"|\b(?:bug|bugfix|hotfix|fix|typo|flaky|patch|regression|unit\s*test|minor\s+tweak|small\s+fix|one-?liner)\b",
    re.IGNORECASE,
)

_COMPLEX_TASK_RE = re.compile(
    r"重构|重新设计|架构(?:设计|升级|改造|演进|重写)|系统设计|全栈|从零(?:设计|构建|开发|搭建)"
    r"|多模块|跨模块|跨服务|全新模块|新模块|新功能|完整(?:功能|链路|系统|方案)|端到端|状态机|分布式|协议升级|数据库迁移|数据模型重构|重写|安全体系|前后端"
    r"|\b(?:refactor\w*|redesign|re-?architect\w*|architecture\s+design|full[- ]?stack|from\s+scratch|multi[- ]?module|end[- ]?to[- ]?end|state\s+machine|protocol\s+upgrade|schema\s+migration|new\s+(?:module|subsystem|service|feature))\b",
    re.IGNORECASE,
)

_HIGH_IMPACT_RE = re.compile(
    r"(?:重复写入|无损迁移|(?:生产|线上).{0,15}(?:交易|支付|资金|用户数据)|(?:迁移|回填)(?:现有|历史|用户|生产)?数据)"
    r"|\b(?:production (?:payments?|transactions?|data)|(?:backfill|reconcile|migrate)\b.{0,35}\b(?:ledgers?|payments?|transactions?|production|customer data))\b|"
    r"重复扣款|跨租户|越权|数据丢失|(?:迁移|回滚|修复).{0,16}(?:生产数据|账本|交易记录|权限校验)"
    r"|\b(?:double[- ]charg\w*|duplicate (?:billing|charges?)|cross[- ]tenant|data loss"
    r"|migrat\w* .{0,32}(?:ledgers?|production data|transactions?)|privilege escalation)\b",
    re.I,
)
_SMALL_EDIT_RE = re.compile(
    r"\brename\s+(?:(?:one|a|the|single)\s+)?local variable\b|"
    r"(?:按钮|菜单|提示|标签|弹窗).{0,10}[「『“‘\x22'].{1,24}?[」』”’\x22'](?:改|换|替换)(?:成|为)|"
    r"错别字|拼写|版本号|(?:按钮|菜单|提示|标签|弹窗)文案|\b(?:typos?|spelling|version bump|button label)\b",
    re.I,
)


def task_complexity(goal: str) -> str:
    """Conservative local estimate. Short requests can still affect production data."""
    if _HIGH_IMPACT_RE.search(goal) or _COMPLEX_TASK_RE.search(goal):
        return "complex"
    if _SMALL_EDIT_RE.search(goal) and not re.search(
        r"并|同时|以及|再|重试|安全|逻辑|功能|布局|主题|配色|\b(?:also|and|logic|security|layout|theme)\b", goal, re.I
    ):
        return "small_edit"
    return "standard"


def preferred_tier_for_task(stage: StageRequirement, complexity: str, strategy: str) -> ModelTier:
    """Adjust only default balanced implementation/verification preferences."""
    if (stage.preferred_tier != ModelTier.BALANCED or stage.role_type not in {"implementer", "verifier"}
            or strategy != "balanced"):
        return stage.preferred_tier
    if complexity == "complex":
        return ModelTier.FLAGSHIP
    if complexity == "small_edit" and stage.role_type == "implementer":
        return ModelTier.ECONOMY_FAST
    return stage.preferred_tier


_EXPLICIT_DESIGN_REQUEST_RE = re.compile(
    r"架构设计|系统设计|UI\s*设计|界面设计|交互设计|全栈|从零(?:设计|构建|开发)"
    r"|\b(?:architecture\s+design|ui\s+design|ux\s+design|full[- ]?stack)\b",
    re.IGNORECASE,
)

_UI_SIGNAL_RE = re.compile(
    r"(?:\bUI\b|\bUX\b|界面|交互|样式|配色|主题|深色模式|浅色模式|卡片|弹窗|模态框|按钮|布局|前端|视觉|排版|图标|动画|响应式|页面|组件|面板|表单|侧边栏|导航栏"
    r"|\bCSS\b|\bHTML\b|\bDOM\b|\bfrontend\b|\blayout\b|\bstyling\b|\btheme\b|\bmodal\b|\bbutton\b|\bwidget\b|\bdark\s+mode\b|\bcomponent\b|\bpage\b|\bsidebar\b)",
    re.IGNORECASE,
)

_ARCH_BACKEND_SIGNAL_RE = re.compile(
    r"(?:架构|重构|后端|数据库|SQLite|账本|路由|选择器|引擎|调度|并发|状态机|死锁|协议|契约|守护进程|探测|配额|沙箱|鉴权|认证|缓存|队列|索引|事务|迁移|服务端|接口|插件|工作树"
    r"|\bCLI\b|\bMCP\b|\bAPI\b|\bHTTP\b|\bSSE\b|\bworktree\b|\bdaemon\b|\brouter\b|\bselector\b|\bengine\b|\bledger\b|\bcache\b|\bauth\w*\b"
    r"|\brefactor\w*\b|\bbackend\b|\bdatabase\b|\bschema\b|\bprotocol\b|\bconcurrency\b|\bmigration\b|\bserver\b|\bpipeline\b|\bscheduler\b)",
    re.IGNORECASE,
)

_VAGUE_GOAL_RE = re.compile(
    r"^[\s，,。!！.?？：:]*(?:帮我看看|看一下|处理一下|弄一下|优化一下|改一下|做一下|搞一下|help|check\s+this|look\s+at\s+this|improve\s+it|do\s+it)[\s，,。!！.?？：:]*$",
    re.IGNORECASE,
)


def _stages_for_ids(stage_ids: Sequence[str]) -> list[dict[str, str]]:
    wanted = set(stage_ids)
    return [
        {"stage_id": sid, "title": title, "role_type": role}
        for sid, title, role in CANONICAL_RELAY_STAGES
        if sid in wanted
    ]


def _pruning_reasons_for(profile: str, skipped_ids: Sequence[str], *, has_frozen_design: bool = False) -> dict[str, str]:
    reasons: dict[str, str] = {}
    for sid in skipped_ids:
        if has_frozen_design and sid in {"ui_design", "arch_design"}:
            reasons[sid] = "已有冻结设计上下文，可一键恢复"
        elif profile == "fast_impl":
            reasons[sid] = "明确小范围修复/单测任务，已省去前置设计（可一键恢复）"
        elif profile == "arch_impl" and sid == "ui_design":
            reasons[sid] = "未涉及前端/界面改动，已省去 UI 交互设计（可一键恢复）"
        elif profile == "ui_impl" and sid == "arch_design":
            reasons[sid] = "仅涉及前端界面/交互，已省去后端架构设计（可一键恢复）"
        else:
            reasons[sid] = "当前规划档位未默认启用（可一键恢复）"
    return reasons


def looks_like_council_goal(goal: str) -> bool:
    """Determine whether an untagged goal asks for multi-model council decision vs implementation."""
    if not goal or not goal.strip():
        return False
    decision = safe_plan_workflow(goal)
    return decision["mode"] == "council" and decision.get("matched_rule") != "ambiguous_conservative_readonly"


def requires_read_only(goal: str) -> bool:
    return bool(_READ_ONLY_CONSTRAINT_RE.search(_READ_ONLY_NOUN_RE.sub(" ", goal)))


def _detect_mode_and_constraints(
    goal: str,
    *,
    check_command: Sequence[str] | None = None,
    host_mode_hint: str | None = None,
) -> dict[str, Any]:
    text = (goal or "").strip()
    # A provider label can contain the English verb "build". Keep separate actions intact.
    text = re.sub(r"(?i)(?<![a-z0-9])grok(?:[ -]+\d+(?:\.\d+)*)?[ -]+build(?:[ -]+fast)?(?![a-z0-9])", " route ", text)
    has_check = bool(check_command and any(str(x).strip() for x in check_command))
    valid_hint = host_mode_hint if host_mode_hint in VALID_WORKFLOW_MODES else None

    text_without_ro_nouns = _READ_ONLY_NOUN_RE.sub(" ", text)
    text_for_write = _UNCERTAIN_FIX_PHRASE_RE.sub(" ", text)
    read_only = requires_read_only(text)
    explicit_council = bool(_EXPLICIT_COUNCIL_RE.search(text))
    explicit_relay = bool(_EXPLICIT_RELAY_RE.search(text))
    eval_then_impl = bool(_EVAL_THEN_IMPL_RE.search(text))
    has_write_action = bool(_WRITE_ACTION_RE.search(text_for_write))
    is_diagnostic = bool(_DIAGNOSTIC_ONLY_RE.search(text))
    has_council_intent = bool(_COUNCIL_INTENT_RE.search(text))
    is_vague = (not text) or bool(_VAGUE_GOAL_RE.match(text))
    # Review requests often describe a proposed implementation or a failed build.
    review_subject = re.search(
        r"^(?:请)?(?:讨论|对比|比较|读一下|评审|评估|分析|审查|审阅|判断是否)"
        r"|^how\s+(?:would|could|should|can)\s+(?:you|we|i)\b"
        r"|^(?:(?:could|can|would)\s+you\s+)?(?:please\s+)?(?:review|diagnose|compare|explain|assess|audit)\b",
        text, re.I,
    )
    additional_action = re.search(
        r"(?:并|然后|再|同时|[，,。；;])\s*(?:请|直接|立即)?(?:实现|修复|开发|改|重构|执行|落地)"
        r"|\b(?:then|and|afterwards)\s+(?:please\s+)?(?:implement|fix|build|refactor|edit|update|apply|write|add|change)\b", text, re.I,
    )
    if review_subject and not (additional_action or eval_then_impl or explicit_relay or has_check):
        has_council_intent = True
        has_write_action = False

    # Strip negated write clauses when checking whether a read-only goal also asks to write
    non_negated_text = _READ_ONLY_CONSTRAINT_RE.sub(" ", _UNCERTAIN_FIX_PHRASE_RE.sub(" ", text_without_ro_nouns))
    write_outside_readonly = bool(_WRITE_ACTION_RE.search(non_negated_text)) or explicit_relay

    # Priority 1a: Explicit read-only / do-not-modify hard constraint
    if read_only:
        conflict = bool(write_outside_readonly or has_check)
        return {
            "mode": "council",
            "matched_rule": "explicit_readonly_conflict" if conflict else "explicit_readonly",
            "confidence_score": 0.35 if conflict else 0.99,
            "confidence_level": "low" if conflict else "high",
            "conflict_detected": conflict,
            "conflict_reason": (
                "目标同时包含「只读/不修改代码」与「写入/实现」诉求，已按安全优先保守选择只读评审，请手动确认。"
                if conflict
                else None
            ),
            "read_only_enforced": True,
            "host_hint_overridden": bool(valid_hint == "relay"),
            "fallback_to_manual": conflict,
            "sequential_eval_then_impl": False,
        }

    # Priority 1b: Sequential "evaluate/compare then implement"
    if eval_then_impl:
        return {
            "mode": "relay",
            "matched_rule": "sequential_eval_then_implement",
            "confidence_score": 0.92,
            "confidence_level": "high",
            "conflict_detected": False,
            "conflict_reason": None,
            "read_only_enforced": False,
            "host_hint_overridden": bool(valid_hint == "council"),
            "fallback_to_manual": False,
            "sequential_eval_then_impl": True,
        }

    # Priority 1c: Explicit mode directives
    if explicit_council and explicit_relay:
        return {
            "mode": "council",
            "matched_rule": "explicit_mode_conflict",
            "confidence_score": 0.30,
            "confidence_level": "low",
            "conflict_detected": True,
            "conflict_reason": "目标同时显式指定了并行决策与接力实现，已保守回退只读决策，请手动选择模式。",
            "read_only_enforced": True,
            "host_hint_overridden": bool(valid_hint == "relay"),
            "fallback_to_manual": True,
            "sequential_eval_then_impl": False,
        }
    if explicit_council:
        return {
            "mode": "council",
            "matched_rule": "explicit_council",
            "confidence_score": 0.98,
            "confidence_level": "high",
            "conflict_detected": False,
            "conflict_reason": None,
            "read_only_enforced": True,
            "host_hint_overridden": bool(valid_hint == "relay"),
            "fallback_to_manual": False,
            "sequential_eval_then_impl": False,
        }
    if explicit_relay:
        return {
            "mode": "relay",
            "matched_rule": "explicit_relay",
            "confidence_score": 0.98,
            "confidence_level": "high",
            "conflict_detected": False,
            "conflict_reason": None,
            "read_only_enforced": False,
            "host_hint_overridden": bool(valid_hint == "council"),
            "fallback_to_manual": False,
            "sequential_eval_then_impl": False,
        }

    # Priority 2: Explicit deliverable & execution action
    # Diagnostics without explicit fix/write must NEVER auto-enter write execution
    if is_diagnostic and not has_write_action and not has_check:
        return {
            "mode": "council",
            "matched_rule": "diagnostic_readonly",
            "confidence_score": 0.90,
            "confidence_level": "high",
            "conflict_detected": False,
            "conflict_reason": None,
            "read_only_enforced": True,
            "host_hint_overridden": bool(valid_hint == "relay"),
            "fallback_to_manual": False,
            "sequential_eval_then_impl": False,
        }

    # Pure copy/proposal/evaluation intent without code write signals
    if has_council_intent and not has_write_action and not has_check:
        return {
            "mode": "council",
            "matched_rule": "deliverable_evaluation_readonly",
            "confidence_score": 0.90,
            "confidence_level": "high",
            "conflict_detected": False,
            "conflict_reason": None,
            "read_only_enforced": False,
            "host_hint_overridden": False,
            "fallback_to_manual": False,
            "sequential_eval_then_impl": False,
        }

    # Explicit write/code deliverable or check_command
    if has_check or (has_write_action and not has_council_intent):
        return {
            "mode": "relay",
            "matched_rule": "deliverable_write_action",
            "confidence_score": 0.92,
            "confidence_level": "high",
            "conflict_detected": False,
            "conflict_reason": None,
            "read_only_enforced": False,
            "host_hint_overridden": False,
            "fallback_to_manual": False,
            "sequential_eval_then_impl": False,
        }

    # Mixed evaluation + write action (e.g. "评估并重构缓存架构")
    if has_council_intent and has_write_action:
        # Check if goal asks to "给出优化方案" / "优化描述" rather than code modification
        if re.search(r"给出.{0,10}方案|优化.{0,10}(?:描述|简介|文案|README|文档)", text, re.IGNORECASE) and not re.search(
            r"代码|重构|接口|数据库|组件|页面|bug|单测|\b(?:code|refactor|api|bug|test)\b", text, re.IGNORECASE
        ):
            return {
                "mode": "council",
                "matched_rule": "deliverable_proposal_only",
                "confidence_score": 0.85,
                "confidence_level": "high",
                "conflict_detected": False,
                "conflict_reason": None,
                "read_only_enforced": False,
                "host_hint_overridden": False,
                "fallback_to_manual": False,
                "sequential_eval_then_impl": False,
            }
        # Genuine mixed evaluate + implement -> relay preserving design stage, medium confidence
        return {
            "mode": "relay",
            "matched_rule": "mixed_eval_and_implement",
            "confidence_score": 0.72,
            "confidence_level": "medium",
            "conflict_detected": False,
            "conflict_reason": None,
            "read_only_enforced": False,
            "host_hint_overridden": False,
            "fallback_to_manual": False,
            "sequential_eval_then_impl": True,
        }

    # Priority 3: Validated host hint
    if valid_hint:
        return {
            "mode": valid_hint,
            "matched_rule": f"host_hint_{valid_hint}",
            "confidence_score": 0.78 if not is_vague else 0.50,
            "confidence_level": "medium" if not is_vague else "low",
            "conflict_detected": False,
            "conflict_reason": None,
            "read_only_enforced": valid_hint == "council",
            "host_hint_overridden": False,
            "fallback_to_manual": is_vague,
            "sequential_eval_then_impl": False,
        }

    # Priority 4/5: Vague or unclassified goal -> low confidence conservative council/relay
    if is_vague:
        return {
            "mode": "council",
            "matched_rule": "low_confidence_vague_goal",
            "confidence_score": 0.30,
            "confidence_level": "low",
            "conflict_detected": False,
            "conflict_reason": "任务描述较宽泛，已保守推荐只读评估，请手动确认目标与执行模式。",
            "read_only_enforced": False,
            "host_hint_overridden": False,
            "fallback_to_manual": True,
            "sequential_eval_then_impl": False,
        }

    # Has UI or backend technical keywords without explicit verb -> relay with medium/low confidence
    if _UI_SIGNAL_RE.search(text) or _ARCH_BACKEND_SIGNAL_RE.search(text):
        return {
            "mode": "relay",
            "matched_rule": "technical_domain_default_relay",
            "confidence_score": 0.65,
            "confidence_level": "medium",
            "conflict_detected": False,
            "conflict_reason": None,
            "read_only_enforced": False,
            "host_hint_overridden": False,
            "fallback_to_manual": False,
            "sequential_eval_then_impl": False,
        }

    return {
        "mode": "council",
        "matched_rule": "ambiguous_conservative_readonly",
        "confidence_score": 0.40,
        "confidence_level": "low",
        "conflict_detected": False,
        "conflict_reason": "意图边界不明确，已保守推荐只读评估（禁止自动写入），请手动确认模式。",
        "read_only_enforced": False,
        "host_hint_overridden": False,
        "fallback_to_manual": True,
        "sequential_eval_then_impl": False,
    }


def recommend_relay_stages(
    goal: str,
    *,
    workspace_path: str | Path | None = None,
    design_context: str | None = None,
    explicit_custom_stages: Sequence[Mapping[str, Any]] | None = None,
    pinned_routes: Mapping[str, str] | None = None,
    host_profile_hint: str | None = None,
    preserve_design: bool = False,
) -> dict[str, Any]:
    """Select the minimal sufficient 2-4 stage relay chain based on task characteristics."""
    all_ids = [sid for sid, _, _ in CANONICAL_RELAY_STAGES]
    if explicit_custom_stages is not None:
        active = [str(s.get("stage_id") or f"step_{i + 1}") for i, s in enumerate(explicit_custom_stages)]
        return {
            "rule_version": PLANNER_RULE_VERSION,
            "mode": "relay",
            "profile": "custom_relay",
            "auto_pruned": False,
            "active_stages": active,
            "skipped_stages": [sid for sid in all_ids if sid not in set(active)],
            "pruning_reasons": {},
            "custom_stages": list(explicit_custom_stages),
            "confidence_score": 1.0,
            "confidence_level": "high",
            "fallback_to_manual": False,
            "matched_rule": "explicit_custom_stages",
            "summary_zh": f"自定义级联流程（{len(active)} 个节点）",
            "summary_en": f"Custom relay workflow ({len(active)} stages)",
        }

    text = (goal or "").strip()
    pinned_keys = set((pinned_routes or {}).keys()) & set(all_ids)
    has_frozen = bool(design_context and str(design_context).strip())
    valid_profile_hint = host_profile_hint if host_profile_hint in VALID_RELAY_PROFILES else None

    full_stack = bool(re.search(r"前后端|全栈|\bfull[- ]?stack\b", text, re.I))
    has_ui = full_stack or bool(_UI_SIGNAL_RE.search(text))
    complexity = task_complexity(text)
    has_arch = full_stack or bool(_ARCH_BACKEND_SIGNAL_RE.search(text) or _HIGH_IMPACT_RE.search(text))
    is_complex = complexity == "complex" or (has_ui and has_arch) or preserve_design
    is_fast_fix = (
        (complexity == "small_edit" or bool(_FAST_FIX_RE.search(text)))
        and not (has_ui and re.search(r"配色|主题|视觉设计|\b(?:theme|color scheme)\b", text, re.I))
        and not bool(_EXPLICIT_DESIGN_REQUEST_RE.search(text))
        and not is_complex
    )

    confidence_score = 0.90
    confidence_level = "high"
    fallback_to_manual = False
    matched_rule = "local_rule"

    if not text or _GENERIC_RELAY_ONLY_RE.match(text):
        profile = "full_relay"
        chosen_ids = list(all_ids)
        matched_rule = "generic_bare_relay"
        confidence_score = 0.70 if text else 0.40
        confidence_level = "medium" if text else "low"
        fallback_to_manual = not bool(text)
        reason_zh = "标准 4 节点级联流程；已按套餐配额丰度分配模型"
        reason_en = "Standard 4-stage relay; models matched by quota abundance"
    elif has_frozen:
        profile = "fast_impl"
        chosen_ids = ["implement", "verify"]
        matched_rule = "frozen_design_fast_impl"
        confidence_score = 0.96
        reason_zh = "已有冻结设计上下文，已自动省去 UI 与架构设计（2 节点极速落地）"
        reason_en = "Frozen design provided; UI & Architecture auto-skipped (2-stage fast build)"
    elif is_fast_fix:
        profile = "fast_impl"
        chosen_ids = ["implement", "verify"]
        matched_rule = "targeted_fix_fast_impl"
        confidence_score = 0.92
        reason_zh = "定位明确修复/微调任务，已自动省去前置设计（研发实现 → 测试 2 节点）"
        reason_en = "Targeted fix/tweak; design stages auto-skipped (Implement → Verify)"
    elif has_ui and not has_arch:
        profile = "ui_impl"
        chosen_ids = ["ui_design", "implement", "verify"]
        matched_rule = "ui_only_impl"
        confidence_score = 0.90
        reason_zh = "前端/交互演进任务，已自动省去后端架构设计（3 节点）"
        reason_en = "UI/interaction task; backend Architecture auto-skipped (3 stages)"
    elif has_arch and not has_ui:
        profile = "arch_impl"
        chosen_ids = ["arch_design", "implement", "verify"]
        matched_rule = "arch_backend_impl"
        confidence_score = 0.90
        reason_zh = "架构/后端逻辑任务，无界面改动已自动省去 UI 设计（3 节点）"
        reason_en = "Backend/architecture task; UI Design auto-skipped (3 stages)"
    elif has_ui and has_arch:
        profile = "full_relay"
        chosen_ids = list(all_ids)
        matched_rule = "fullstack_ui_and_arch"
        confidence_score = 0.94
        reason_zh = "同时涉及界面交互与底层架构（4 节点完整链路）"
        reason_en = "Covers both UI & architecture (4-stage full relay)"
    elif valid_profile_hint and not (valid_profile_hint == "fast_impl" and is_complex):
        profile = valid_profile_hint
        chosen_ids = {
            "fast_impl": ["implement", "verify"],
            "ui_impl": ["ui_design", "implement", "verify"],
            "arch_impl": ["arch_design", "implement", "verify"],
            "full_relay": list(all_ids),
        }[profile]
        matched_rule = f"host_profile_hint_{profile}"
        confidence_score = 0.78
        confidence_level = "medium"
        reason_zh = f"采纳宿主档位建议（{profile}，可随时恢复被裁剪节点）"
        reason_en = f"Adopted validated host profile hint ({profile})"
    else:
        # No clear UI or backend keywords: inspect workspace only as weak tie-breaker;
        # avoid mis-pruning complex tasks by keeping arch_impl or full_relay conservatively.
        has_frontend_files = False
        if workspace_path:
            wp = Path(workspace_path)
            if wp.is_dir():
                has_frontend_files = any(
                    (wp / marker).exists()
                    for marker in ("index.html", "package.json", "vite.config.ts", "vite.config.js", "next.config.js")
                )
        if not has_frontend_files and not is_complex:
            profile = "arch_impl"
            chosen_ids = ["arch_design", "implement", "verify"]
            matched_rule = "non_ui_workspace_arch_impl"
            confidence_score = 0.65
            confidence_level = "medium"
            reason_zh = "纯代码/后端仓库任务，已自动省去 UI 设计（3 节点）"
            reason_en = "Non-UI repository task; UI Design auto-skipped (3 stages)"
        else:
            profile = "full_relay"
            chosen_ids = list(all_ids)
            matched_rule = "conservative_full_relay"
            confidence_score = 0.55 if not is_complex else 0.85
            confidence_level = "low" if not is_complex else "high"
            fallback_to_manual = not is_complex
            reason_zh = "保留 4 节点完整链路，避免误裁设计节点（可手动调整）"
            reason_en = "Full-stack 4-stage relay (conservative; adjustable on card)"

    # Never drop a stage that the caller explicitly pinned
    if pinned_keys - set(chosen_ids):
        merged = set(chosen_ids) | pinned_keys
        chosen_ids = [sid for sid in all_ids if sid in merged]
        if len(chosen_ids) == len(all_ids):
            profile = "full_relay"

    skipped_ids = [sid for sid in all_ids if sid not in set(chosen_ids)]
    auto_pruned = len(skipped_ids) > 0
    return {
        "rule_version": PLANNER_RULE_VERSION,
        "mode": "relay",
        "profile": profile,
        "auto_pruned": auto_pruned,
        "complexity": complexity,
        "active_stages": chosen_ids,
        "skipped_stages": skipped_ids,
        "pruning_reasons": _pruning_reasons_for(profile, skipped_ids, has_frozen_design=has_frozen),
        "custom_stages": _stages_for_ids(chosen_ids),
        "confidence_score": round(confidence_score, 3),
        "confidence_level": confidence_level,
        "fallback_to_manual": fallback_to_manual,
        "conflict_detected": False,
        "conflict_reason": None,
        "read_only_enforced": False,
        "matched_rule": matched_rule,
        "summary_zh": f"智能推荐：级联实现 · {reason_zh}",
        "summary_en": f"Recommended: Relay · {reason_en}",
    }


def build_council_recommendation(
    *,
    skip_c: bool = True,
    confidence_score: float = 0.90,
    confidence_level: str = "high",
    conflict_detected: bool = False,
    conflict_reason: str | None = None,
    fallback_to_manual: bool = False,
    read_only_enforced: bool = False,
    matched_rule: str = "council_default",
) -> dict[str, Any]:
    reviewers = 2 if skip_c else 3
    summary_zh = f"智能推荐：并行决策（{reviewers} 路异构独立评审 + 综合裁决；自动优先各套餐充沛主力模型）"
    summary_en = f"Recommended: Council ({reviewers} diverse reviews + synthesis; abundant subscription quota prioritized)"
    if conflict_reason:
        summary_zh = f"⚠ {conflict_reason}"
        summary_en = f"⚠ Conflict/low-confidence detected: conservative read-only council recommended; confirm manually."
    return {
        "rule_version": PLANNER_RULE_VERSION,
        "mode": "council",
        "profile": "council",
        "auto_pruned": False,
        "active_stages": ["analyst_a", "analyst_b", "decision"] if skip_c else ["analyst_a", "analyst_b", "analyst_c", "decision"],
        "skipped_stages": ["analyst_c"] if skip_c else [],
        "pruning_reasons": {"analyst_c": "默认 2 路异构盲审省流（可一键恢复第 3 席）"} if skip_c else {},
        "confidence_score": round(confidence_score, 3),
        "confidence_level": confidence_level,
        "fallback_to_manual": fallback_to_manual,
        "conflict_detected": conflict_detected,
        "conflict_reason": conflict_reason,
        "read_only_enforced": read_only_enforced,
        "matched_rule": matched_rule,
        "summary_zh": summary_zh,
        "summary_en": summary_en,
    }


def plan_workflow(
    goal: str,
    *,
    workspace_path: str | Path | None = None,
    design_context: str | None = None,
    check_command: Sequence[str] | None = None,
    explicit_custom_stages: Sequence[Mapping[str, Any]] | None = None,
    pinned_routes: Mapping[str, str] | None = None,
    host_mode_hint: str | None = None,
    host_profile_hint: str | None = None,
    skip_c: bool = True,
) -> dict[str, Any]:
    """Unified deterministic planner producing mode, profile, stages, confidence, and conflict metadata."""
    mode_info = _detect_mode_and_constraints(
        goal,
        check_command=check_command,
        host_mode_hint=host_mode_hint,
    )
    if mode_info["mode"] == "council":
        return build_council_recommendation(
            skip_c=skip_c,
            confidence_score=mode_info["confidence_score"],
            confidence_level=mode_info["confidence_level"],
            conflict_detected=mode_info["conflict_detected"],
            conflict_reason=mode_info["conflict_reason"],
            fallback_to_manual=mode_info["fallback_to_manual"],
            read_only_enforced=mode_info["read_only_enforced"],
            matched_rule=mode_info["matched_rule"],
        )
    relay = recommend_relay_stages(
        goal,
        workspace_path=workspace_path,
        design_context=design_context,
        explicit_custom_stages=explicit_custom_stages,
        pinned_routes=pinned_routes,
        host_profile_hint=host_profile_hint,
        preserve_design=bool(mode_info.get("sequential_eval_then_impl")),
    )
    # Propagate mode-level confidence if lower
    if mode_info["confidence_score"] < relay["confidence_score"]:
        relay["confidence_score"] = round(mode_info["confidence_score"], 3)
        relay["confidence_level"] = mode_info["confidence_level"]
        if mode_info["fallback_to_manual"]:
            relay["fallback_to_manual"] = True
    relay["mode_matched_rule"] = mode_info["matched_rule"]
    relay["host_hint_overridden"] = mode_info["host_hint_overridden"]
    return relay


def safe_plan_workflow(
    goal: str,
    **kwargs: Any,
) -> dict[str, Any]:
    """Defensive wrapper: on any unexpected planner exception, fall back cleanly to manual selection card."""
    try:
        return plan_workflow(goal, **kwargs)
    except Exception as exc:
        return build_council_recommendation(
            skip_c=bool(kwargs.get("skip_c", True)),
            confidence_score=0.0,
            confidence_level="low",
            conflict_detected=False,
            conflict_reason=f"规划器异常（{type(exc).__name__}），已安全回退至手动选择排班。",
            fallback_to_manual=True,
            read_only_enforced=True,
            matched_rule="planner_exception_fallback",
        )
