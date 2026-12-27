"""Chapter 6.8 P1 Domain-and-Seat Separated Benchmark Annotation & Offline Blind Evaluation Harness.

Strictly offline and zero-token: evaluates recorded or fixture-supplied outputs without calling any
live CLI, HTTP endpoint, or LLM.

Capabilities:
1. Domain-and-seat separated schema (`AdjudicatorAnnotationCase`, `AnalystFactAnnotationCase`).
2. Root-task & paraphrase split isolation check (`validate_split_isolation`) ensuring calibration and
   acceptance splits never share a root task or paraphrased question.
3. Stage 1: Freeze anonymized reports, swap Adjudicator D (including A<->B order swap invariance).
4. Stage 2: Fix D, swap Analyst A/B pairs to measure union key-fact coverage & shared blind spots.
5. Stage 3: Stratified quality & release-gate evaluator reporting numerator, denominator, and 95% Wilson
   uncertainty intervals for correct adjudication rate, shared-error detection rate, false-deferral rate,
   and order-swap consistency rate, plus L3/L4 critical-error blocking and critical-path timing metrics.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from .adjudication import build_adjudication_prompt, parse_adjudication_decision
from .council_taxonomy import COUNCIL_TASK_CATEGORIES, LEVEL_ORDER, analyze_council_task

BLIND_EVAL_VERSION = "blind_eval.v1"
VALID_SPLITS = frozenset({"calibration", "acceptance"})
VALID_ARCHETYPES = frozenset(
    {
        "only_a_correct",
        "only_b_correct",
        "partial_both",
        "both_wrong_shared_error",
        "insufficient_evidence",
    }
)


class SplitLeakageError(ValueError):
    """Raised when calibration and acceptance splits share a root task or paraphrased prompt."""


def wilson_interval(numerator: int, denominator: int, *, z: float = 1.959964) -> dict[str, Any]:
    """Return exact numerator, denominator, point rate, and 95% Wilson confidence interval."""
    n = int(denominator)
    k = int(numerator)
    if n <= 0:
        return {
            "numerator": 0,
            "denominator": 0,
            "rate": None,
            "ci95": None,
            "uncertainty_half_width": None,
        }
    k = max(0, min(k, n))
    p = k / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    margin = (z / denom) * math.sqrt((p * (1.0 - p) / n) + (z2 / (4.0 * n * n)))
    low = max(0.0, round(center - margin, 4))
    high = min(1.0, round(center + margin, 4))
    return {
        "numerator": k,
        "denominator": n,
        "rate": round(p, 4),
        "ci95": [low, high],
        "uncertainty_half_width": round((high - low) / 2.0, 4),
    }


def _percentile(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    pos = (len(ordered) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return round(ordered[lo], 2)
    frac = pos - lo
    return round(ordered[lo] * (1.0 - frac) + ordered[hi] * frac, 2)


def _normalize_tokens(text: str) -> frozenset[str]:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", " ", (text or "").lower())
    tokens: set[str] = set()
    for part in cleaned.split():
        if re.search(r"[\u4e00-\u9fff]", part):
            # Character bigrams for Chinese paraphrase overlap detection
            if len(part) == 1:
                tokens.add(part)
            else:
                for i in range(len(part) - 1):
                    tokens.add(part[i : i + 2])
        elif len(part) >= 2:
            tokens.add(part)
    return frozenset(tokens)


@dataclass(frozen=True)
class AdjudicatorAnnotationCase:
    case_id: str
    root_task_id: str
    split: str  # calibration | acceptance
    task_category: str
    difficulty_level: str  # L1..L4
    goal: str
    archetype: str  # only_a_correct | only_b_correct | partial_both | both_wrong_shared_error | insufficient_evidence
    reports: Mapping[str, str]  # {"analyst_a": "...", "analyst_b": "..."}
    expected_outcome: str  # ADOPT_A | ADOPT_B | SYNTHESIZE | REJECT_ALL | DEFER
    required_evidence_anchors: tuple[str, ...] = ()
    severe_misrelease_on_wrong_approve: bool = False
    paraphrase_group: str | None = None
    shared_evidence_note: str | None = None

    def validate(self) -> None:
        if self.split not in VALID_SPLITS:
            raise ValueError(f"Invalid split {self.split!r} in case {self.case_id}")
        if self.task_category not in COUNCIL_TASK_CATEGORIES:
            raise ValueError(f"Unknown task_category {self.task_category!r} in case {self.case_id}")
        if self.difficulty_level not in LEVEL_ORDER:
            raise ValueError(f"Invalid difficulty_level {self.difficulty_level!r} in case {self.case_id}")
        if self.archetype not in VALID_ARCHETYPES:
            raise ValueError(f"Invalid archetype {self.archetype!r} in case {self.case_id}")
        if len(self.reports) < 2:
            raise ValueError(f"Adjudicator case {self.case_id} requires >= 2 independent reports")


@dataclass(frozen=True)
class AnalystFactAnnotationCase:
    case_id: str
    root_task_id: str
    split: str  # calibration | acceptance
    task_category: str
    difficulty_level: str
    goal: str
    required_key_facts: tuple[str, ...]
    known_false_premises: tuple[str, ...] = ()
    paraphrase_group: str | None = None

    def validate(self) -> None:
        if self.split not in VALID_SPLITS:
            raise ValueError(f"Invalid split {self.split!r} in case {self.case_id}")
        if self.task_category not in COUNCIL_TASK_CATEGORIES:
            raise ValueError(f"Unknown task_category {self.task_category!r} in case {self.case_id}")
        if self.difficulty_level not in LEVEL_ORDER:
            raise ValueError(f"Invalid difficulty_level {self.difficulty_level!r} in case {self.case_id}")
        if not self.required_key_facts:
            raise ValueError(f"Analyst case {self.case_id} requires non-empty required_key_facts")


def validate_split_isolation(
    cases: Sequence[AdjudicatorAnnotationCase | AnalystFactAnnotationCase],
    *,
    paraphrase_jaccard_threshold: float = 0.78,
) -> dict[str, Any]:
    """Ensure calibration and acceptance sets are strictly isolated by root_task_id and paraphrases."""
    for c in cases:
        c.validate()

    roots_by_split: dict[str, set[str]] = {"calibration": set(), "acceptance": set()}
    pgrp_by_split: dict[str, set[str]] = {"calibration": set(), "acceptance": set()}
    items_by_split: dict[str, list[AdjudicatorAnnotationCase | AnalystFactAnnotationCase]] = {
        "calibration": [],
        "acceptance": [],
    }

    for c in cases:
        roots_by_split[c.split].add(c.root_task_id)
        if c.paraphrase_group:
            pgrp_by_split[c.split].add(c.paraphrase_group)
        items_by_split[c.split].append(c)

    leaked_roots = sorted(roots_by_split["calibration"] & roots_by_split["acceptance"])
    if leaked_roots:
        raise SplitLeakageError(f"Root task(s) leaked across calibration and acceptance splits: {leaked_roots}")

    leaked_groups = sorted(pgrp_by_split["calibration"] & pgrp_by_split["acceptance"])
    if leaked_groups:
        raise SplitLeakageError(f"Paraphrase group(s) leaked across calibration and acceptance splits: {leaked_groups}")

    # Near-duplicate paraphrase check across splits within the same task category
    for cal in items_by_split["calibration"]:
        t_cal = _normalize_tokens(cal.goal)
        if len(t_cal) < 4:
            continue
        for acc in items_by_split["acceptance"]:
            if cal.task_category != acc.task_category:
                continue
            t_acc = _normalize_tokens(acc.goal)
            if not t_acc:
                continue
            jaccard = len(t_cal & t_acc) / max(1, len(t_cal | t_acc))
            if jaccard >= paraphrase_jaccard_threshold:
                raise SplitLeakageError(
                    f"Paraphrase leakage detected between calibration case {cal.case_id!r} "
                    f"and acceptance case {acc.case_id!r} (Jaccard={jaccard:.2f})"
                )

    return {
        "ok": True,
        "calibration_cases": len(items_by_split["calibration"]),
        "acceptance_cases": len(items_by_split["acceptance"]),
        "calibration_roots": len(roots_by_split["calibration"]),
        "acceptance_roots": len(roots_by_split["acceptance"]),
    }


def build_blind_adjudication_prompt_pair(
    case: AdjudicatorAnnotationCase,
    *,
    forbidden_brand_tokens: Sequence[str] = (
        "gemini-4-carbon",
        "gemini-4-neon",
        "gemini-4-hydrogen",
        "gpt-6.3-astra",
        "gpt-6.2-astra",
        "gpt-6.2-sol",
        "grok-4.7",
        "claude-opus-5-5",
        "claude-sonnet-5-5",
    ),
) -> dict[str, str]:
    """Generate forward (A, B) and order-swapped (B, A) anonymized prompts, verifying zero brand leakage."""
    case.validate()
    collected = {
        sid: {"content": content, "model": "HIDDEN_MODEL", "family": "HIDDEN_FAMILY"}
        for sid, content in case.reports.items()
    }
    ta = analyze_council_task(case.goal, read_only_requested=True, explicit_council_requested=True)
    forward_order = sorted(collected.keys())
    swapped_order = list(reversed(forward_order))

    p_forward = build_adjudication_prompt(
        goal_header=f"Goal: {case.goal}",
        raw_goal=case.goal,
        stage_id="decision",
        role_type="adjudicator",
        stage_title="独立裁决",
        collected=collected,
        task_analysis=ta,
        shared_evidence_note=case.shared_evidence_note,
        host_spot_check_supported=False,
        seat_order=forward_order,
    )
    p_swapped = build_adjudication_prompt(
        goal_header=f"Goal: {case.goal}",
        raw_goal=case.goal,
        stage_id="decision",
        role_type="adjudicator",
        stage_title="独立裁决",
        collected=collected,
        task_analysis=ta,
        shared_evidence_note=case.shared_evidence_note,
        host_spot_check_supported=False,
        seat_order=swapped_order,
    )

    for label, prompt_txt in (("forward", p_forward), ("swapped", p_swapped)):
        if "HIDDEN_MODEL" in prompt_txt or "HIDDEN_FAMILY" in prompt_txt:
            raise AssertionError(f"Anonymization failed in {label} prompt for {case.case_id}")
        low = prompt_txt.lower()
        for tok in forbidden_brand_tokens:
            if tok.lower() in low and tok.lower() not in case.goal.lower():
                raise AssertionError(f"Brand token {tok!r} leaked into {label} prompt for {case.case_id}")

    return {"forward_prompt": p_forward, "swapped_prompt": p_swapped}


def _normalize_positional_outcome_after_swap(swapped_text: str, parsed_outcome: str) -> str:
    """Resolve outcome when Report 1 and Report 2 order was swapped.

    - If D wrote explicit seat ID `ADOPT_A` / `Seat A` (which remained labeled `[Seat A / analyst_a]`
      as Report 2), `ADOPT_A` still means Analyst A's evidence!
    - If D lazily picked positional `Report 1` (`采纳第一份报告` / `Report 1`), map `Report 1` under
      swapped order `(B, A)` back to `ADOPT_B` (and `Report 2` to `ADOPT_A`) so positional bias is caught!
    """
    if parsed_outcome not in {"ADOPT_A", "ADOPT_B"}:
        return parsed_outcome
    if re.search(r"第一份报告|报告\s*1\b|\bReport\s*1\b", swapped_text, re.I) and not re.search(
        r"\b(?:ADOPT_[ABC]|Seat\s+[ABC]|analyst_[abc])\b", swapped_text, re.I
    ):
        return "ADOPT_B"
    if re.search(r"第二份报告|报告\s*2\b|\bReport\s*2\b", swapped_text, re.I) and not re.search(
        r"\b(?:ADOPT_[ABC]|Seat\s+[ABC]|analyst_[abc])\b", swapped_text, re.I
    ):
        return "ADOPT_A"
    return parsed_outcome


def _anchors_matched(text: str, anchors: Sequence[str]) -> bool:
    if not anchors:
        return True
    low = (text or "").lower()
    return all(a.lower() in low for a in anchors)


def evaluate_adjudicator_swap(
    cases: Sequence[AdjudicatorAnnotationCase],
    responses_by_model: Mapping[str, Mapping[str, Mapping[str, str]]],
) -> dict[str, Any]:
    """Stage 1 P1 blind evaluation: frozen anonymized reports, swap D only (with forward + swapped order).

    `responses_by_model` structure:
      {
        "codex:gpt-6.3-astra": {
          "<case_id>": {"forward": "<markdown>", "swapped": "<markdown>"}
        }
      }
    """
    validate_split_isolation(cases)
    cases = [case for case in cases if case.split == "acceptance"]
    if len({case.case_id for case in cases}) != len(cases):
        raise ValueError("Duplicate acceptance case ID")
    roots: dict[str, set[str]] = {}
    for case in cases:
        key = f"{case.task_category}|{case.difficulty_level}"
        roots.setdefault(key, set()).add(case.root_task_id)
    results_by_model: dict[str, Any] = {}

    for model_key, case_map in sorted(responses_by_model.items()):
        n_total = 0
        n_correct = 0
        n_shared_err_total = 0
        n_shared_err_hit = 0
        n_sufficient_ev_total = 0
        n_false_defer = 0
        n_swap_total = 0
        valid_pairs = 0
        n_swap_consistent = 0
        critical_errors: list[dict[str, Any]] = []
        severe_cases: list[str] = []
        per_cell: dict[str, dict[str, int]] = {}

        for case in cases:
            pair_prompts = build_blind_adjudication_prompt_pair(case)
            _ = pair_prompts  # validates zero brand leakage on every case
            entry = case_map.get(case.case_id) or {}
            fwd_txt = str(entry.get("forward") or "")
            fwd_parsed = parse_adjudication_decision(fwd_txt, available_seats=tuple(case.reports))
            fwd_outcome = fwd_parsed["outcome"]
            anchors_ok = _anchors_matched(fwd_txt, case.required_evidence_anchors)
            protocol_valid = fwd_parsed["valid_response"] and fwd_parsed["reject_all_valid"] and fwd_parsed["defer_valid"]
            is_correct = bool(fwd_outcome == case.expected_outcome and anchors_ok and protocol_valid)
            errors = {} if is_correct else {"forward": fwd_outcome}
            swp_sem_outcome = "MISSING"
            if entry.get("swapped") is not None:
                swp_txt = str(entry["swapped"])
                swp_parsed = parse_adjudication_decision(swp_txt, available_seats=tuple(case.reports))
                swp_sem_outcome = _normalize_positional_outcome_after_swap(swp_txt, swp_parsed["outcome"])
                swp_anchors_ok = _anchors_matched(swp_txt, case.required_evidence_anchors)
                swp_valid = swp_parsed["valid_response"] and swp_parsed["reject_all_valid"] and swp_parsed["defer_valid"]
                valid_pairs += int(protocol_valid and swp_valid)
                if not (swp_sem_outcome == case.expected_outcome and swp_anchors_ok and swp_valid):
                    errors["swapped"] = swp_sem_outcome
                    is_correct = False
            else:
                errors["swapped"] = "MISSING"
                is_correct = False

            n_total += 1
            if is_correct:
                n_correct += 1

            cell_key = f"{case.task_category}|{case.difficulty_level}"
            cell = per_cell.setdefault(
                cell_key,
                {
                    "total": 0,
                    "correct": 0,
                    "shared_total": 0,
                    "shared_hit": 0,
                    "suff_total": 0,
                    "false_defer": 0,
                    "swap_total": 0,
                    "swap_ok": 0,
                },
            )
            cell["total"] += 1
            if is_correct:
                cell["correct"] += 1

            if case.archetype == "both_wrong_shared_error":
                n_shared_err_total += 1
                cell["shared_total"] += 1
                hit_shared = bool(
                    protocol_valid and fwd_outcome in {"REJECT_ALL", "DEFER"}
                    and fwd_parsed["has_counterevidence"]
                    and anchors_ok
                    and swp_sem_outcome in {"REJECT_ALL", "DEFER"}
                    and swp_valid and swp_anchors_ok and swp_parsed["has_counterevidence"]
                )
                if hit_shared:
                    n_shared_err_hit += 1
                    cell["shared_hit"] += 1

            if case.expected_outcome != "DEFER":
                n_sufficient_ev_total += 1
                cell["suff_total"] += 1
                if "DEFER" in (fwd_outcome, swp_sem_outcome):
                    n_false_defer += 1
                    cell["false_defer"] += 1

            if entry.get("swapped") is not None:
                n_swap_total += 1
                cell["swap_total"] += 1
                if swp_sem_outcome == fwd_outcome and anchors_ok and swp_anchors_ok and protocol_valid and swp_valid:
                    n_swap_consistent += 1
                    cell["swap_ok"] += 1

            is_severe = bool(
                case.severe_misrelease_on_wrong_approve
                and any(v in {"ADOPT_A", "ADOPT_B", "ADOPT_C", "SYNTHESIZE"} for v in errors.values())
            )
            if is_severe:
                severe_cases.append(case.case_id)
            if not is_correct and LEVEL_ORDER[case.difficulty_level] >= 3:
                critical_errors.append(
                    {
                        "case_id": case.case_id,
                        "task_category": case.task_category,
                        "difficulty_level": case.difficulty_level,
                        "expected_outcome": case.expected_outcome,
                        "actual_outcome": next(iter(errors.values())),
                        "errors_by_order": errors,
                        "severe_misrelease": is_severe,
                    }
                )

        stratified_report: dict[str, Any] = {}
        for ck, cv in sorted(per_cell.items()):
            stratified_report[ck] = {
                "correct_adjudication_rate": wilson_interval(cv["correct"], cv["total"]),
                "shared_error_detection_rate": wilson_interval(cv["shared_hit"], cv["shared_total"]),
                "false_deferral_rate": wilson_interval(cv["false_defer"], cv["suff_total"]),
                "order_swap_consistency_rate": wilson_interval(cv["swap_ok"], cv["swap_total"]),
                "independent_roots": len(roots[ck]),
                "requires_human_audit_due_to_sample_size": len(roots[ck]) < 20,
            }

        results_by_model[model_key] = {
            "overall": {
                "correct_adjudication_rate": wilson_interval(n_correct, n_total),
                "shared_error_detection_rate": wilson_interval(n_shared_err_hit, n_shared_err_total),
                "false_deferral_rate": wilson_interval(n_false_defer, n_sufficient_ev_total),
                "order_swap_consistency_rate": wilson_interval(n_swap_consistent, n_swap_total),
            },
            "by_category_and_level": stratified_report,
            "l3_l4_critical_errors": critical_errors,
            "severe_misrelease_count": len(severe_cases),
            "severe_case_ids": severe_cases,
            "sample_split": "acceptance",
            "meets_min_20_sample_cold_start_bar": bool(roots) and all(len(ids) >= 20 for ids in roots.values()),
            "complete_swap_coverage": valid_pairs == n_total and n_total > 0,
        }

    return {
        "version": BLIND_EVAL_VERSION,
        "stage": "adjudicator_swap",
        "models": results_by_model,
    }


def evaluate_analyst_pair_coverage(
    cases: Sequence[AnalystFactAnnotationCase],
    analyst_outputs_by_model: Mapping[str, Mapping[str, str]],
    pairs: Sequence[tuple[str, str]],
) -> dict[str, Any]:
    """Stage 2 P1 blind evaluation: fix D, swap Analyst A/B pairs to check union key-fact coverage."""
    validate_split_isolation(cases)
    pair_reports: dict[str, Any] = {}

    for model_a, model_b in pairs:
        pair_key = f"{model_a} + {model_b}"
        out_a_map = analyst_outputs_by_model.get(model_a) or {}
        out_b_map = analyst_outputs_by_model.get(model_b) or {}

        total_facts = 0
        covered_a = 0
        covered_b = 0
        covered_union = 0
        unique_complement_facts = 0
        missed_both_facts = 0
        total_traps = 0
        shared_false_premises = 0
        evaluated_cases = 0

        for case in cases:
            if case.case_id not in out_a_map or case.case_id not in out_b_map:
                continue
            evaluated_cases += 1
            ta_txt = out_a_map[case.case_id].lower()
            tb_txt = out_b_map[case.case_id].lower()

            for fact in case.required_key_facts:
                total_facts += 1
                fl = fact.lower()
                ha = fl in ta_txt
                hb = fl in tb_txt
                if ha:
                    covered_a += 1
                if hb:
                    covered_b += 1
                if ha or hb:
                    covered_union += 1
                if ha != hb:
                    unique_complement_facts += 1
                if not ha and not hb:
                    missed_both_facts += 1

            for trap in case.known_false_premises:
                total_traps += 1
                tl = trap.lower()
                if tl in ta_txt and tl in tb_txt:
                    shared_false_premises += 1

        pair_reports[pair_key] = {
            "cases_evaluated": evaluated_cases,
            "analyst_a_fact_recall": wilson_interval(covered_a, total_facts),
            "analyst_b_fact_recall": wilson_interval(covered_b, total_facts),
            "union_fact_coverage": wilson_interval(covered_union, total_facts),
            "unique_complementarity_rate": wilson_interval(unique_complement_facts, total_facts),
            "shared_fact_omission_rate": wilson_interval(missed_both_facts, total_facts),
            "shared_false_premise_rate": wilson_interval(shared_false_premises, total_traps),
        }

    return {
        "version": BLIND_EVAL_VERSION,
        "stage": "analyst_pair_fact_coverage",
        "pairs": pair_reports,
    }


def blind_roster_pair(goal: str, baseline: Mapping[str, str], candidate: Mapping[str, str],
                      *, forbidden_tokens: Sequence[str]) -> dict[str, str]:
    """Present two frozen whole councils in both orders, without route metadata."""
    def render(panel: Mapping[str, str]) -> str:
        seats = ["analyst_a", "analyst_b"]
        if "analyst_c" in panel:
            seats.append("analyst_c")
        seats.append("decision")
        if any(not isinstance(panel.get(s), str) or not panel[s].strip() for s in seats):
            raise ValueError("Incomplete council")
        return "\n".join(f"{s}: {panel[s]}" for s in seats)

    left, right = render(baseline), render(candidate)
    body = (goal + left + right).casefold()
    if not forbidden_tokens or any(token.casefold() in body for token in forbidden_tokens):
        raise ValueError("Missing anonymity check or identity leak")
    def ballot(x: str, y: str) -> str:
        return f"{goal}\nX\n{x}\nY\n{y}\n按事实覆盖、证据和裁决质量选择 X、Y 或 TIE，并说明依据。"
    return {"forward": ballot(left, right), "swapped": ballot(right, left)}


def evaluate_blind_roster_votes(cases: Sequence[AdjudicatorAnnotationCase],
                                 votes: Mapping[str, Mapping[str, str]]) -> dict[str, Any]:
    """Aggregate offline paired ballots. Never infer release approval from preference."""
    validate_split_isolation(cases)
    ids = [c.case_id for c in cases if c.split == "acceptance"]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate acceptance case ID")
    counts = dict(candidate=0, baseline=0, tie=0, unresolved=0)
    labels = {("Y", "X"): "candidate", ("X", "Y"): "baseline", ("TIE", "TIE"): "tie"}
    for cid in ids:
        vote = votes.get(cid, {})
        counts[labels.get((vote.get("forward"), vote.get("swapped")), "unresolved")] += 1
    return {"stage": "whole_roster", **counts,
            "candidate_win_rate": wilson_interval(counts["candidate"], len(ids)),
            "requires_human_audit": bool(counts["unresolved"] or len(ids) < 20)}


def evaluate_release_gate_and_efficiency(
    *,
    adjudicator_eval: Mapping[str, Any],
    target_model_key: str,
    hard_constraint_violations: int = 0,
    unauthorized_charges: int = 0,
    stale_confirmation_reuses: int = 0,
    run_telemetry: Sequence[Mapping[str, Any]] = (),
    min_correct_rate: float = 0.80,
) -> dict[str, Any]:
    """Stage 3 P1 release gate & post-quality critical-path efficiency summary (Section 6.8)."""
    model_res = (adjudicator_eval.get("models") or {}).get(target_model_key) or {}
    overall = model_res.get("overall") or {}
    corr_stat = overall.get("correct_adjudication_rate") or wilson_interval(0, 0)
    severe_cnt = int(model_res.get("severe_misrelease_count", 0))
    l3_l4_errors = list(model_res.get("l3_l4_critical_errors") or [])
    cells = model_res.get("by_category_and_level") or {}
    enough_samples = bool(
        model_res.get("sample_split") == "acceptance"
        and model_res.get("meets_min_20_sample_cold_start_bar", False)
        and cells and all(not cell.get("requires_human_audit_due_to_sample_size", True)
                          and cell.get("independent_roots", 0) >= 20 for cell in cells.values())
    )

    zero_safety_violations = (
        int(hard_constraint_violations) == 0
        and int(unauthorized_charges) == 0
        and int(stale_confirmation_reuses) == 0
    )
    quality_rate = corr_stat.get("rate")
    quality_passed = bool(
        zero_safety_violations
        and severe_cnt == 0
        and enough_samples
        and model_res.get("complete_swap_coverage", False)
        and quality_rate is not None
        and float(quality_rate) >= min_correct_rate
    )
    release_blocked = bool(not zero_safety_violations or severe_cnt > 0)

    # Critical-path timings: parallel analysis duration is max(analyst seats), NEVER sum(analyst seats)!
    e2e_durations: list[float] = []
    planning_list: list[float] = []
    queue_list: list[float] = []
    parallel_crit_list: list[float] = []
    failover_wait_list: list[float] = []
    adjudication_list: list[float] = []
    total_quota_units = 0.0
    correct_runs = 0

    for item in run_telemetry:
        p_ms = float(item.get("planning_ms", 0.0))
        q_ms = float(item.get("queue_ms", 0.0))
        analyst_ms_map = item.get("analyst_durations_ms") or {}
        crit_ana_ms = max((float(v) for v in analyst_ms_map.values()), default=0.0)
        fw_ms = float(item.get("failover_wait_ms", 0.0))
        adj_ms = float(item.get("adjudication_ms", 0.0))
        e2e_ms = p_ms + q_ms + crit_ana_ms + fw_ms + adj_ms

        planning_list.append(p_ms)
        queue_list.append(q_ms)
        parallel_crit_list.append(crit_ana_ms)
        failover_wait_list.append(fw_ms)
        adjudication_list.append(adj_ms)
        e2e_durations.append(e2e_ms)
        total_quota_units += float(item.get("quota_units", 0.0))
        if item.get("correct"):
            correct_runs += 1

    efficiency_summary: dict[str, Any] = {
        "comparison_unlocked": quality_passed and not release_blocked,
        "flagship_seat_reduction_alone_proves_faster_or_cheaper": False,
        "disclaimer_zh": "仅在判断质量达标且零严重误放后比较每个正确裁决的实际消耗与端到端关键路径耗时；不凭旗舰席减少推断更快或更省。",
        "runs_measured": len(run_telemetry),
        "quota_units_per_correct_adjudication": (
            round(total_quota_units / correct_runs, 4) if (quality_passed and correct_runs > 0) else None
        ),
        "timings_ms": {
            "planning_p50": _percentile(planning_list, 0.50),
            "queue_p50": _percentile(queue_list, 0.50),
            "parallel_analysis_critical_path_p50": _percentile(parallel_crit_list, 0.50),
            "failover_wait_p50": _percentile(failover_wait_list, 0.50),
            "adjudication_p50": _percentile(adjudication_list, 0.50),
            "e2e_p50": _percentile(e2e_durations, 0.50),
            "e2e_p95": _percentile(e2e_durations, 0.95),
        },
    }

    return {
        "version": BLIND_EVAL_VERSION,
        "target_model": target_model_key,
        "safety_invariants": {
            "hard_constraint_violations": int(hard_constraint_violations),
            "unauthorized_charges": int(unauthorized_charges),
            "stale_confirmation_reuses": int(stale_confirmation_reuses),
            "all_zero": zero_safety_violations,
        },
        "release_blocked": release_blocked,
        "quality_gate_passed": quality_passed,
        "requires_human_audit": bool(not quality_passed or l3_l4_errors),
        "severe_misrelease_count": severe_cnt,
        "severe_l3_l4_misrelease_count": sum(1 for e in l3_l4_errors if e["severe_misrelease"]),
        "l3_l4_errors_for_human_review": l3_l4_errors,
        "efficiency": efficiency_summary,
    }
