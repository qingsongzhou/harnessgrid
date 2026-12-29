"""Chapter 6.5 Council Adjudication Protocol: anonymization, quorum/perspective gate, prompt & output parser.

Core guarantees:
- Strips model names, model families, route IDs, billing modes, and ranking scores from reports shown to D.
- Supports deterministic report-order permutation so blind evaluations can verify order-swap invariance.
- Requires >= 2 valid independent reports AND checks critical specialist perspective coverage.
- For L3/L4 tasks, instructs D to state judgment criteria and rejection conditions before weighing reports
  (without falsely claiming separate-process blind pre-judgment in a single-call prompt).
- Supports 5 explicit outcomes: ADOPT_A, ADOPT_B (or ADOPT_C), SYNTHESIZE, REJECT_ALL (requires counterevidence),
  and DEFER (requires minimal missing-evidence checklist).
- Discloses host spot-check limitations honestly; never implicitly launches extra seats, web calls, or charges.
- Adjudication never authorizes write or production execution (`authorizes_execution = False`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ..security import sha256_bytes
from .council_taxonomy import LEVEL_ORDER, CouncilTaskAnalysis, brief_comparison

ADJUDICATION_PROTOCOL_VERSION = "adjudication_protocol.v2"
VALID_ADJUDICATION_OUTCOMES = frozenset(
    {"ADOPT_A", "ADOPT_B", "ADOPT_C", "SYNTHESIZE", "REJECT_ALL", "DEFER"}
)

_SEAT_CODE = {
    "analyst_a": "A",
    "analyst_b": "B",
    "analyst_c": "C",
}


@dataclass(frozen=True)
class AnonymizedReport:
    display_index: int
    stage_id: str
    seat_label: str  # "Report A (analyst_a)" etc. — zero model/family/cost/score metadata
    sha256_prefix: str
    content: str


def anonymize_analyst_reports(
    collected: Mapping[str, Mapping[str, Any]],
    *,
    seat_order: Sequence[str] | None = None,
) -> list[AnonymizedReport]:
    """Strip brand, model, family, cost, and score metadata from analyst reports before presenting to D."""
    ordered_keys = (
        [k for k in seat_order if k in collected]
        if seat_order is not None
        else sorted(collected.keys())
    )
    out: list[AnonymizedReport] = []
    for idx, stage_id in enumerate(ordered_keys, 1):
        info = collected[stage_id]
        content = str(info.get("content") or "")
        digest = str(info.get("sha256") or sha256_bytes(content.encode("utf-8")))[:12]
        code = _SEAT_CODE.get(stage_id, stage_id.upper())
        out.append(
            AnonymizedReport(
                display_index=idx,
                stage_id=stage_id,
                seat_label=f"Report {idx} [Seat {code} / {stage_id}]",
                sha256_prefix=digest,
                content=content,
            )
        )
    return out


def check_adjudication_quorum_and_perspectives(
    collected: Mapping[str, Mapping[str, Any]],
    *,
    task_analysis: CouncilTaskAnalysis | None = None,
    planned_roster: Sequence[Mapping[str, Any]] | None = None,
    pinned_routes: Mapping[str, str] | None = None,
    min_valid_reports: int = 2,
) -> tuple[bool, str | None, str | None]:
    """Verify >= 2 valid independent reports AND presence of any mandatory specialist perspective (6.5)."""
    planned = {r["stage_id"]: r for r in planned_roster or () if not r.get("skipped")}
    valid = {sid: report for sid, report in collected.items()
             if sid in _SEAT_CODE and (planned_roster is None or sid in planned)
             and isinstance(report.get("content"), str) and report["content"].strip()}
    if task_analysis and task_analysis.d_requires_vision:
        witnesses = [sid for sid, info in valid.items()
                     if info.get("visual_witness", planned.get(sid, {}).get("visual_witness")) is True]
        if len(witnesses) < (2 if task_analysis.requires_dual_vision else 1):
            return False, "critical_visual_perspective_missing", "有效目视报告不足，暂停裁决，需补齐视觉证据。"
    minimum = max(2, min_valid_reports)
    # Only the explicitly selected primary may share a model. A fallback is not a manual pin.
    models: dict[str, list[str]] = {}
    for sid, info in valid.items():
        model = str(info.get("model") or planned.get(sid, {}).get("model") or "").strip()
        models.setdefault(model, []).append(sid)
    unexpected = any(
        len(seats) > 1 and any(not (pinned_routes or {}).get(sid)
                               or pinned_routes[sid] != valid[sid].get("route") for sid in seats)
        for seats in models.values()
    )
    contents = {info["content"].strip() for info in valid.values()}
    if unexpected or {"", "unknown"}.intersection(models) or len(contents) < minimum or len(contents) != len(valid):
        return False, "insufficient_independent_reports", f"需要至少 {minimum} 份内容独立的有效报告，同模型席位须手动指定。"

    return True, None, None


def extract_hard_constraints_summary(goal: str, *, read_only_enforced: bool = True) -> list[str]:
    text = (goal or "").strip()
    constraints: list[str] = []
    if read_only_enforced:
        constraints.append("只读裁决边界：严禁修改工作区文件，裁决结论本身不授权代码改动、扣费或上线执行。")
    if re.search(r"仅依据|只依据|不看源码|\bonly\s+based\s+on\b", text, re.I):
        constraints.append("证据边界限制：严格限定在用户指定材料范围内，不得将未提及功能直接断言为不存在，也不得越界脑补未提供源码。")
    if re.search(r"禁止联网|不联网|离线|\boffline\b|\bno\s+network\b", text, re.I):
        constraints.append("离线约束：严禁发起任何外部联网查询或隐式探测。")
    if re.search(r"仅用订阅|不计费|零按量|\bsubscriptions?\s+only\b", text, re.I):
        constraints.append("计费约束：严禁隐式触发按量计费、新增额外席位或场外调用。")
    return constraints


def build_adjudication_prompt(
    *,
    goal_header: str,
    raw_goal: str,
    stage_id: str,
    role_type: str,
    stage_title: str | None,
    collected: Mapping[str, Mapping[str, Any]],
    absent_list: Sequence[Mapping[str, Any]] = (),
    task_analysis: CouncilTaskAnalysis | None = None,
    shared_evidence_note: str | None = None,
    host_spot_check_supported: bool = False,
    seat_order: Sequence[str] | None = None,
) -> str:
    """Construct the anonymized Section 6.5 adjudication prompt for Seat D."""
    anon_reports = anonymize_analyst_reports(collected, seat_order=seat_order)
    hard_constraints = extract_hard_constraints_summary(raw_goal, read_only_enforced=True)
    is_complex = bool(task_analysis and LEVEL_ORDER.get(task_analysis.final_level, 1) >= 3)

    lines: list[str] = [
        f"{goal_header}\nStage: {stage_id} ({role_type})",
    ]
    if stage_title:
        lines.append(f"Stage instructions: {stage_title}")

    lines.append("\n=== ADJUDICATION HARD CONSTRAINTS & SHARED EVIDENCE BOUNDARY ===")
    for hc in hard_constraints:
        lines.append(f"- {hc}")
    if task_analysis is not None:
        lines.append(
            f"- 任务分类与难度：{task_analysis.primary_label_zh}（{task_analysis.final_level}，"
            f"E={task_analysis.evidence_scope_e}/P={task_analysis.reasoning_depth_p}/U={task_analysis.controversy_u}，"
            f"风险下限={task_analysis.risk_floor}）"
        )
        lines.append(f"- 裁决席重点核查项：{'；'.join(task_analysis.adjudicator_checks_zh)}")
        for gap in task_analysis.missing_decisive_evidence:
            lines.append(f"- 待核实关键证据提示：{gap}")

    if host_spot_check_supported:
        lines.append(
            "- 宿主材料抽查能力：已授权在只读工作区范围内定点核对争议材料；禁止隐式联网、加席或新增计费。"
        )
    else:
        lines.append(
            "- 宿主材料抽查能力：当前处于纯推理隔离汇总目录（无直接仓库/截图文件或外部网络抽查权限）。"
            "若两份报告对决定性原始事实存在争议且共同证据包未附原文，必须明确披露核验缺口，严禁把『读过分析席转述』写成『独立复核了原始材料』。"
        )
    if shared_evidence_note:
        lines.append(f"- 共同证据包摘要：{shared_evidence_note}")

    if is_complex:
        lines.append(
            "\n=== PRE-READING CRITERIA COMMITMENT (L3/L4 REQUIRED STEP) ===\n"
            "Before weighing the anonymized reports, first write a brief section stating the objective "
            "judgment criteria and explicit rejection/deferral conditions derived strictly from the problem "
            "and hard constraints (note: structured single-pass commitment, not a separate-call pre-run)."
        )

    lines.append("\n=== ANONYMIZED INDEPENDENT ANALYST REPORTS (BRAND, COST & SCORE HIDDEN) ===")
    for rep in anon_reports:
        lines.append(f"\n--- {rep.seat_label} | sha256={rep.sha256_prefix} ---\n{rep.content}")

    if absent_list:
        # Hide model names in absent list too to avoid brand leakage!
        absent_desc = ", ".join(
            f"{item['stage_id']} ({item.get('error_code', 'absent')})" for item in absent_list
        )
        absence_kind = (
            "EARLY SYNTHESIS"
            if all(item.get("error_code") == "early_synthesis" for item in absent_list)
            else "QUORUM DEGRADED"
        )
        lines.append(
            f"\n--- ABSENT ANALYSTS ({absence_kind}) ---\n"
            f"The following seats are absent: {absent_desc}. "
            "Note this transparently in your final decision."
        )

    supplied_seats = ", ".join(rep.stage_id for rep in anon_reports)
    lines.append(
        "\n=== ADJUDICATION & SYNTHESIS INSTRUCTIONS ===\n"
        f"Use only the seats supplied above by seat ID, regardless of the original roster: {supplied_seats}.\n"
        "Model names, families, costs and ranking scores are intentionally hidden—judge strictly by verifiable evidence, "
        "never by report order or vote count. Do not count yourself as a vote.\n"
        "1. Map every decisive claim to its concrete source, version, location and counterevidence. "
        "Shared sources, shared unverified premises, or identical errors are NOT independent corroboration. "
        "For explicitly divided work, combine complementary findings without claiming consensus. Silence is not disagreement.\n"
        "2. Check unique evidence and shared blind spots. Resolve conflicts by evidence quality, impact, risk and cost.\n"
        "3. Choose one explicit adjudication outcome and state it clearly (e.g. `OUTCOME: ADOPT_A` / `ADOPT_B` / "
        "`ADOPT_C` / `SYNTHESIZE` / `REJECT_ALL` / `DEFER`, citing the specific seat subset if synthesizing):\n"
        "   - `ADOPT_A` / `ADOPT_B` / `ADOPT_C`: adopt one report when its evidence decisively dominates.\n"
        "   - `SYNTHESIZE`: integrate complementary verified findings from a cited subset of seats.\n"
        "   - `REJECT_ALL`: reject all reports and propose an evidence-backed alternative ONLY when you provide concrete counterevidence.\n"
        "   - `DEFER`: suspend judgment and list the minimal missing-evidence checklist when decisive facts cannot be verified.\n"
    )
    compact = brief_comparison(raw_goal) and (task_analysis is None or task_analysis.final_level == "L1")
    if not compact:
        lines.append(
            "4. Required sections in your Markdown output:\n"
            "   - 结论与裁决类型 (Conclusion & Outcome)\n"
            "   - 关键依据与来源定位 (Key Evidence & Source Mapping)\n"
            "   - 未采纳理由与共同盲点 (Rejected Alternatives & Shared Blind Spots)\n"
            "   - 残余风险 (Residual Risks)\n"
            "   - 改变结论的条件 (What Evidence Would Change This Decision)\n"
            "   - 下一步与最小补证清单 (Next Steps — note that adjudication itself does NOT authorize execution)."
        )
    lines.append(
        "At the very top of your response, output one standalone `OUTCOME: <code>` line followed by these exact "
        "single-line summary fields with concrete content after each colon (at least four letters or digits each; "
        "no placeholders). Use Markdown headings below the summary block without repeating "
        "these bare `字段：` labels as section headers:\n"
        "关键依据：cite source locations and 报告A / 报告B / 报告C for every adopted seat, "
        "at least two for SYNTHESIZE. Never cite unavailable seats as supporting evidence.\n"
        "未采纳理由：explain alternatives\n残余风险：state risk\n改变结论的条件：state a testable condition\n"
        "下一步：propose the next action\nFor REJECT_ALL add 反证：with concrete counterevidence. "
        "For DEFER add 补证清单：with the specific missing material."
    )
    if compact:
        lines.append(
            "Use only the supplied reports and general knowledge. No tools, searches or files. "
            "Keep each mandatory audit field to one short clause. The only section after the fields "
            "must be '## 最终交付' followed by exactly the requested sentences (one per line). "
            "Check the sentence count, remove progress narration and add no appendix."
        )
    return "\n".join(lines)


_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_OUTCOME_CODE_RE = re.compile(r"\b(?:ADOPT_[ABC]|SYNTHESIZE|REJECT_ALL|DEFER)\b", re.I)
_OUTCOME_DECLARATION_RE = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]+)?(?:[-*+][ \t]+)?[*_]{0,2}"
    r"(?:(?:final(?:[ \t]+decision)?|最终裁决|裁决|结论)[ \t：:]+)?"
    r"OUTCOME[*_]{0,2}[ \t]*[:：][ \t]*(.*)$", re.I | re.M,
)


def _decision_prose(text: str) -> str:
    """A quoted example cannot supply fields, votes or an outcome for the real verdict."""
    lines: list[str] = []
    fence = ""
    for line in text.splitlines():
        if fence:
            tail = line.strip()
            if tail.startswith(fence) and not tail.strip(fence[0]):
                fence = ""
        elif match := _FENCE_RE.match(line):
            fence = match.group(1)
            lines.append("")
        elif not line.lstrip().startswith(">"):
            lines.append(line)
    return "\n".join(lines)


def _declared_outcome(text: str) -> tuple[str, bool]:
    """Allow emphasis and repeated matching declarations, never competing choices."""
    codes: set[str] = set()
    invalid = False
    for match in _OUTCOME_DECLARATION_RE.finditer(text):
        tail = match.group(1).strip(" \t*_`")
        found = _OUTCOME_CODE_RE.findall(tail)
        codes.update(code.upper() for code in found)
        if not _OUTCOME_CODE_RE.match(tail) or re.search(r"\bOUTCOME\s*[:：]", tail, re.I):
            invalid = True
    if len(codes) != 1 or invalid:
        return "INVALID", len(codes) > 1
    return next(iter(codes)), False


_FIELD_HEADER_RE = re.compile(
    r"(?m)^[ \t]*(?:(?:#{1,6}[ \t]+)?(?:[-*+][ \t]+)?(?:\d+[.)、][ \t]+)?)(?:\*{1,2})?"
    r"(关键依据|未采纳理由|残余风险|改变结论的条件|下一步|反证|最小补证清单|补证清单)"
    r"(?:\*{1,2})?[ \t]*[:：](?:\*{1,2})?[ \t]*([^\n]*)"
)
_PLACEHOLDER_WHOLE_RE = re.compile(
    r"^(?:待定|待补|待补充|待查|尚待|占位|占位符|暂无|未知|无|没有|未提供|不适用|略|"
    r"无可用|无法提供|不清楚|尚无|待提供|无须|无需补充(?:证据|材料)?|"
    r"没有(?:任何)?(?:依据|证据|反证|矛盾|风险|问题|补证清单)|"
    r"无(?:任何)?(?:依据|证据|反证|矛盾|补证清单)|"
    r"暂无(?:依据|证据|反证|补证清单|说明|内容)|"
    r"tbd|todo|pending|none|unknown|n/?a|placeholder|"
    r"no\s+(?:evidence|counterevidence|checklist|risks?|issues?)|"
    r"not\s+available)[。.,，!！；;、:\s()（）\[\]]*$",
    re.I,
)
_PLACEHOLDER_TOKEN_RE = re.compile(
    r"(?:待定|待补充?|待查|占位符?|暂无|未知|不适用|未提供|无|"
    r"tbd|todo|pending|none|unknown|n/?a|placeholder)", re.I,
)
_ABSENT_SEAT_DISCLOSURE_RE = re.compile(
    r"(?:(?:analyst_|Seat\s*|报告\s*|席位\s*)[ABC](?![A-Za-z])|(?<![A-Za-z])[ABC]\s*席)"
    r"[ \t]*(?:[（(][^）)\n]{0,40}(?:skip|absent|early_synthesis|quorum|缺席|跳过|未参与|未开启)[^）)\n]{0,40}[）)]|"
    r"(?:已)?(?:缺席|跳过|未参与|未开启|未提供|不在场|为空|不可用)|"
    r"(?:is\s+|was\s+)?(?:skipped|absent|unavailable|not\s+participating)\b)",
    re.I,
)


def _is_meaningful_field_value(value: str) -> bool:
    cleaned = (value or "").strip(" *")
    alnum_len = len(re.sub(r"[\W_]", "", cleaned))
    if alnum_len < 4:
        return False
    if _PLACEHOLDER_WHOLE_RE.match(cleaned):
        return False
    tokens = re.findall(r"[\w/]+", cleaned)
    return not all(_PLACEHOLDER_TOKEN_RE.fullmatch(token) for token in tokens)


def _extract_structured_fields(cleaned: str) -> dict[str, str]:
    """Extract structured summary fields, supporting single-line and immediate multi-line values."""
    lines = cleaned.splitlines()
    fields: dict[str, str] = {}
    idx = 0
    while idx < len(lines):
        m = _FIELD_HEADER_RE.match(lines[idx])
        if not m:
            idx += 1
            continue
        name = m.group(1).removeprefix("最小")
        val = m.group(2).strip(" *")
        if not val:
            collected: list[str] = []
            j = idx + 1
            while j < len(lines) and len(collected) < 3:
                nxt = lines[j].strip()
                if not nxt:
                    if collected:
                        break
                    j += 1
                    continue
                if re.match(r"^(?:#{1,6}\s|---+|\*\*\*+)", nxt) or _FIELD_HEADER_RE.match(lines[j]):
                    break
                collected.append(nxt.lstrip("-*• ").strip(" *"))
                j += 1
            val = " ".join(part for part in collected if part)
        if name not in fields or (not _is_meaningful_field_value(fields[name]) and _is_meaningful_field_value(val)):
            fields[name] = val
        idx += 1
    return fields


def latest_adjudication_reasons(events: Sequence[Mapping[str, Any]], stage_id: str | None) -> list[str]:
    """Use only the last rejected attempt in this run, even with older terminal events."""
    for event in reversed(events):
        if event.get("event_type") == "worker_resumed":
            break
        if event.get("stage_id") != stage_id:
            continue
        detail = event.get("tech_detail") or {}
        if event.get("event_type") == "task_failed_closed":
            if detail.get("code") != "invalid_adjudication":
                break
            if "invalid_reasons" in detail:
                return list(detail["invalid_reasons"] or ())
            continue  # Historical terminal events stored only the code.
        if event.get("event_type") != "stage_invalid_report":
            continue
        if detail.get("code") == "invalid_adjudication":
            return list(detail.get("invalid_reasons") or ())
        break
    return []


def adjudication_preview(text: str, *, compact: bool = True) -> str | None:
    """Show the action and evidence before long citations, without changing the report."""
    prose = _decision_prose(text)
    outcome, _ = _declared_outcome(prose)
    fields = _extract_structured_fields(prose)
    if outcome == "INVALID" or not all(fields.get(name) for name in ("下一步", "关键依据")):
        return None
    lines = ["OUTCOME: " + outcome]
    for name, limit in (("下一步", 200), ("关键依据", 240), ("残余风险", 160)):
        if not fields.get(name):
            continue
        value = re.sub(r"\[([^\]\n]+)\]\([^\n)]*\)", r"\1", fields[name])
        value = " ".join(value.split())
        if compact and len(value) > limit:
            stop = max(value.rfind(mark, 0, limit) for mark in "。！？；，、 ")
            value = value[:stop if stop >= limit // 2 else limit].rstrip() + "…"
        lines.append(name + "：" + value)
    return "\n".join(lines)


def format_adjudication_repair_hint(decision: Mapping[str, Any]) -> str:
    """Build a concise, actionable repair prompt suffix from structured invalid_reasons."""
    reasons = list(decision.get("invalid_reasons") or [])
    if not reasons:
        return "仅提交完整报告，严格逐行遵守所有必填字段，不要报告进度。"
    hints: list[str] = []
    for reason in reasons:
        if reason in {"missing_or_invalid_outcome", "conflicting_outcomes"}:
            hints.append("在报告顶部单独一行仅输出一个合法的 `OUTCOME: ADOPT_A|ADOPT_B|ADOPT_C|SYNTHESIZE|REJECT_ALL|DEFER`")
        elif reason.startswith("missing_field:"):
            hints.append(f"补齐必填字段 `{reason.split(':', 1)[1]}：` 并在冒号后给出实质内容")
        elif reason.startswith("placeholder_field:"):
            hints.append(f"字段 `{reason.split(':', 1)[1]}：` 不能为占位符或空泛否定，请填写具体内容")
        elif reason == "insufficient_synthesized_seats":
            hints.append("`OUTCOME: SYNTHESIZE` 时必须在 `关键依据：` 中明确引用至少两个有效席位（如 报告A 与 报告B）")
        elif reason == "missing_basis_seat_citation":
            hints.append("采纳单一席位时必须在 `关键依据：` 中明确引用该席位（如 报告A）")
        elif reason.startswith("unsupported_adopted_seat:") or reason.startswith("unavailable_seat_cited:"):
            hints.append(f"不得引用未参会席位 `{reason.split(':', 1)[1]}` 作为裁决依据")
        elif reason == "missing_counterevidence":
            hints.append("`OUTCOME: REJECT_ALL` 必须包含具象的 `反证：` 字段")
        elif reason == "missing_evidence_checklist":
            hints.append("`OUTCOME: DEFER` 必须包含具体的 `补证清单：` 字段")
    deduped = list(dict.fromkeys(hints))
    return "上次输出未通过裁决格式校验，请仅提交完整报告并修正以下问题：" + "；".join(deduped) + "。"


def parse_adjudication_decision(text: str, *, available_seats: Sequence[str] | None = None) -> dict[str, Any]:
    """Parse structured adjudication outcome and protocol compliance fields from D's Markdown output."""
    cleaned = (text or "").strip()
    scan_text = _decision_prose(cleaned)
    outcome, conflicting_outcomes = _declared_outcome(scan_text)
    outcome_tag_ok = outcome != "INVALID"

    # Legacy narrative classifications are for analysis only, never a valid declaration.
    if not outcome_tag_ok and not conflicting_outcomes:
        if re.search(r"暂缓(?:决定|裁决|放行|上线|公开)|\bdefer(?:red)?\b|证据不足.{0,12}暂缓", scan_text, re.I):
            outcome = "DEFER"
        elif re.search(r"全部否决|两份报告均(?:错|不成立|否决)|\breject\s+all\b|\bboth\s+reports?\s+(?:are\s+)?wrong\b", scan_text, re.I):
            outcome = "REJECT_ALL"
        elif re.search(r"采纳\s*(?:报告\s*)?A\b|选\s*A\b|\badopt\s+(?:report\s+)?a\b|\boption\s+a\b", scan_text, re.I) and not re.search(
            r"综合\s*A\s*[与和及/]\s*B|\bsynthesize\b|\bcombined\s+a\b", scan_text, re.I
        ):
            outcome = "ADOPT_A"
        elif re.search(r"采纳\s*(?:报告\s*)?B\b|选\s*B\b|\badopt\s+(?:report\s+)?b\b|\boption\s+b\b", scan_text, re.I) and not re.search(
            r"综合\s*A\s*[与和及/]\s*B|\bsynthesize\b|\bcombined\s+a\b", scan_text, re.I
        ):
            outcome = "ADOPT_B"
        elif re.search(r"采纳\s*(?:报告\s*)?C\b|选\s*C\b|\badopt\s+(?:report\s+)?c\b", scan_text, re.I):
            outcome = "ADOPT_C"
        elif re.search(r"采纳第一份报告", scan_text):
            outcome = "ADOPT_A"
        elif re.search(r"采纳第二份报告", scan_text):
            outcome = "ADOPT_B"
        elif re.search(r"综合|\bsynthesize\b", scan_text, re.I):
            outcome = "SYNTHESIZE"
        else:
            outcome = "INVALID"

    # 2. Structured fields are a necessary condition, not a claim of factual correctness.
    fields = _extract_structured_fields(scan_text)
    invalid_reasons: list[str] = []
    if conflicting_outcomes:
        invalid_reasons.append("conflicting_outcomes")
    elif not outcome_tag_ok or outcome == "INVALID":
        invalid_reasons.append("missing_or_invalid_outcome")

    def meaningful(name: str) -> bool:
        return _is_meaningful_field_value(fields.get(name, ""))

    required_fields = ("关键依据", "未采纳理由", "残余风险", "改变结论的条件", "下一步")
    for field_name in required_fields:
        if field_name not in fields:
            invalid_reasons.append(f"missing_field:{field_name}")
        elif not meaningful(field_name):
            invalid_reasons.append(f"placeholder_field:{field_name}")

    # 3. Seat citation checks (ignore transparent absent/skipped disclosures).
    citation_scan = _ABSENT_SEAT_DISCLOSURE_RE.sub("", scan_text)
    cited = [
        sid for sid, code in _SEAT_CODE.items()
        if re.search(rf"(?:analyst_|Seat\s*|报告\s*|席位\s*){code}(?![A-Za-z])|(?<![A-Za-z]){code}\s*席", citation_scan, re.I)
    ]
    adopted = next((sid for sid, code in _SEAT_CODE.items() if outcome == f"ADOPT_{code}"), None)
    available_set = set(available_seats) if available_seats is not None else None
    seat_ok = True
    if available_set is not None:
        for sid in cited:
            if sid not in available_set:
                seat_ok = False
                invalid_reasons.append(f"unavailable_seat_cited:{sid}")
        if adopted is not None and adopted not in available_set:
            seat_ok = False
            invalid_reasons.append(f"unsupported_adopted_seat:{adopted}")

    basis = _ABSENT_SEAT_DISCLOSURE_RE.sub("", fields.get("关键依据", ""))
    supported = {
        sid for sid, code in _SEAT_CODE.items()
        if re.search(rf"(?:报告\s*|Seat\s*|analyst_){code}(?![A-Za-z])|(?<![A-Za-z]){code}\s*席", basis, re.I)
    }
    if available_set is not None:
        supported_available = supported & available_set
    else:
        supported_available = supported

    if adopted:
        if adopted not in supported_available:
            seat_ok = False
            invalid_reasons.append("missing_basis_seat_citation")
    if outcome == "SYNTHESIZE":
        if len(supported_available) < 2:
            seat_ok = False
            invalid_reasons.append("insufficient_synthesized_seats")

    has_counterevidence = meaningful("反证")
    has_checklist = meaningful("补证清单")
    has_flip = meaningful("改变结论的条件")
    if outcome == "REJECT_ALL" and not has_counterevidence:
        invalid_reasons.append("missing_counterevidence")
    if outcome == "DEFER" and not has_checklist:
        invalid_reasons.append("missing_evidence_checklist")

    return {
        "protocol_version": ADJUDICATION_PROTOCOL_VERSION,
        "outcome": outcome,
        "valid_response": bool(not invalid_reasons and seat_ok),
        "invalid_reasons": invalid_reasons,
        "cited_seats": cited,
        "has_counterevidence": has_counterevidence,
        "has_minimal_evidence_checklist": has_checklist,
        "has_flip_conditions": has_flip,
        "reject_all_valid": (outcome != "REJECT_ALL") or has_counterevidence,
        "defer_valid": (outcome != "DEFER") or has_checklist,
        "authorizes_execution": False,
    }
