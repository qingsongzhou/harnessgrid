"""Deterministic council task taxonomy, E/P/U complexity, and risk-floor analyzer (Chapter 6.1-6.2).

Key invariants:
- Never scores difficulty by character count or the mere word "决策" / "decision".
- Supports 7 canonical task categories plus mixed tasks (1 primary + up to 2 secondaries: 70/30 or 70/15/15).
- Separates mode-understanding confidence from task difficulty (L1..L4) and misjudgment risk floor.
- Read-only constraint does NOT imply low risk (e.g., pre-launch billing/security decisions enforce L4 floor).
- Checks input modality & decisive material availability without assuming model capability implies host-supplied input.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any, Mapping, Sequence

COUNCIL_TAXONOMY_VERSION = "council_taxonomy.v2"

LEVEL_ORDER: dict[str, int] = {"L1": 1, "L2": 2, "L3": 3, "L4": 4}
ORDER_TO_LEVEL: dict[int, str] = {1: "L1", 2: "L2", 3: "L3", 4: "L4"}


@dataclass(frozen=True)
class TaskCategorySpec:
    category_id: str
    label_zh: str
    label_en: str
    analyst_focus_zh: str
    adjudicator_checks_zh: str
    observable_metrics_zh: tuple[str, ...]
    analyst_capabilities: tuple[str, ...]
    adjudicator_capabilities: tuple[str, ...]
    prefers_long_context_on_e2: bool = False
    vision_sensitive: bool = False


COUNCIL_TASK_CATEGORIES: Mapping[str, TaskCategorySpec] = {
    "fact_verification": TaskCategorySpec(
        category_id="fact_verification",
        label_zh="事实调研、资料核对",
        label_en="Fact Research & Verification",
        analyst_focus_zh="来源定位、版本与时间、原文提取、引用对应",
        adjudicator_checks_zh="同源转述、失效来源、无法支持结论的引用",
        observable_metrics_zh=("引用支持率", "过期信息识别率"),
        analyst_capabilities=("reasoning", "verification"),
        adjudicator_capabilities=("reasoning", "verification"),
    ),
    "product_comparison": TaskCategorySpec(
        category_id="product_comparison",
        label_zh="产品与竞品对比",
        label_en="Product & Competitor Comparison",
        analyst_focus_zh="场景拆分、功能边界、用户路径、成本归一",
        adjudicator_checks_zh="是否按同一场景和成本口径比较，是否遗漏替代方案",
        observable_metrics_zh=("错误等价识别", "约束覆盖率"),
        analyst_capabilities=("reasoning",),
        adjudicator_capabilities=("reasoning", "verification"),
    ),
    "source_architecture": TaskCategorySpec(
        category_id="source_architecture",
        label_zh="源码与架构选型",
        label_en="Source Code & Architecture Selection",
        analyst_focus_zh="跨文件追踪、接口契约、数据流、复杂度推演",
        adjudicator_checks_zh="能否区分声明与实际调用，验证关键不变量",
        observable_metrics_zh=("可定位证据", "反例命中率"),
        analyst_capabilities=("reasoning", "architecture", "backend_code"),
        adjudicator_capabilities=("reasoning", "architecture", "verification"),
        prefers_long_context_on_e2=True,
    ),
    "fault_reliability": TaskCategorySpec(
        category_id="fault_reliability",
        label_zh="故障与可靠性",
        label_en="Fault Diagnosis & Reliability",
        analyst_focus_zh="时序还原、日志归因、并发与重试、最小复现设计",
        adjudicator_checks_zh="相关与因果、替代解释、验证能否排除假设",
        observable_metrics_zh=("错因排除", "验证可证伪性"),
        analyst_capabilities=("reasoning", "architecture", "backend_code", "verification"),
        adjudicator_capabilities=("reasoning", "architecture", "verification"),
    ),
    "data_quota_decision": TaskCategorySpec(
        category_id="data_quota_decision",
        label_zh="数据与配额决策",
        label_en="Data, Metrics & Quota Decision",
        analyst_focus_zh="单位换算、抽样偏差、分位数、敏感性分析",
        adjudicator_checks_zh="分母、样本独立性、极端情形及误差范围",
        observable_metrics_zh=("复算一致性", "统计陷阱识别"),
        analyst_capabilities=("reasoning", "verification"),
        adjudicator_capabilities=("reasoning", "verification"),
    ),
    "ui_multimodal_review": TaskCategorySpec(
        category_id="ui_multimodal_review",
        label_zh="UI 与多模态评审",
        label_en="UI & Multimodal Review",
        analyst_focus_zh="读图、状态变化、可访问性、跨端交互",
        adjudicator_checks_zh="截图是否支持结论，遗漏的异常路径",
        observable_metrics_zh=("视觉问题定位", "误报率"),
        analyst_capabilities=("reasoning", "frontend_ui"),
        adjudicator_capabilities=("reasoning", "frontend_ui", "verification"),
        vision_sensitive=True,
    ),
    "implementation_review": TaskCategorySpec(
        category_id="implementation_review",
        label_zh="实现方案评审",
        label_en="Implementation Plan Review",
        analyst_focus_zh="代码正确性、测试边界、兼容性、回滚设计",
        adjudicator_checks_zh="约束、修改影响面、遗漏用例",
        observable_metrics_zh=("缺陷召回", "有效测试覆盖"),
        analyst_capabilities=("reasoning", "architecture", "backend_code", "verification"),
        adjudicator_capabilities=("reasoning", "architecture", "verification"),
        prefers_long_context_on_e2=True,
    ),
}

# --- Domain signal rules (independent of prompt length or generic "决策" keyword) ---
_PAIR_COMPARISON_RE = re.compile(r"(?:与|和|\bvs\.?\b|\bversus\b).{1,36}(?:比较|对比|异同|优劣|适用|差别|定位|选型)", re.I)
_PRODUCT_CONTEXT_RE = re.compile(r"产品|竞品|商业|品牌|套餐|市场定位|\b(?:products?|competitors?|brands?|pricing)\b", re.I)
_CATEGORY_SIGNALS: dict[str, tuple[tuple[re.Pattern[str], float, str], ...]] = {
    "fact_verification": (
        (re.compile(r"更新日志|变更日志|发版说明|发行说明|changelog|release\s+notes?", re.I), 2.6, "更新日志/版本记录"),
        (re.compile(r"是否(?:明确)?(?:出现|提及|包含|记载|列出)|有无(?:明确)?提及|explicitly\s+(?:appear|mention|include|list)", re.I), 2.6, "原文明确出现核对"),
        (re.compile(r"核对(?:一份|原文|资料|引用|出处|条款|事实)|资料核对|事实核查|引用核查|原文提取|溯源|fact[- ]?check|verify\s+(?:citations?|sources?|facts?)", re.I), 2.4, "事实与出处核对"),
        (re.compile(r"白皮书|官方公告|许可证条款|版本与时间|过期来源|citation|primary\s+source", re.I), 1.4, "版本时间与引用来源"),
    ),
    "product_comparison": (
        (re.compile(r"适用情境|适用场景|定位对比|竞品|选型对比|产品对比|功能边界|用户路径|替代方案|competitor|use[- ]?cases?|positioning|product\s+comparison", re.I), 2.5, "产品场景与边界对比"),
        (_PAIR_COMPARISON_RE, 2.0, "双对象/多对象适用性比较"),
        (re.compile(r"成本归一|商业模式|套餐对比|工作流对比|成本边界|pricing|workflow\s+comparison|cost\s+boundary", re.I), 1.6, "工作流或成本口径对比"),
    ),
    "source_architecture": (
        (re.compile(r"源码|源代码|代码库|两个项目源码|仓库代码|source\s+code|codebase", re.I), 3.2, "源码级核查"),
        (re.compile(r"跨文件|调用链|接口契约|数据流|模块边界|依赖关系|不变量|状态机架构|架构选型|call\s+chain|cross[- ]?file|interface\s+contract|data\s+flow|invariant|architecture\s+selection", re.I), 2.6, "跨文件架构与调用契约"),
        (re.compile(r"架构(?:演进|对比|边界|复杂度)|系统架构|复杂度推演|system\s+architecture", re.I), 1.8, "系统架构复杂度推演"),
    ),
    "fault_reliability": (
        (re.compile(r"重试|幂等|重复扣费|双花|扣费风险|丢单|脑裂|死锁|竞态|崩溃窗口|雪崩|retry|idempoten\w*|double[- ]?charg\w*|duplicate\s+billing|race\s+condition|deadlock|crash\s+window", re.I), 3.0, "重试幂等与并发故障风险"),
        (re.compile(r"故障|可靠性|线上事故|时序还原|日志归因|最小复现|恢复链路|容灾|降级故障|outage|incident|reliability|root\s+cause|minimal\s+repro", re.I), 2.4, "故障归因与可靠性验证"),
    ),
    "data_quota_decision": (
        (re.compile(r"\bP(?:50|90|95|99|999)\b|分位数|百分位|percentile|quantile", re.I), 3.2, "分位数指标核验"),
        (re.compile(r"统计口径|分母|抽样偏差|样本独立|敏感性分析|置信区间|均值|中位数|单位换算|误差范围|denominator|sampling\s+bias|statistical|confidence\s+interval|sensitivity\s+analysis", re.I), 2.8, "统计口径与样本分母分析"),
        (re.compile(r"重放.{0,12}(?:配额|耗时|统计|数据|表格)|复算|配额测算|耗时统计|recompute|replay\s+(?:metrics?|stats?|quota)", re.I), 2.2, "数据配额与耗时统计重放"),
    ),
    "ui_multimodal_review": (
        (re.compile(r"截图|读图|看图|视觉稿|录屏帧|图片对比|screenshots?|visual\s+inspection|image\s+comparison", re.I), 3.2, "截图/视觉多模态证据"),
        (re.compile(r"(?:手机|移动端|桌面端|两端|iOS|Android|跨端).{0,18}(?:看不到|不显示|空白|卡片|界面|错位|遮挡|渲染|交互)|mobile.{0,20}(?:card|invisible|missing|render|ui)", re.I), 2.6, "跨端界面可见性与状态异常"),
        (re.compile(r"交互规范|可访问性|无障碍|UI\s*评审|视觉问题|界面状态|accessibility|\ba11y\b|interaction\s+spec|ui\s+review", re.I), 2.0, "交互规范与界面可访问性"),
    ),
    "implementation_review": (
        (re.compile(r"(?:实现|技术|上线前|改造|重构|迁移|补丁|PR)方案.{0,10}(?:评审|审查|决策|核查|把关)|评审.{0,14}(?:实现|改造|重构|迁移|回滚)方案|implementation\s+(?:plan\s+)?review|design\s+review|pre[- ]?launch\s+review", re.I), 2.6, "上线/实现方案把关评审"),
        (re.compile(r"回滚设计|兼容性|修改影响面|测试边界|遗漏用例|代码正确性|上线前.{0,10}(?:只读)?(?:评审|评估|决策|检查)|rollback\s+design|backward\s+compatibility|blast\s+radius|test\s+boundary", re.I), 2.2, "兼容性、影响面与回滚边界"),
    ),
}

_NON_SOURCE_SCOPE_LIMIT_RE = re.compile(
    r"仅依据.{0,16}(?:说明|介绍|文档|材料|简介)|不看源码|不涉及源码|仅从产品(?:说明|层面|介绍)"
    r"|\bonly\s+based\s+on\s+(?:the\s+)?(?:provided\s+)?(?:descriptions?|docs?|summaries)\b",
    re.I,
)

# --- Modality & host input verification signals ---
_DIRECT_VISION_REQUIRED_RE = re.compile(
    r"截图|原图|读图|看图|图片|图像|照片|视觉稿|截屏|屏幕快照|screenshots?|images?\b|screen\s+captures?",
    re.I,
)
_DUAL_VISION_REQUIRED_RE = re.compile(
    r"(?:只|仅)(?:提供|根据|依据|有)(?:[一二两三四五六七八九十\d]+张)?(?:截图|原图|图片)"
    r"|(?:不提供|没有|无)(?:任何)?(?:文字说明|文字记录|文字描述|转写)"
    r"|无(?:文字)?转写|没有(?:文字|状态)(?:转写|记录|描述)|去掉(?:截图)?转写|仅提供截图|只有截图"
    r"|\b(?:both\s+analysts?\s+must\s+inspect\s+screenshots?|no\s+(?:text\s+)?transcript|screenshots?\s+only)\b",
    re.I,
)
_EQUIVALENT_TEXT_OR_SPEC_RE = re.compile(
    r"交互规范|状态记录|日志|DOM|转写|文字说明|文字记录|规范文档|interaction\s+spec|state\s+log|transcript",
    re.I,
)

# --- E / P / U Complexity Signals ---
_SINGLE_GIVEN_MATERIAL_RE = re.compile(
    r"(?:一份|单份|单个|一段|这篇|该份)(?:已给)?(?:更新日志|文档|说明|材料|报告|文本|日志|表格|清单)"
    r"|\b(?:a\s+single|one\s+provided|this\s+single)\s+(?:changelog|document|file|note|snippet|table)\b",
    re.I,
)
_MULTI_HOMOGENEOUS_MATERIAL_RE = re.compile(
    r"(?:两份|多份|两个|三份|多篇|两张)(?:已给|同类)?(?:说明|介绍|文档|报告|材料|表格|统计|口径|结论)"
    r"|重放.{0,14}(?:统计口径|表格|数据)"
    r"|\b(?:two|multiple)\s+(?:provided\s+)?(?:descriptions?|documents?|tables?|reports?|summaries)\b",
    re.I,
)
_CROSS_SYSTEM_OR_HETEROGENEOUS_EVIDENCE_RE = re.compile(
    r"(?:源码|源代码|代码库).{0,24}(?:文档|工作流|成本|日志|账本|配置)"
    r"|(?:文档|说明).{0,24}(?:源码|源代码|两个项目源码|工作流)"
    r"|两个项目源码|跨仓库|跨文件|跨系统|跨服务"
    r"|(?:两端|手机.{0,8}桌面|多端)?截图.{0,16}(?:交互规范|日志|源码|DOM|协议)"
    r"|(?:计费|扣费|账本).{0,20}(?:重试|幂等|上线|网关|状态机)"
    r"|\b(?:source\s+code\s+and\s+docs?|two\s+projects?'?\s+source|cross[- ]?(?:repo|system|service)|screenshots?\s+and\s+spec)\b",
    re.I,
)

_LITERAL_EXTRACT_OR_CHECK_RE = re.compile(
    r"核对.{0,24}是否(?:明确)?(?:出现|提及|包含|列出)|是否明确出现|摘录|提取原文|逐条核对原文"
    r"|\b(?:check\s+whether.{0,30}explicitly\s+(?:appears?|mentioned)|literal\s+check|extract\s+verbatim)\b",
    re.I,
)
_DEEP_CAUSAL_OR_DEDUCTIVE_RE = re.compile(
    r"因果|根因|反例|可证伪|不变量|跨文件追踪|调用链|边界核查|源码.{0,18}核查"
    r"|重放.{0,16}口径|分母|分位数|\bP(?:95|99|999)\b|同时成立|敏感性分析|统计陷阱"
    r"|重试.{0,12}幂等|幂等.{0,12}方案|重复扣费|崩溃窗口|竞态|死锁|并发冲突|一致性证明"
    r"|\b(?:causal|counterexample|falsifi\w*|invariant|idempoten\w*|percentile|denominator|crash\s+window|race\s+condition)\b",
    re.I,
)
_COMPARISON_OR_TRADEOFF_RE = re.compile(
    r"比较|对比|适用情境|优劣|利弊|权衡|取舍|可见原因|选型|评估|评审|分析|判断"
    r"|\b(?:compare|comparison|trade[- ]?offs?|applicability|visible\s+cause|evaluate|review|assess)\b",
    re.I,
)

_EXPLICIT_CLEAR_CRITERIA_RE = re.compile(
    r"是否明确出现|口径明确|明确记载|原文是否有|\bexplicitly\s+(?:appears?|stated|mentioned)\b",
    re.I,
)
_CONFLICTING_EVIDENCE_OR_COMPETING_HYPOTHESES_RE = re.compile(
    r"相反的.{0,14}结论|能否同时成立|证据冲突|互相矛盾|截然相反|多个竞争性解释|罗生门"
    r"|重复扣费风险|双花风险|共同遗漏|崩溃窗口|隐蔽竞态"
    r"|\b(?:opposite\s+conclusions?|simultaneously\s+hold|conflicting\s+evidence|contradictory|competing\s+explanations?|double[- ]?charge\s+risk)\b",
    re.I,
)
_AMBIGUOUS_OR_INCOMPLETE_RE = re.compile(
    r"适用情境|功能边界|成本边界|工作流|可见原因|看不到|为什么不显示|信息不全|标准有歧义|取舍|选型|上线前"
    r"|\b(?:applicable\s+scenarios?|cost\s+boundary|visible\s+cause|not\s+visible|ambiguous|incomplete)\b",
    re.I,
)

# --- Misjudgment consequence / risk floor signals (6.1: read-only != low risk) ---
def _instruction_contexts(text: str):
    """Keep adjacent object/constraint fragments together within one instruction."""
    previous = ""
    for raw in re.split(r"[。！？；.!?;\n]+", text):
        fragment = raw.strip()
        if not fragment:
            continue
        if re.match(r"另(?:一|外)|下一个任务|新任务|separately\b|next task\b", fragment, re.I):
            previous = ""
        yield f"{previous}，{fragment}" if previous else fragment
        previous = fragment


def _requires_independent_images(text: str) -> bool:
    # An explicit per-seat requirement overrides any transcript in the brief.
    for clause in _instruction_contexts(text):
        if re.search(r"(?:不附|不含|不提供|无|没有|缺少|未提供).{0,6}(?:文字版|文字说明|转写|文字记录|文字描述)", clause):
            return True
        clause = re.sub(r"(?:无需|不必|不要求|不需要)[^，,]*", "", clause)
        if (re.search(r"双方|两方|二者|两者|两人|两位|各方|各自|各席|两路|双路|分别由|(?:两|二|2|双|每|各|所有|全部|每一)(?:名|位|个|路)?(?:分析|评审|审核|席位|专家|模型|成员|席|观察员)|(?<![a-z])(?:A|甲|一号)\s*(?:[、和与及/＋+]|以及|and)?\s*(?:B|乙|二号)(?![a-z])|\b(?:both|each|every|all)\b", clause, re.I)
                and re.search(r"独立|各自|均需|均须|分别|都要|必须|各看|均应|亲自|读图|看图|目视|查看原图|看截图|independent|inspect|examine|review", clause, re.I)
                and _DIRECT_VISION_REQUIRED_RE.search(clause)):
            return True
    return False


def _high_impact_operation(text: str) -> bool:
    # Detect the affected resource independently of verb order or adverbs.
    for clause in _instruction_contexts(text):
        destructive = re.search(
            r"删除|抹除|清空|清除|销毁|擦除|抹去|删掉|删库|清库|格式化|清零|移除|清洗掉|丢弃|覆盖|清掉|清理掉"
            r"|\b(?:delet\w*|eras\w*|purg\w*|wip\w*|destroy\w*|truncat\w*|drop|overwrit\w*)\b", clause, re.I)
        sensitive = re.search(
            r"生产库|生产环境|线上库|正式库|账本|个人信息|不可恢复|不可逆|无法恢复"
            r"|(?:客户|用户|订单|账户|永久|彻底|全部|所有|全量).{0,10}(?:数据|记录|资料|信息|备份|明细|档案|账号|历史)"
            r"|\b(?:prod(?:uction)?|irreversibl\w*|permanent\w*|(?:customer|user|order|client)s?\s+(?:data\w*|records?|accounts?|history))\b",
            clause, re.I)
        if destructive and sensitive:
            return True
        production = re.search(r"生产环境|生产系统|生产库|正式环境|线上环境|正式服|现网|\bprod(?:uction)?\b", clause, re.I)
        release = re.search(r"上线|投产|上架|发版|切流|回滚|推向|灰度|放量|发布|投放|部署|变更|迁移|切换|放行|推至|推到|\b(?:deploy\w*|release\w*|roll\s*(?:out|back)|push\w*|migrat\w*|cutover)\b", clause, re.I)
        if production and release:
            return True
    return False


_L4_HIGH_RISK_RE = re.compile(
    r"(?:计费|支付|收款|扣款|扣费|资金|交易|转账|退款|鉴权|安全).{0,32}(?:上线|投产|发布|放行|生产部署)"
    r"|(?:上线|投产|放行|部署).{0,32}(?:计费|支付|收款|扣款|扣费|资金|交易|转账|退款|鉴权)"
    r"|(?:部署|发布|推送|推到|推至|切换|迁移|更新|投放|上线).{0,16}(?:生产|正式环境|线上环境)"
    r"|永久(?:清空|删除|擦除|销毁|抹除)|(?:清空|删除|擦除|销毁|抹除)(?:所有|全部|全量).{0,12}(?:数据|记录|备份)"
    r"|(?:生产环境|生产系统|线上环境|正式环境).{0,16}(?:部署|发布|变更|切换|迁移|上线)"
    r"|\b(?:deploy\w*|release|roll\s*out|push)\b.{0,40}\bprod(?:uction)?\b|"
    r"重复扣费|扣费风险|资金损失|账本不一致|错账|不可逆(?:损失|变更|删除)|数据丢失|删库"
    r"|重大安全|鉴权绕过|越权访问|密钥泄露|生产(?:放行|上线前|事故|故障决策)|上线前(?:只读)?(?:决策|放行|把关).{0,24}(?:计费|扣费|支付|安全|迁移|删除)"
    r"|(?:计费|支付|扣费).{0,24}上线前(?:只读)?(?:决策|评审|放行)"
    r"|\b(?:double\s+charg\w*|duplicate\s+billing|financial\s+loss|irreversible|data\s+loss|security\s+breach|auth\s+bypass|production\s+go[-/]?no[-/]?go)\b",
    re.I,
)
_L3_SUBSTANTIAL_RISK_RE = re.compile(
    r"跨系统变更|跨项目|实质成本|预算调整|配额策略|架构选型|协议破坏性变更|数据库迁移|核心链路"
    r"|\b(?:cross[- ]?system\s+change|substantial\s+cost|architecture\s+selection|schema\s+migration|breaking\s+change)\b",
    re.I,
)

# --- Missing decisive evidence hints (6.1 & 6.8 professional threshold checks) ---
_LEDGER_MENTION_RE = re.compile(r"账本核对|对账单|账本快照|ledger\s+reconciliation|ledger\s+log", re.I)
_DENOMINATOR_PROVIDED_RE = re.compile(r"原始样本|样本总数|分母明细|raw\s+samples?|sample\s+size\s+n\s*=", re.I)


@dataclass(frozen=True)
class CouncilTaskAnalysis:
    taxonomy_version: str
    primary_category: str
    primary_label_zh: str
    secondary_categories: tuple[str, ...]
    category_weights: Mapping[str, float]
    category_matched_signals: Mapping[str, tuple[str, ...]]
    evidence_scope_e: int
    reasoning_depth_p: int
    controversy_u: int
    epu_sum: int
    base_level: str
    risk_tier: str  # minor_reversible | substantial_cost_or_cross_system | irreversible_security_or_production
    risk_floor: str
    final_level: str
    epu_reasons: Mapping[str, tuple[str, ...]]
    risk_reasons: tuple[str, ...]
    read_only_requested: bool
    explicit_council_requested: bool
    single_route_hint: str | None
    analyst_required_capabilities: tuple[str, ...]
    specialist_analyst_capabilities: tuple[str, ...]
    adjudicator_required_capabilities: tuple[str, ...]
    d_requires_vision: bool
    requires_dual_vision: bool
    has_equivalent_text_or_spec: bool
    host_images_verified: bool
    prefers_long_context: bool
    missing_decisive_evidence: tuple[str, ...]
    adjudicator_checks_zh: tuple[str, ...]
    analyst_focus_zh: tuple[str, ...]
    observable_metrics_zh: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "taxonomy_version": self.taxonomy_version,
            "primary_category": self.primary_category,
            "primary_label_zh": self.primary_label_zh,
            "secondary_categories": list(self.secondary_categories),
            "category_weights": dict(self.category_weights),
            "category_matched_signals": {k: list(v) for k, v in self.category_matched_signals.items()},
            "epu": {
                "E": self.evidence_scope_e,
                "P": self.reasoning_depth_p,
                "U": self.controversy_u,
                "sum": self.epu_sum,
                "base_level": self.base_level,
                "reasons": {k: list(v) for k, v in self.epu_reasons.items()},
            },
            "risk": {
                "risk_tier": self.risk_tier,
                "risk_floor": self.risk_floor,
                "final_level": self.final_level,
                "reasons": list(self.risk_reasons),
                "read_only_requested": self.read_only_requested,
                "read_only_not_low_risk": bool(
                    self.read_only_requested and LEVEL_ORDER[self.risk_floor] >= 3
                ),
            },
            "final_level": self.final_level,
            "explicit_council_requested": self.explicit_council_requested,
            "single_route_hint": self.single_route_hint,
            "analyst_required_capabilities": list(self.analyst_required_capabilities),
            "specialist_analyst_capabilities": list(self.specialist_analyst_capabilities),
            "adjudicator_required_capabilities": list(self.adjudicator_required_capabilities),
            "modality": {
                "d_requires_vision": self.d_requires_vision,
                "requires_dual_vision": self.requires_dual_vision,
                "has_equivalent_text_or_spec": self.has_equivalent_text_or_spec,
                "host_images_verified": self.host_images_verified,
                "prefers_long_context": self.prefers_long_context,
            },
            "missing_decisive_evidence": list(self.missing_decisive_evidence),
            "adjudicator_checks_zh": list(self.adjudicator_checks_zh),
            "analyst_focus_zh": list(self.analyst_focus_zh),
            "observable_metrics_zh": list(self.observable_metrics_zh),
        }


def brief_comparison(goal: str) -> bool:
    """Bounded general-knowledge comparisons only, never evidence or selection requests."""
    if len(goal) > 220 or not re.search(r"(?<![零一二两三四五六七八九十百\d])(?:[一二两三四五1-5]\s*句话?|[1-5]\s+sentences?\b)", goal, re.I):
        return False
    text = re.sub(r"禁止修改文件|禁止执行命令|只读", "", goal)
    return bool(
        _COMPARISON_OR_TRADEOFF_RE.search(text)
        and not re.search(
            r"材料|附件|文件|源码|工作区|项目|仓库|本地|代码|引用|证据|检索|搜索|联网|最新|当前|"
            r"推荐|选型|方案|决策依据|风险|评估|上线|安全|费用|价格|数据|根据|结合|版本|文档|验证|"
            r"https?://|repo|workspace|file|source|cite|search|latest|current|recommend|choose|project|based on",
            text, re.I)
        and not any(pattern.search(text) for pattern in (
            _L4_HIGH_RISK_RE, _L3_SUBSTANTIAL_RISK_RE, _DEEP_CAUSAL_OR_DEDUCTIVE_RE,
            _CONFLICTING_EVIDENCE_OR_COMPETING_HYPOTHESES_RE, _AMBIGUOUS_OR_INCOMPLETE_RE,
        ))
        and not _high_impact_operation(text)
    )


def analyze_council_task(
    goal: str,
    *,
    read_only_requested: bool = False,
    explicit_council_requested: bool = False,
    provided_inputs: Mapping[str, Any] | None = None,
) -> CouncilTaskAnalysis:
    """Classify a council goal into 7 categories (+ up to 2 secondaries), E/P/U (0..2), and risk floor."""
    text = (goal or "").strip()
    # Normalize equivalent evidence and consequence signals before category and risk scoring.
    text = re.sub(
        r"(?:重复|多次|二次|双重|再次|两次)(?:扣费|扣款|收费|扣钱|支付|收款|划扣)"
        r"|(?:扣|收|划扣|支付)(?:了|款|费|钱|款项|取|除){0,3}(?:两|二|多|2)次"
        r"|\b(?:charg(?:ed|ing|e)|bill(?:ed|ing)?|debit(?:ed)?)\s+twice\b|\bduplicate\s+charges?\b",
        "重复扣费", text, flags=re.I,
    )
    text = re.sub(
        r"(?:两|多|三|四|[2-9]\d*)\s*个?\s*(?:代码仓库|仓库|项目|代码库|repos?)(?:的)?(?:源代码|源码|代码)"
        r"|(?:源代码|源码).{0,8}(?:两个|多个|跨)(?:仓库|项目|代码库)",
        "两个项目源码", text, flags=re.I,
    )
    inputs = dict(provided_inputs or {})
    brief = not inputs and brief_comparison(goal)
    general_comparison = (
        brief and not _PRODUCT_CONTEXT_RE.search(text)
        and bool(re.search(r"对比|比较|异同|差异|优劣|\b(?:compare|comparison|trade[- ]?offs?)\b", text, re.I))
    )

    # 1. Score the 7 task categories using structural domain signals
    cat_scores: dict[str, float] = {}
    cat_hits: dict[str, list[str]] = {}
    non_source_limited = bool(_NON_SOURCE_SCOPE_LIMIT_RE.search(text)) and not bool(
        re.search(r"补充.{0,16}源码|两个项目源码|结合源码|看源码|\bwith\s+source\s+code\b", text, re.I)
    )

    for cat_id, patterns in _CATEGORY_SIGNALS.items():
        if cat_id == "source_architecture" and non_source_limited:
            continue
        score = 0.0
        hits: list[str] = []
        for regex, weight, label in patterns:
            # A pair of objects alone gives no product context for a short knowledge question.
            if general_comparison and regex is _PAIR_COMPARISON_RE:
                continue
            if regex.search(text):
                score += weight
                hits.append(label)
        if score > 0:
            cat_scores[cat_id] = round(score, 3)
            cat_hits[cat_id] = hits

    brief_facts = False
    if not cat_scores:
        if _LITERAL_EXTRACT_OR_CHECK_RE.search(text):
            primary_cat = "fact_verification"
            cat_hits[primary_cat] = ["基础原文核对"]
        elif general_comparison:
            brief_facts = True
            primary_cat = "fact_verification"
            cat_hits[primary_cat] = ["无外部材料的简短知识对比"]
        else:
            primary_cat = "product_comparison"
            cat_hits[primary_cat] = ["通用多视角评估对比"]
        secondaries: tuple[str, ...] = ()
    else:
        ordered = sorted(
            cat_scores.items(),
            key=lambda kv: (kv[1], list(COUNCIL_TASK_CATEGORIES.keys()).index(kv[0]) * -0.001),
            reverse=True,
        )
        primary_cat, top_score = ordered[0]
        sec_list: list[str] = []
        for cid, sc in ordered[1:]:
            if len(sec_list) >= 2:
                break
            if sc >= 1.5 and sc >= 0.35 * top_score:
                sec_list.append(cid)
        secondaries = tuple(sec_list)

    if len(secondaries) == 0:
        weights = {primary_cat: 1.0}
    elif len(secondaries) == 1:
        weights = {primary_cat: 0.70, secondaries[0]: 0.30}
    else:
        weights = {primary_cat: 0.70, secondaries[0]: 0.15, secondaries[1]: 0.15}

    active_cats = (primary_cat, *secondaries)

    # 2. Modality & host input checks (6.2: model capability != host passed image)
    has_vision_signal = bool(_DIRECT_VISION_REQUIRED_RE.search(text)) or inputs.get("requires_vision") is True
    explicit_no_transcript = (inputs.get("has_visual_transcript") is False
                              or bool(_DUAL_VISION_REQUIRED_RE.search(text))
                              or _requires_independent_images(text))
    has_equiv_text = (
        False
        if explicit_no_transcript
        else (bool(_EQUIVALENT_TEXT_OR_SPEC_RE.search(text)) or inputs.get("has_visual_transcript") is True)
    )
    d_requires_vision = has_vision_signal
    # A text-only analyst is eligible only with an identified equivalent source.
    requires_dual_vision = has_vision_signal and not has_equiv_text
    host_images_verified = bool(inputs.get("images_attached") is True)

    # 3. E / P / U Complexity Scoring (0..2 each, never by character length or "决策" word)
    e_reasons: list[str] = []
    if _CROSS_SYSTEM_OR_HETEROGENEOUS_EVIDENCE_RE.search(text) or (
        "source_architecture" in active_cats and re.search(
            r"文档|工作流|成本|(?:两|多|三|[2-9])个?(?:项目|仓库|代码库)|跨仓库|\b(?:two|multiple)\s+repos(?:itories)?\b", text, re.I)
    ):
        e_score = 2
        e_reasons.append("跨源码/文档/截图规范/运行记录或跨系统多源证据 (E=2)")
    elif brief:
        e_score = 0
        e_reasons.append("简短常识对比，无外部材料 (E=0)")
    elif _SINGLE_GIVEN_MATERIAL_RE.search(text) and not _MULTI_HOMOGENEOUS_MATERIAL_RE.search(text):
        e_score = 0
        e_reasons.append("单份已给材料范围内核对 (E=0)")
    elif _MULTI_HOMOGENEOUS_MATERIAL_RE.search(text) or (
        primary_cat in {"product_comparison", "data_quota_decision"}
        and re.search(r"与|和|两个|两份|对比|比较|\bvs\.?\b|\btwo\b", text, re.I)
    ):
        e_score = 1
        e_reasons.append("多份同类材料或双对象同层对比 (E=1)")
    elif len(active_cats) >= 2 and primary_cat in {"fault_reliability", "implementation_review", "source_architecture"}:
        e_score = 2
        e_reasons.append("跨模块实现与可靠性综合材料 (E=2)")
    else:
        e_score = 0
        e_reasons.append("单点或未附加多源跨系统材料 (E=0)")

    p_reasons: list[str] = []
    if _LITERAL_EXTRACT_OR_CHECK_RE.search(text) and not _DEEP_CAUSAL_OR_DEDUCTIVE_RE.search(text):
        p_score = 0
        p_reasons.append("原文提取与明确出现与否核对 (P=0)")
    elif _DEEP_CAUSAL_OR_DEDUCTIVE_RE.search(text):
        p_score = 2
        p_reasons.append("因果诊断、约束/统计推演或反例与边界验证 (P=2)")
    elif _COMPARISON_OR_TRADEOFF_RE.search(text):
        p_score = 1
        p_reasons.append("场景比较、可见原因对照与取舍解释 (P=1)")
    else:
        p_score = 0
        p_reasons.append("基础信息整理提取 (P=0)")

    u_reasons: list[str] = []
    if _CONFLICTING_EVIDENCE_OR_COMPETING_HYPOTHESES_RE.search(text):
        u_score = 2
        u_reasons.append("关键证据/结论冲突或存在高隐蔽共同盲点与竞争解释 (U=2)")
    elif _EXPLICIT_CLEAR_CRITERIA_RE.search(text) and p_score == 0:
        u_score = 0
        u_reasons.append("核对口径明确无歧义 (U=0)")
    elif _AMBIGUOUS_OR_INCOMPLETE_RE.search(text) or e_score >= 1 or p_score >= 1:
        u_score = 1 if (e_score + p_score >= 2 or _AMBIGUOUS_OR_INCOMPLETE_RE.search(text)) else 0
        if u_score == 1:
            u_reasons.append("适用边界/隐含前提有歧义或局部信息待核实 (U=1)")
        else:
            u_reasons.append("口径相对直接 (U=0)")
    else:
        u_score = 0
        u_reasons.append("口径明确 (U=0)")

    epu_sum = e_score + p_score + u_score
    if epu_sum <= 1:
        base_level = "L1"
    elif epu_sum <= 3:
        base_level = "L2"
    elif epu_sum <= 5:
        base_level = "L3"
    else:
        base_level = "L4"

    # 4. Misjudgment Consequence & Risk Floor (6.1: read-only != low risk)
    risk_reasons: list[str] = []
    if _L4_HIGH_RISK_RE.search(text) or _high_impact_operation(text):
        risk_tier = "irreversible_security_or_production"
        risk_floor = "L4"
        risk_reasons.append("涉及重复扣费/资金账本、重大安全或生产上线关键决策，误判后果严重，风险下限直达 L4")
        if read_only_requested:
            risk_reasons.append("只读决策不等于低风险：上线前计费/安全放行仍按 L4 最高门槛审核")
    elif _L3_SUBSTANTIAL_RISK_RE.search(text) or (
        "source_architecture" in active_cats and re.search(r"成本边界|跨项目|工作流", text, re.I)
    ):
        risk_tier = "substantial_cost_or_cross_system"
        risk_floor = "L3"
        risk_reasons.append("涉及实质成本边界、架构选型或跨系统契约，风险下限至少 L3")
    else:
        risk_tier = "minor_reversible"
        risk_floor = "L1"
        risk_reasons.append("可逆分析或低外溢影响，不额外抬升风险下限")

    final_level = ORDER_TO_LEVEL[max(LEVEL_ORDER[base_level], LEVEL_ORDER[risk_floor])]

    # 5. Union of capabilities & specialist requirements
    prefers_long_ctx = bool(
        e_score >= 2
        and any(COUNCIL_TASK_CATEGORIES[c].prefers_long_context_on_e2 for c in active_cats)
    )
    d_caps: list[str] = ["reasoning", "verification"]
    for cid in active_cats:
        for cap in COUNCIL_TASK_CATEGORIES[cid].adjudicator_capabilities:
            if cap not in d_caps:
                d_caps.append(cap)
    if d_requires_vision and "multimodal" not in d_caps:
        d_caps.append("multimodal")

    # Baseline analyst floor capabilities (every analyst seat must at least reason)
    analyst_base_caps: list[str] = ["reasoning"]
    if requires_dual_vision:
        analyst_base_caps.append("multimodal")

    # Specialist capabilities required by at least one analyst seat in the (A, B) pair
    specialist_caps: list[str] = []
    for cid in active_cats:
        for cap in COUNCIL_TASK_CATEGORIES[cid].analyst_capabilities:
            if cap != "reasoning" and cap not in specialist_caps:
                specialist_caps.append(cap)
    if has_vision_signal and "multimodal" not in specialist_caps:
        specialist_caps.append("multimodal")
    if prefers_long_ctx and "long_context" not in specialist_caps:
        specialist_caps.append("long_context")

    # 6. Missing decisive evidence hints (6.1: cannot solve missing evidence solely by upgrading tier)
    missing_evidence: list[str] = []
    if has_vision_signal and not host_images_verified:
        missing_evidence.append(
            "宿主尚未证实已传入原始截图文件（模型具备 multimodal 标签不代表宿主已附图，请核实截图输入或补充状态转写）"
        )
    if requires_dual_vision:
        missing_evidence.append("缺少截图等价文字与状态转写记录，所有参与目视判断的席位均须具备原生读图能力")
    if re.search(r"重复扣费|计费重试|扣费|账本|billing|ledger", text, re.I) and (
        inputs.get("has_ledger_evidence") is False or not _LEDGER_MENTION_RE.search(text)
    ):
        missing_evidence.append("若缺少账本核对与幂等键落库对账证据，裁决席应暂缓放行并列出最小补证清单")
    if primary_cat == "data_quota_decision" and (
        inputs.get("has_denominator_details") is False or not _DENOMINATOR_PROVIDED_RE.search(text)
    ):
        missing_evidence.append("需核对两份统计表的样本分母、过滤条件与分位数算法定义；若分母不可核对须明确缺口")

    primary_spec = COUNCIL_TASK_CATEGORIES[primary_cat]
    if brief_facts:
        primary_spec = replace(
            primary_spec, label_zh="简短知识对比",
            analyst_focus_zh="按相同维度说明关键差异，遵守句数限制",
            adjudicator_checks_zh="核对差异是否准确、适用条件是否清楚、是否符合指定句数",
            observable_metrics_zh=("事实准确性", "句数符合度"),
        )
    single_route_hint: str | None = None
    if final_level == "L1" and not explicit_council_requested:
        single_route_hint = f"当前为 L1 {primary_spec.label_zh}，若无需多模型交叉复核可改用单路核对（不会自动更改已选议会模式）。"

    adj_checks: list[str] = []
    ana_focus: list[str] = []
    obs_metrics: list[str] = []
    for cid in active_cats:
        spec = primary_spec if cid == primary_cat else COUNCIL_TASK_CATEGORIES[cid]
        if spec.adjudicator_checks_zh not in adj_checks:
            adj_checks.append(spec.adjudicator_checks_zh)
        if spec.analyst_focus_zh not in ana_focus:
            ana_focus.append(spec.analyst_focus_zh)
        for m in spec.observable_metrics_zh:
            if m not in obs_metrics:
                obs_metrics.append(m)

    return CouncilTaskAnalysis(
        taxonomy_version=COUNCIL_TAXONOMY_VERSION,
        primary_category=primary_cat,
        primary_label_zh=primary_spec.label_zh,
        secondary_categories=secondaries,
        category_weights=weights,
        category_matched_signals={cid: tuple(cat_hits.get(cid, ())) for cid in active_cats},
        evidence_scope_e=e_score,
        reasoning_depth_p=p_score,
        controversy_u=u_score,
        epu_sum=epu_sum,
        base_level=base_level,
        risk_tier=risk_tier,
        risk_floor=risk_floor,
        final_level=final_level,
        epu_reasons={
            "E": tuple(e_reasons),
            "P": tuple(p_reasons),
            "U": tuple(u_reasons),
        },
        risk_reasons=tuple(risk_reasons),
        read_only_requested=read_only_requested,
        explicit_council_requested=explicit_council_requested,
        single_route_hint=single_route_hint,
        analyst_required_capabilities=tuple(analyst_base_caps),
        specialist_analyst_capabilities=tuple(specialist_caps),
        adjudicator_required_capabilities=tuple(d_caps),
        d_requires_vision=d_requires_vision,
        requires_dual_vision=requires_dual_vision,
        has_equivalent_text_or_spec=has_equiv_text,
        host_images_verified=host_images_verified,
        prefers_long_context=prefers_long_ctx,
        missing_decisive_evidence=tuple(missing_evidence),
        adjudicator_checks_zh=tuple(adj_checks),
        analyst_focus_zh=tuple(ana_focus),
        observable_metrics_zh=tuple(obs_metrics),
    )
