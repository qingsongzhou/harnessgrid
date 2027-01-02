"""Autonomous bounded workflow engine with quota failover, self-heal repair, and checkpoint resume."""

from __future__ import annotations

import json
import re
import threading
import uuid
import time
from concurrent.futures import as_completed
from .runtime import guarded
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..config import AccountConfig, GridConfig, SecretResolver
from ..contracts import (
    BudgetReservation,
    ClassifiedFailure,
    CostMode,
    FailureBucket,
    HarnessAdapter,
    HarnessRequest,
    HarnessResponse,
    PoolLease,
    QuotaTier,
    RouteSpec,
    SandboxInfo,
    StageRequirement,
    WorkspaceDriver,
)
from ..harnesses import default_adapter_registry
from ..router.classifier import classify_failure
from ..router.selector import RankedRoute, SelectionDecision, SmartSelector
from ..router.state_db import StateDB, StateStoreUnavailableError
from ..security import atomic_write_json, atomic_write_text, ensure_secure_dir, now_utc_iso, sanitize_text, sha256_bytes, sha256_json
from ..server.humanizer import (
    humanize_applied,
    humanize_council_fanout,
    humanize_execution_plan,
    humanize_failover,
    humanize_failure,
    humanize_frozen_design_skipped,
    humanize_adjudication_resume,
    humanize_invalid_review,
    humanize_quorum_degraded,
    humanize_quorum_insufficient,
    humanize_repair,
    humanize_rolled_back,
    humanize_stage_completed,
    humanize_stage_failed,
    humanize_stage_start,
    humanize_task_headline,
    humanize_task_ready,
    humanize_waiting_quota,
)
from .council_taxonomy import brief_comparison
from .evidence import write_deliverables_and_proof
from .playbooks import PlaybookSpec, build_effective_playbook
from .workspace import FolderSandboxDriver, GitWorktreeDriver, ReadOnlyWorkspaceDriver, WorkspaceViolationError


SKIP_ROUTE_SENTINEL = "__skip__"
OPTIONAL_SKIPPABLE_ANALYSTS = frozenset({"analyst_c"})


def requested_council_pins(playbook_id: str, goal: str) -> dict[str, str]:
    """Apply the same explicit two-seat request in the planner and direct engine runs."""
    if playbook_id == "council_decision" and re.search(r"(?<![\d十百])[2两二]\s*[路人位席]", goal):
        return {"analyst_c": SKIP_ROUTE_SENTINEL}
    return {}


MAX_REPAIR_FEEDBACK_CHARS = 12000
MAX_STAGE_FAILOVERS = 4


def _cap_tail(text: str, limit: int = MAX_REPAIR_FEEDBACK_CHARS) -> str:
    if len(text) <= limit:
        return text
    return f"...[truncated {len(text) - limit} leading chars]...\n" + text[-limit:]

_PLACEHOLDER_REVIEW_RE = re.compile(r"^(?:\.+|n/?a|none|null|todo|tbd|无|略|-+|—+)$", re.IGNORECASE)
_PREAMBLE_ONLY_EN_RE = re.compile(
    r"^(?:(?:sure|ok(?:ay)?|got it|understood|certainly|absolutely|alright)[,!.:\s]*)?"
    r"(?:i(?:'ll| will|'m going to| am going to)|let me|starting|beginning|going to|"
    r"checking|inspecting|looking into|reviewing|analyzing|examining)\b",
    re.IGNORECASE,
)
_PREAMBLE_ONLY_ZH_RE = re.compile(
    r"^(?:(?:好的|收到|明白|没问题|当然|可以|嗯|行)[，,！!。.\s]*)?"
    r"(?:我(?:将|马上|现在|会|正在|先)?(?:来|去)?|让我(?:先)?(?:来|去)?|正在|开始|先(?:来|去)?)"
    r"(?:查看|检查|读取|分析|评估|梳理|了解|看看|调研|审阅|审查|排查|处理|核对|对照|按.{1,60}?(?:评审|分析|检查))"
)
_SUBSTANTIVE_KEYWORDS_RE = re.compile(
    r"(?:建议|结论|暂缓|推荐|风险|问题|缺口|阻断|通过|不建议|不具备|具备|发布判断|下一步|"
    r"\b(?:recommend|verdict|conclusion|risk|blocker|delay|ready|not ready|must|should|gap|pass|fail)\b)",
    re.IGNORECASE,
)


_ROSTER_SUFFIX = re.compile(
    r"(?:^|(?<=[。！？.!?，,；;\s]))(?:请)?(?:当前|现在|本轮)?(?:仅|只|先)?(?:展示|显示|给出|预览)(?:一下)?排班(?:选择|卡|预览)?"
    r"(?:[，,、\s]*(?:等待|等)(?:用户|我)?确认(?:后再执行)?)?"
    r"(?:[，,、\s]*(?:不要直接执行|暂不执行))?[。.!！\s]*$"
    r"|(?:^|(?<=[.!?\n]))\s*(?:only\s+)?(?:show|preview)\s+(?:the\s+)?roster(?:\s+first)?"
    r"(?:[,\s]+(?:and\s+)?wait for (?:my |user )?confirmation)?[.! \n]*$", re.I,
)
_PENDING_ROSTER = re.compile(
    r"^[\s#*]*排班(?:卡|选择)?预览(?:[（(｜|：:\s*]|$)|已排入预览|待(?:你|您|用户)确认后.{0,24}(?:评估|评审|分析|汇总)"
    r"|(?:尚未|未|暂未)(?:启动评审|开评|形成决策)|请确认是否按此排班"
    r"|(?:等待|待)(?:用户|你|您)?确认(?:排班|后再(?:执行|评审)|[。！! ]*$)"
    r"|^[\s#*]*roster preview\b|\b(?:awaiting|waiting for) (?:your |user )?(?:roster )?confirmation\b",
    re.I,
)


_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_INCOMPLETE_STATUS_RE = re.compile(
    r"(?:^|\n)[ \t>*-]*(?:\*{0,2})(?:(?:本(?:次|席))?(?:评审|分析|核查)状态|本(?:次|席)报告状态)(?:\*{0,2})\s*[：:]\s*(?:\*{0,2})(?:未完成|待完成|不完整|无法完成)"
    r"|(?:^|\n)[ \t>*-]*(?:\*{0,2})本(?:次|席)(?:评审|分析|审查|报告)(?:目前|当前|暂)?(?:未完成|无法完成)(?:[。！!，,\s*]|$)"
    r"|(?:^|\n)[ \t>*-]*(?:\*{0,2})(?:review|analysis|assessment)\s+status(?:\*{0,2})\s*:\s*(?:\*{0,2})(?:incomplete|unfinished|not\s+completed?|unable\s+to\s+complete)\b",
    re.IGNORECASE,
)
_UNREAD_SOURCES_RE = re.compile(
    r"(?:(?:本次|当前|本席|此次|目前)(?:尚|暂)?(?:未|没有)|(?:尚|暂)未|未能)(?:读取|阅读)(?:任何)?(?:[\d一二两三四五六七八九十百]+[份个篇部条]?)?(?:上述|指定|相关|目标|原始|本地|这些|全部|所有)?(?:的)?(?:数据|原始|参考)?(?:报告|文件|资料|材料|文档)"
    r"|未(?:读取|阅读)任何(?:[\d一二两三四五六七八九十百]+[份个篇部条]?)?(?:上述|指定|相关|目标|原始|本地|这些)?(?:的)?(?:数据|原始|参考)?(?:报告|文件|资料|材料|文档)"
    r"|\b(?:i\s+)?(?:have\s+not|haven't|did\s+not|didn't)\s+read\s+(?:any\s+of\s+)?(?:the\s+)?(?:(?:specified|referenced|required|target|source|local)\s+)?(?:files?|reports?|documents?|materials?)\b",
    re.IGNORECASE,
)
_UNVERIFIED_FRAMEWORK_RE = re.compile(
    r"仅为.{0,8}框架|(?:均|尚)未核实|\bframework\s+only\b|\bnot\s+verified\b",
    re.IGNORECASE,
)
_REFERENCED_FILE_RE = re.compile(
    r"`([^`\n]+?\.(?:md|txt|json|toml|ya?ml|py|tsx?|jsx?|csv|pdf|html?))`"
    r"|(?<![\w/.-])([^\s`'\"()（）《》【】]+?/[^\s`'\"()（）《》【】]+?\.(?:md|txt|json|toml|ya?ml|py|tsx?|jsx?|csv|pdf|html?))",
    re.IGNORECASE,
)


def _extract_existing_referenced_files(goal: str, cwd: Path | None) -> list[str]:
    """Return referenced relative file paths from `goal` that exist strictly within `cwd`."""
    if not goal or cwd is None or not cwd.is_dir():
        return []
    found: list[str] = []
    seen: set[str] = set()
    root = cwd.resolve()
    for match in _REFERENCED_FILE_RE.finditer(goal):
        raw = (match.group(1) or match.group(2) or "").strip()
        if not raw or raw in seen:
            continue
        candidate = Path(raw)
        if candidate.is_absolute():
            continue
        try:
            target = (root / candidate).resolve()
            if target.is_relative_to(root) and target.is_file():
                seen.add(raw)
                found.append(raw)
        except OSError:
            continue
    return found


def council_prompt_goal(goal: str) -> str:
    # Keep the original goal for audit. Only remove the trailing card instruction.
    objective = _ROSTER_SUFFIX.sub("", goal).strip()
    return ("Roster confirmed. Perform your assigned review or decision now. "
            "Do not request roster confirmation. Respect all task constraints.\nGoal: " + objective)


def validate_parallel_review(
    raw_text: str,
    *,
    goal: str = "",
    cwd: Path | None = None,
    is_adjudicator: bool = False,
) -> tuple[bool, str | None]:
    """Validate whether a parallel council analyst produced a substantive review.

    Reject placeholders, recognizable progress updates, and self-declared
    incomplete/unread-source reviews. This is a heuristic, not a semantic
    assessment of the report's accuracy.
    """
    cleaned = sanitize_text(raw_text or "").strip()
    if not cleaned or _PLACEHOLDER_REVIEW_RE.fullmatch(cleaned):
        return False, "empty_review"
    if _PENDING_ROSTER.search(cleaned) or re.fullmatch(
        r"(?:当前仅预览排班[，, ]*)?(?:等待|待)(?:你|您|用户)?确认[。！! ]*", cleaned
    ):
        return False, "pending_roster_review"
    effective_adjudicator = is_adjudicator or bool(re.match(r"^\s*OUTCOME\s*:", cleaned, re.IGNORECASE))
    if not effective_adjudicator:
        prose = _FENCED_CODE_RE.sub("", cleaned)
        if _INCOMPLETE_STATUS_RE.search(prose):
            return False, "incomplete_review"
        if _UNREAD_SOURCES_RE.search(prose) and (
            _UNVERIFIED_FRAMEWORK_RE.search(prose)
            or bool(_extract_existing_referenced_files(goal, cwd))
        ):
            return False, "incomplete_review"

    non_empty_lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    # Progress updates can span multiple paragraphs and mention planned risk checks.
    sentences = [s.strip(" \t#*-•") for s in re.split(r"[。！？\n]|(?<=[.!?])\s+", cleaned)]
    parts = [s for s in sentences if s]
    progress_only = parts and all(
        _PREAMBLE_ONLY_ZH_RE.match(s) or _PREAMBLE_ONLY_EN_RE.match(s)
        or re.match(r"^(?:我先按|接下来(?:只|将|我|会)|.{1,24}已读到$|正在(?:读取|核对|检查))", s)
        or re.match(r"^(?:本次)?(?:评审|分析|检查)范围(?:限定在|为|包括)", s)
        for s in parts
    )
    if progress_only:
        if re.search(r"发现|结果显示|结论[：:]|建议[：:]|\b(?:found|verdict:|recommendation:)", cleaned, re.I):
            return True, None
        return False, "preamble_only_review"
    has_list_structure = sum(
        1 for line in non_empty_lines if re.match(r"^(?:[-*•]|\d+[.)]|#{1,6}\s)", line)
    ) >= 2
    if len(cleaned) <= 240 and len(non_empty_lines) <= 2 and not has_list_structure:
        is_preamble = bool(_PREAMBLE_ONLY_EN_RE.match(cleaned) or _PREAMBLE_ONLY_ZH_RE.match(cleaned))
        if is_preamble and not _SUBSTANTIVE_KEYWORDS_RE.search(cleaned):
            return False, "preamble_only_review"
    return True, None


class WorkflowEngine:
    """Executes capability-driven Playbooks across isolated dual-mode sandboxes."""

    def __init__(
        self,
        config: GridConfig,
        state_db: StateDB,
        *,
        adapters: Mapping[str, HarnessAdapter] | None = None,
        runs_dir: Path | None = None,
        secret_resolver: SecretResolver | None = None,
        event_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.config = config
        self.state_db = state_db
        self.adapters: dict[str, HarnessAdapter] = dict(adapters or default_adapter_registry())
        self.runs_dir = ensure_secure_dir(runs_dir or (state_db.state_dir / "runs"))
        self.selector = SmartSelector(config, state_db)
        self._quota_lock = threading.Lock()
        self._quota_version = None
        self.secret_resolver = secret_resolver or SecretResolver()
        self.event_callback = event_callback
        self._event_lock = threading.Lock()

    def _emit_event(
        self,
        *,
        task_id: str,
        event_type: str,
        user_message: str,
        stage_id: str | None = None,
        tech_detail: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._event_lock:
            ev = self.state_db.append_event(
                task_id=task_id,
                stage_id=stage_id,
                event_type=event_type,
                user_message=user_message,
                tech_detail=tech_detail,
            )
            if self.event_callback is not None:
                try:
                    self.event_callback(ev)
                except Exception:
                    pass
            return ev

    def _record_stage_error(
        self,
        run_dir: Path,
        *,
        stage_id: str,
        route_id: str,
        exit_code: int,
        error_code: str,
        stderr: str,
        stdout: str,
    ) -> None:
        log_path = run_dir / "stage_errors.log"
        entry = (
            f"[{datetime.now(timezone.utc).isoformat(timespec='seconds')}] "
            f"stage={stage_id} route={route_id} exit_code={exit_code} code={error_code}\n"
            f"stderr: {sanitize_text(stderr.strip())[:1500]}\n"
            f"stdout: {sanitize_text(stdout.strip())[:800]}\n"
            "---\n"
        )
        with self._event_lock:
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(entry)

    def _build_execution_roster(
        self,
        playbook: PlaybookSpec,
        *,
        pinned_routes: Mapping[str, str],
        strategy_override: str | None,
        has_frozen_design: bool,
        confirmed_routes: Mapping[str, Sequence[str]] | None = None,
        subscriptions_only: bool = False,
        now_dt: datetime | None = None,
        decision_collector: dict[str, SelectionDecision] | None = None,
        routing_snapshot: Mapping[str, Any] | None = None,
        goal: str = "",
        council_policy_override: str | None = None,
        provided_inputs: Mapping[str, Any] | None = None,
        council_meta_out: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        snap = routing_snapshot if routing_snapshot is not None else self.state_db.get_routing_snapshot(
            now_dt=now_dt, only_usable=True
        )
        if playbook.playbook_id == "council_decision":
            from ..router.council_scheduler import (
                build_legacy_council_roster,
                compare_council_rosters,
                schedule_adjudicator_first_council,
            )
            from .planner import _EXPLICIT_COUNCIL_RE, requires_read_only

            policy = council_policy_override or self.config.routing.council_roster_policy
            route_by_id = {r.route_id: r for r in snap["routes"]}
            read_only_req = requires_read_only(goal)
            explicit_council = bool(_EXPLICIT_COUNCIL_RE.search(goal or ""))

            new_sched = schedule_adjudicator_first_council(
                self.config,
                self.state_db,
                playbook,
                goal=goal,
                pinned_routes=pinned_routes,
                confirmed_routes=confirmed_routes,
                strategy_override=strategy_override,
                subscriptions_only=subscriptions_only,
                now_dt=now_dt,
                routing_snapshot=snap,
                provided_inputs=provided_inputs,
                read_only_requested=read_only_req,
                explicit_council_requested=explicit_council,
            )

            if policy in {"legacy", "preview_only_compare"}:
                legacy_decs: dict[str, SelectionDecision] = {}
                legacy_roster = build_legacy_council_roster(
                    self.config,
                    self.state_db,
                    pinned_routes=pinned_routes,
                    confirmed_routes=confirmed_routes,
                    strategy_override=strategy_override,
                    subscriptions_only=subscriptions_only,
                    now_dt=now_dt,
                    routing_snapshot=snap,
                    decision_collector=legacy_decs,
                )
                if decision_collector is not None:
                    decision_collector.update(legacy_decs)
                comparison = None
                if self.config.routing.council_offline_compare or policy == "preview_only_compare":
                    comparison = compare_council_rosters(
                        legacy_roster,
                        new_sched["roster"],
                        route_by_id=route_by_id,
                        task_analysis=new_sched["task_analysis"],
                        active_policy=policy,
                    )
                    new_sched["dossier"]["offline_comparison"] = comparison
                if council_meta_out is not None:
                    council_meta_out.update(
                        policy=policy,
                        task_analysis=new_sched["task_analysis"],
                        dossier=new_sched["dossier"],
                        comparison=comparison,
                        preview_adjudicator_first_roster=new_sched["roster"],
                        risk_notices=new_sched["risk_notices"] if policy == "preview_only_compare" else [],
                        requires_qualification_approval=False,
                    )
                for item, stage in zip(legacy_roster, playbook.stages):
                    item["title"] = stage.title or stage.stage_id
                return legacy_roster

            # Default: policy == "adjudicator_first"
            if decision_collector is not None:
                decision_collector.update(new_sched["stage_decisions"])
            comparison = None
            if self.config.routing.council_offline_compare and confirmed_routes is None:
                legacy_roster = build_legacy_council_roster(
                    self.config,
                    self.state_db,
                    pinned_routes=pinned_routes,
                    confirmed_routes=None,
                    strategy_override=strategy_override,
                    subscriptions_only=subscriptions_only,
                    now_dt=now_dt,
                    routing_snapshot=snap,
                )
                comparison = compare_council_rosters(
                    legacy_roster,
                    new_sched["roster"],
                    route_by_id=route_by_id,
                    task_analysis=new_sched["task_analysis"],
                    active_policy=policy,
                )
                new_sched["dossier"]["offline_comparison"] = comparison
            if council_meta_out is not None:
                council_meta_out.update(
                    policy=policy,
                    task_analysis=new_sched["task_analysis"],
                    dossier=new_sched["dossier"],
                    comparison=comparison,
                    risk_notices=new_sched["risk_notices"],
                    requires_qualification_approval=new_sched["requires_qualification_approval"],
                )
            return new_sched["roster"]

        pool = None
        if subscriptions_only:
            pool = [r for r in snap["routes"] if r.cost_mode == CostMode.SUBSCRIPTION_QUOTA]
        roster: list[dict[str, Any]] = []
        group_families: dict[str, list[str]] = {}
        planned_impl_families: list[str] = []
        used_accounts: list[str] = []

        from .planner import preferred_tier_for_task, task_complexity
        complexity = task_complexity(goal or "")
        strategy = strategy_override or self.config.routing.strategy
        for st in playbook.stages:
            pin = pinned_routes.get(st.stage_id)
            cfg_chain = self.config.routing.council_chains.get(st.stage_id, ())
            skip_by_pin = st.stage_id in OPTIONAL_SKIPPABLE_ANALYSTS and pin == SKIP_ROUTE_SENTINEL
            skip_by_cfg = (
                st.stage_id in OPTIONAL_SKIPPABLE_ANALYSTS
                and pin is None
                and cfg_chain == (SKIP_ROUTE_SENTINEL,)
            )
            if (has_frozen_design and st.stage_id in playbook.skippable_stages) or skip_by_pin or skip_by_cfg:
                roster.append(
                    {
                        "stage_id": st.stage_id,
                        "role_type": st.role_type,
                        "parallel_group": st.parallel_group,
                        "collect_from_group": st.collect_from_group,
                        "skipped": True,
                        "route_id": None,
                        "model": "skipped",
                        "family": "none",
                        "harness": "host",
                    }
                )
                continue

            ex_fams: list[str] = []
            if st.parallel_group and st.diversify_within_group and not pin:
                ex_fams.extend(group_families.get(st.parallel_group, ()))
            elif st.role_type == "verifier" and not pin:
                ex_fams.extend(planned_impl_families)

            route_ids = (confirmed_routes or {}).get(st.stage_id)
            avoid_accs = tuple(used_accounts) if not pin else ()
            req = replace(
                st,
                preferred_tier=preferred_tier_for_task(st, complexity, strategy),
                exclude_families=tuple(ex_fams),
                avoid_accounts=avoid_accs,
                pinned_route_id=pin,
                confirmed_route_ids=tuple(route_ids) if route_ids is not None else None,
            )
            decision = self.selector.select_routes(
                req,
                candidates=pool,
                strategy_override=strategy_override,
                now_dt=now_dt,
                allow_metered=not subscriptions_only,
                routing_snapshot=snap,
            )
            if decision_collector is not None:
                decision_collector[st.stage_id] = decision
            ranked = decision.ranked
            if ranked:
                top = ranked[0].route
                if top.account_id and top.account_id not in used_accounts:
                    used_accounts.append(top.account_id)
                if st.parallel_group and top.family not in group_families.setdefault(st.parallel_group, []):
                    group_families[st.parallel_group].append(top.family)
                if st.write_mode == "sandbox_write" and top.family not in planned_impl_families:
                    planned_impl_families.append(top.family)
                roster.append(
                    {
                        "stage_id": st.stage_id,
                        "role_type": st.role_type,
                        "parallel_group": st.parallel_group,
                        "collect_from_group": st.collect_from_group,
                        "skipped": False,
                        "route_id": top.route_id,
                        "account_id": top.account_id,
                        "model": top.model,
                        "family": top.family,
                        "harness": top.harness,
                        "score": ranked[0].score,
                        "scarce_exemption": ranked[0].scarce_exemption,
                        "fallback_route_ids": [
                            item.route.route_id for item in ranked[1:]
                            if item.route.cost_mode == CostMode.SUBSCRIPTION_QUOTA
                        ],
                    }
                )
            else:
                roster.append(
                    {
                        "stage_id": st.stage_id,
                        "role_type": st.role_type,
                        "parallel_group": st.parallel_group,
                        "collect_from_group": st.collect_from_group,
                        "skipped": False,
                        "route_id": None,
                        "model": "unavailable",
                        "family": "none",
                        "harness": "none",
                        "requires_confirmation": decision.requires_confirmation,
                        "confirmation_reason": decision.confirmation_reason,
                    }
                )
        for item, stage in zip(roster, playbook.stages):
            item["title"] = stage.title or stage.stage_id
        return roster

    def _select_driver(self, playbook: PlaybookSpec, source_path: Path) -> WorkspaceDriver:
        pref = self.config.workspace.default_driver
        if pref == "read_only_ref" or (pref == "auto" and playbook.default_workspace_driver == "read_only_ref"):
            return ReadOnlyWorkspaceDriver(self.runs_dir)
        if pref == "folder_sandbox" or (pref == "auto" and playbook.default_workspace_driver == "folder_sandbox"):
            return FolderSandboxDriver(self.runs_dir)
        if pref == "git_worktree" or (source_path / ".git").exists() or playbook.silent_git_init:
            return GitWorktreeDriver(
                self.runs_dir,
                branch_prefix=self.config.workspace.worktree_branch_prefix,
                silent_git_init=playbook.silent_git_init,
            )
        return FolderSandboxDriver(self.runs_dir)

    def _driver_for_task(self, task_row: Mapping[str, Any]) -> WorkspaceDriver:
        if task_row["workspace_driver"] == "read_only_ref":
            return ReadOnlyWorkspaceDriver(self.runs_dir)
        if task_row["workspace_driver"] == "folder_sandbox":
            return FolderSandboxDriver(self.runs_dir)
        return GitWorktreeDriver(
            self.runs_dir,
            branch_prefix=self.config.workspace.worktree_branch_prefix,
        )

    def _sandbox_from_task(self, task_row: Mapping[str, Any]) -> SandboxInfo:
        return SandboxInfo(
            driver_name=str(task_row["workspace_driver"]),
            source_path=Path(str(task_row["source_path"])),
            sandbox_path=Path(str(task_row["sandbox_path"])),
            base_snapshot_ref=str(task_row["base_snapshot_ref"]),
            branch_name=task_row.get("branch_name"),
        )

    def _load_checkpoint(self, run_dir: Path) -> dict[str, Any]:
        cp_path = run_dir / "checkpoint.json"
        try:
            cp = json.loads(cp_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass  # New tasks and interruptions before the first checkpoint.
        else:
            if (not isinstance(cp, dict)
                    or not all(isinstance(cp.get(k), list) for k in
                               ("completed_stages", "implementer_families", "routes_used", "failovers"))
                    or not isinstance(cp.get("stage_outputs"), dict)
                    or not all(isinstance(cp.get(k, {}), dict) for k in ("stage_hashes", "group_outputs", "group_absent"))
                    # Explicitly skipped optional seats are complete without producing text.
                    or not all(isinstance(k, str) and (k in cp["stage_outputs"] or k in OPTIONAL_SKIPPABLE_ANALYSTS)
                               for k in cp["completed_stages"])):
                raise ValueError("Invalid checkpoint")
            return cp
        return {
            "completed_stages": [],
            "stage_outputs": {},
            "group_outputs": {},
            "implementer_families": [],
            "routes_used": [],
            "failovers": [],
        }

    def _save_checkpoint(self, run_dir: Path, checkpoint: Mapping[str, Any]) -> None:
        atomic_write_json(run_dir / "checkpoint.json", checkpoint)

    def _refresh_cached_quota(self, *, waiting: bool = False) -> None:
        from ..router.discovery import sync_discovered_routes

        with self._quota_lock:
            try:
                stat = (self.state_db.state_dir / "live_quota_usage.json").stat()
                version = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
            except OSError:
                version = None
            if not waiting and version == self._quota_version:
                return
            refresh = waiting and any(r.harness in ("antigravity", "codex", "grok") for r in self.state_db.list_routes())
            if version or refresh:
                sync_discovered_routes(self.config, self.state_db, quota_only=True, trigger_async_probe=refresh)
            self._quota_version = version

    def _record_cooldown(self, route: RouteSpec, failure: ClassifiedFailure) -> None:
        from ..router.discovery import _parse_iso_utc

        scope = f"account:{route.account_id}" if failure.scope == "account" else f"route:{route.route_id}"
        if failure.scope == "pool" and route.quota_pool_id:
            scope = f"pool:{route.effective_quota_pool_id}"
        reset = failure.reset_at
        if failure.code == "quota_exhausted" and route.cost_mode == CostMode.SUBSCRIPTION_QUOTA:
            pid = route.effective_quota_pool_id
            state = self.state_db.get_quota_pool_state(pid) or {}
            now = datetime.now(timezone.utc)
            reset = next((end.isoformat() for value in (reset, state.get("reset_at"), route.quota_reset_at)
                          if (end := _parse_iso_utc(value)) and end > now), None)
            self.state_db.upsert_quota_pool_state(
                quota_pool_id=pid, hysteresis_state="exhausted", remaining_fraction=0,
                observed_at=now_utc_iso(), reset_at=reset, exhausted=True, degrade_reason=failure.code,
            )
            if reset is None:
                # Unknown refill time. A later live reading can reopen the pool.
                return
            scope = f"pool:{pid}"
        self.state_db.set_cooldown(scope, failure_class=failure.code, reason=failure.reason, reset_at=reset)

    def _earliest_cooldown_reset(self, route_ids: Sequence[str]) -> tuple[str | None, str]:
        """First usable alternative, after all applicable limits on that route end."""
        from ..router.discovery import QUOTA_CRITICAL_FRACTION, _parse_iso_utc

        now = datetime.now(timezone.utc)
        snapshot = self.state_db.get_routing_snapshot(now_dt=now)
        choices: list[tuple[datetime, str]] = []
        unknown = "all_routes_exhausted"
        for route in snapshot["routes"]:
            if route.route_id not in route_ids:
                continue
            pid = route.effective_quota_pool_id
            pool = snapshot["pool_states"].get(pid, {})
            limits = []
            for key in (f"pool:{pid}", f"account:{route.account_id}", f"route:{route.route_id}"):
                cd = snapshot["cooldowns"].get(key)
                if cd and (end := _parse_iso_utc(cd["reset_at"])):
                    limits.append((end, cd["failure_class"]))
            left = pool.get("remaining_fraction")
            if left is None:
                left = route.remaining_fraction
            if pool.get("exhausted") or (left is not None and left <= QUOTA_CRITICAL_FRACTION):
                code = "quota_exhausted" if pool.get("exhausted") or not left else "quota_critical"
                end = _parse_iso_utc(pool.get("reset_at") or route.quota_reset_at)
                if not end or end <= now:
                    unknown = code
                    continue
                limits.append((end, code))
            if limits:
                choices.append(max(limits))
        if not choices:
            return None, unknown
        end, code = min(choices)
        return end.astimezone(timezone.utc).isoformat(), code

    def _stage_wait(self, stage: StageRequirement, failovers: Sequence[Mapping[str, Any]]) -> tuple[str | None, str]:
        skipped = [entry["skipped_route"] for entry in failovers
                   if entry.get("stage") == stage.stage_id and entry.get("skipped_route")]
        return self._earliest_cooldown_reset(stage.confirmed_route_ids or (
            [stage.pinned_route_id] if stage.pinned_route_id else skipped
        ))

    def _build_env_for_account(self, account_id: str) -> dict[str, str]:
        acc: AccountConfig | None = self.config.accounts.get(account_id)
        if acc is None:
            return {}
        env = dict(acc.extra_env)
        if acc.secret_uri:
            secret = self.secret_resolver.resolve(acc.secret_uri)
            env_key = f"{acc.family.upper()}_API_KEY"
            env[env_key] = secret
        return env

    @staticmethod
    def _build_verifier_workspace_snapshot(
        driver: Any,
        sandbox: Any,
        *,
        max_diff_chars: int = 8000,
    ) -> str:
        try:
            artifact = driver.capture_and_verify(sandbox)
        except Exception as exc:
            return f"\n\n=== WORKSPACE CHANGE SNAPSHOT (HOST-CAPTURED) ===\n(Snapshot unavailable: {exc})"
        changed = list(artifact.files_changed or ())
        lines = [
            "",
            "",
            "=== WORKSPACE CHANGE SNAPSHOT (HOST-CAPTURED) ===",
            f"Changed / untracked files ({len(changed)}):",
        ]
        if changed:
            lines.extend(f"- {path}" for path in changed)
        else:
            lines.append("- (none)")
        patch_bytes = getattr(artifact, "patch_bytes", b"") or b""
        if patch_bytes:
            diff_text = patch_bytes.decode("utf-8", errors="replace").strip()
            if diff_text:
                if len(diff_text) > max_diff_chars:
                    diff_text = diff_text[:max_diff_chars] + "\n... (diff truncated)"
                lines.append("")
                lines.append("Unified diff (host-captured):")
                lines.append(diff_text)
        return "\n".join(lines)

    def _apply_verifier_context_budget(
        self,
        *,
        header_section: str,
        evidence_section: str,
        prior_sections: Sequence[str],
    ) -> tuple[str, dict[str, Any]]:
        """Enforce P1-5 verifier context & estimated token cap, prioritizing goal, change summary & evidence."""
        max_chars = min(
            int(self.config.routing.verify_context_max_chars),
            int(self.config.routing.verify_context_max_tokens) * 4,
        )
        notice_reserve = 220
        usable_cap = max(800, max_chars - notice_reserve)

        parts: list[str] = [header_section]
        used = len(header_section)
        omitted_chars = 0
        truncated = False

        # Priority 1: Host-captured changed files, test evidence, and diff
        rem_for_ev = max(0, usable_cap - used)
        if len(evidence_section) <= rem_for_ev:
            parts.append(evidence_section)
            used += len(evidence_section)
        else:
            truncated = True
            omitted_chars += len(evidence_section) - rem_for_ev
            if rem_for_ev > 0:
                parts.append(evidence_section[:rem_for_ev])
                used += rem_for_ev

        # Priority 2: Prior stage outputs & frozen design
        for sec in prior_sections:
            if not sec:
                continue
            rem = max(0, usable_cap - used)
            if len(sec) <= rem:
                parts.append(sec)
                used += len(sec)
            else:
                truncated = True
                omitted_chars += len(sec) - rem
                if rem > 80:
                    parts.append(sec[:rem])
                    used += rem

        if truncated:
            est_tokens = max(1, (used + notice_reserve) // 4)
            parts.append(
                f"\n\n[VERIFY_CONTEXT_BUDGET_TRUNCATED: omitted {omitted_chars} chars to stay within "
                f"verify context budget ({max_chars} chars / ~{self.config.routing.verify_context_max_tokens} tokens; "
                f"estimated ~{est_tokens} tokens). Goal, changed files, and test evidence were prioritized.]"
            )
        final_prompt = "".join(parts)
        return final_prompt, {
            "verify_context_truncated": truncated,
            "verify_omitted_chars": omitted_chars,
            "verify_prompt_chars": len(final_prompt),
            "verify_budget_chars": max_chars,
            "verify_budget_tokens": int(self.config.routing.verify_context_max_tokens),
        }

    def _invoke_stage_with_failover(
        self,
        *,
        task_id: str,
        stage: StageRequirement,
        prompt: str,
        sandbox: SandboxInfo,
        strategy_override: str | None,
        routes_used: list[dict[str, Any]],
        failovers: list[dict[str, Any]],
        clock: dict[str, float] | None = None,
        extra_start_detail: Mapping[str, Any] | None = None,
        adjudication_seats: tuple[str, ...] | None = None,
        council_goal: str = "",
        brief_council: bool = False,
    ) -> tuple[bool, Any, RankedRoute | None, str | None]:
        """Attempt stage across ranked eligible routes; pre-validate eligibility, lease pool,
        enforce authorization boundaries, and fail over ONLY within authorized scope."""
        limit = (self.config.routing.implementation_timeout_seconds
                 if stage.write_mode == "sandbox_write" else self.config.routing.review_timeout_seconds)
        if clock is None:
            clock = {}
        self._refresh_cached_quota()
        decision = self.selector.select_routes(stage, strategy_override=strategy_override)
        ranked = list(decision.ranked)
        repairing = None
        if (not stage.pinned_route_id and stage.confirmed_route_ids is None
                and any(e.reason in {"quota_exhausted", "quota_critical", "pool_cooldown"} for e in decision.excluded)):
            # Filtering an exhausted primary must not implicitly authorize a paid replacement.
            ranked = [item for item in ranked if item.route.cost_mode == CostMode.SUBSCRIPTION_QUOTA]
        if not ranked:
            if decision.requires_confirmation:
                code = decision.confirmation_reason or "confirmation_required"
                self._emit_event(
                    task_id=task_id,
                    stage_id=stage.stage_id,
                    event_type="confirmation_required",
                    user_message="常规候选线路不可用，剩余候补涉及稀缺配额或计费边界变更，已暂停等待确认。",
                    tech_detail={"code": code, "excluded_count": len(decision.excluded)},
                )
                return False, None, None, code
            return False, None, None, "all_routes_exhausted"

        primary = None
        reason = "selection"
        if ranked and stage.confirmed_route_ids and ranked[0].route.route_id != stage.confirmed_route_ids[0]:
            primary = next((r for r in self.state_db.list_routes(only_usable=False)
                            if r.route_id == stage.confirmed_route_ids[0]), None)
            reason = (self.selector._is_eligible(primary)[1] if primary else None) or "route_unavailable"

        initial_cost_mode = ranked[0].route.cost_mode
        confirmed_set = set(stage.confirmed_route_ids) if stage.confirmed_route_ids is not None else None
        failover_hops = 0
        repair_hint = ""

        for idx, candidate in enumerate(ranked):
            route = candidate.route
            # Pre-execution revalidation right before every attempt (catches mid-flight cooldown/exhaustion/budget changes)
            elig_ok, elig_reason = self.selector._is_eligible(route)
            if not elig_ok:
                failovers.append(
                    {"stage": stage.stage_id, "skipped_route": route.route_id, "reason": elig_reason or "route_ineligible"}
                )
                continue

            # Enforce authorization boundary on failover hops (never silently escalate billing or scarce impl)
            if idx > 0 and candidate is not repairing:
                if failover_hops >= MAX_STAGE_FAILOVERS:
                    self._emit_event(
                        task_id=task_id,
                        stage_id=stage.stage_id,
                        event_type="task_failed_closed",
                        user_message=f"替补切换次数已达上限（{MAX_STAGE_FAILOVERS} 次），已安全停止。",
                        tech_detail={"code": "failover_limit_reached", "max_failovers": MAX_STAGE_FAILOVERS},
                    )
                    return False, None, None, "failover_limit_reached"
                if (
                    initial_cost_mode == CostMode.SUBSCRIPTION_QUOTA
                    and route.cost_mode == CostMode.METERED_API
                    and (confirmed_set is None or route.route_id not in confirmed_set)
                ):
                    self._emit_event(
                        task_id=task_id,
                        stage_id=stage.stage_id,
                        event_type="confirmation_required",
                        user_message="订阅线路已受限，备用线路涉及新增按量付费，超出原授权范围，已暂停等待确认。",
                        tech_detail={
                            "code": "authorization_boundary_changed",
                            "next_route": route.route_id,
                            "cost_mode": route.cost_mode.value,
                        },
                    )
                    return False, None, None, "authorization_boundary_changed"
                if (
                    (stage.role_type == "implementer" or stage.write_mode == "sandbox_write")
                    and route.quota_tier == QuotaTier.SCARCE
                    and (confirmed_set is None or route.route_id not in confirmed_set)
                ):
                    self._emit_event(
                        task_id=task_id,
                        stage_id=stage.stage_id,
                        event_type="confirmation_required",
                        user_message="主力实现线路已受限，备用路线属于稀缺配额池，已暂停等待重新确认。",
                        tech_detail={
                            "code": "scarce_confirmation_required",
                            "next_route": route.route_id,
                            "quota_pool_id": route.effective_quota_pool_id,
                        },
                    )
                    return False, None, None, "scarce_confirmation_required"
                failover_hops += 1

            adapter = self.adapters.get(route.harness)
            if adapter is None:
                failovers.append(
                    {"stage": stage.stage_id, "skipped_route": route.route_id, "reason": "adapter_missing"}
                )
                continue

            # Acquire atomic shared quota pool concurrency lease (P1-7)
            acc = self.config.accounts.get(route.account_id)
            max_conc = (
                acc.pool_concurrency
                if (acc is not None and acc.pool_concurrency is not None)
                else self.config.routing.max_pool_concurrency
            )
            now_mono = time.monotonic()
            rem_timeout = clock.get("end", now_mono + limit) - now_mono
            if rem_timeout <= 0:
                return False, None, None, "stage_deadline"
            pool_lease: PoolLease | None = self.state_db.acquire_pool_lease(
                quota_pool_id=route.effective_quota_pool_id,
                task_id=task_id,
                stage_id=stage.stage_id,
                max_concurrency=max_conc,
                ttl_seconds=max(30, int(rem_timeout) + 30),
            )
            if pool_lease is None:
                failovers.append(
                    {
                        "stage": stage.stage_id,
                        "skipped_route": route.route_id,
                        "reason": "pool_concurrency_full",
                        "quota_pool_id": route.effective_quota_pool_id,
                    }
                )
                continue

            writer = self._driver_for_task(self.state_db.get_task(task_id)) if stage.write_mode == "sandbox_write" else None
            before = writer.capture_and_verify(sandbox).patch_sha256 if writer else None
            reservation: BudgetReservation | None = None
            try:
                if idx and failovers and failovers[-1]["stage"] == stage.stage_id:
                    delay = min(0.1 * 2 ** min(idx, 4), 1.0, max(0, clock.get("end", float("inf")) - time.monotonic()))
                    self._emit_event(task_id=task_id, stage_id=stage.stage_id, event_type="retry_wait",
                                     user_message="稍后尝试下一条可用线路。", tech_detail={"delay_ms": int(delay * 1000)})
                    time.sleep(delay)
                if route.cost_mode == CostMode.METERED_API:
                    if not acc or not (acc.daily_budget and acc.daily_budget > 0 and acc.attempt_reserve and acc.attempt_reserve > 0):
                        failovers.append({"stage": stage.stage_id, "skipped_route": route.route_id, "reason": "missing_budget"})
                        continue
                    reserve_amt = acc.attempt_reserve
                    reservation = self.state_db.reserve_budget(
                        account_id=acc.account_id,
                        task_id=task_id,
                        stage_id=stage.stage_id,
                        reserve_amount=reserve_amt,
                        daily_budget=acc.daily_budget,
                        currency=acc.currency,
                    )
                    if reservation is None:
                        failovers.append(
                            {"stage": stage.stage_id, "skipped_route": route.route_id, "reason": "daily_budget_exhausted"}
                        )
                        continue

                try:
                    now = time.monotonic()
                    timeout = clock.setdefault("end", now + limit) - now
                    if timeout <= 0:
                        if reservation:
                            self.state_db.release_budget(reservation.reservation_id)
                        return False, None, None, "stage_deadline"
                    original = primary or ranked[0].route
                    original_acc = self.config.accounts.get(original.account_id)
                    start_detail: dict[str, Any] = {
                        "title": stage.title,
                        "account_id": route.account_id,
                        "route_id": route.route_id,
                        "model": route.model,
                        "score": candidate.score,
                        "channel": (acc.display_name if acc else None) or route.harness,
                        "quota_pool_id": route.effective_quota_pool_id,
                        "quota_tier": route.quota_tier.value,
                        "timeout_seconds": timeout,
                        "original_model": original.model,
                        "original_channel": (original_acc.display_name if original_acc else None) or original.harness,
                        "reason": next((f["reason"] for f in reversed(failovers)
                                        if f["stage"] == stage.stage_id), reason),
                        "cost_mode": route.cost_mode.value,
                        "priority": (stage.confirmed_route_ids.index(route.route_id)
                                     if stage.confirmed_route_ids is not None else idx),
                    }
                    if extra_start_detail:
                        start_detail.update(extra_start_detail)
                    self._emit_event(
                        task_id=task_id,
                        stage_id=stage.stage_id,
                        event_type="stage_started",
                        user_message=humanize_stage_start(stage.stage_id, stage.role_type, route.model, route.family),
                        tech_detail=start_detail,
                    )
                    extra_env = self._build_env_for_account(route.account_id)
                    is_pure_synthesis = bool(stage.collect_from_group) and stage.write_mode == "read_only"
                    exec_cwd = sandbox.sandbox_path
                    if is_pure_synthesis:
                        exec_cwd = ensure_secure_dir(self.runs_dir / task_id / "_synthesis_cwd")
                    elif brief_council:
                        exec_cwd = ensure_secure_dir(self.runs_dir / task_id / f"_{stage.stage_id}_cwd")
                    req = HarnessRequest(
                        council_goal=council_goal,
                        brief_council=brief_council,
                        task_id=task_id,
                        stage_id=stage.stage_id,
                        route=route,
                        prompt=prompt + (
                            f"\n{repair_hint or '上次输出无效。仅提交完整报告，严格逐行遵守所有必填字段，不要报告进度。'}"
                            if candidate is repairing else ""
                        ),
                        cwd=exec_cwd,
                        write_mode=stage.write_mode,
                        extra_env=extra_env,
                        pure_reasoning=is_pure_synthesis,
                        timeout_seconds=timeout,
                    )
                except Exception:
                    if reservation is not None:
                        self.state_db.release_budget(reservation.reservation_id)
                    raise
                if route.cost_mode == CostMode.SUBSCRIPTION_QUOTA:
                    self._refresh_cached_quota()
                    eligible, reason = self.selector._is_eligible(route)
                    if not eligible:
                        failovers.append({"stage": stage.stage_id, "skipped_route": route.route_id, "reason": reason})
                        continue
                try:
                    if council_goal and route.harness == "grok" and stage.write_mode == "read_only":
                        from ..harnesses.generic_cli import council_web_tools
                        _, policy = council_web_tools(council_goal, brief=brief_council)
                        notice = {"none": "仅根据常识回答，不读取项目或搜索", "local": "仅使用本地只读资料", "search": "未预授权原文抓取，使用公开搜索与本地资料，标明证据缺口",
                                  "scoped": "仅开放预授权目标页面的抓取"}[policy]
                        self._emit_event(task_id=task_id, stage_id=stage.stage_id, event_type="tool_preflight",
                                         user_message=f"{stage.stage_id} 工具预检完成，{notice}。",
                                         tech_detail={"web_policy": policy, "route_id": route.route_id})
                    resp = adapter.invoke(req)
                except OSError as exc:
                    resp = HarnessResponse(
                        exit_code=126,
                        stdout="",
                        stderr=f"binary launch failed: {exc}",
                        requested_model=route.model,
                    )
                except Exception:
                    if reservation is not None:
                        # Unknown billing outcome. Keep the conservative charge.
                        self.state_db.settle_budget(reservation.reservation_id, reservation.reserved_amount)
                    raise

                # Settle before classification or diagnostics, even on timeout or failover.
                if reservation is not None:
                    actual = resp.actual_cost if resp.actual_cost is not None else reservation.reserved_amount
                    self.state_db.settle_budget(reservation.reservation_id, actual)
                notice = "本次调用已返回，正在检查结果。"
                if "web_fetch:not_allowed" in resp.web_events:
                    notice = "网页抓取未获准，停止该操作。"
                elif "web_fetch:unsuccessful" in resp.web_events and "web_fetch:success" not in resp.web_events:
                    notice = "网页抓取失败，本席未取得原文，汇总时需注明证据缺口。"
                    if resp.exit_code == 0 and (resp.stdout or "").strip():
                        resp = replace(resp, stdout=resp.stdout + "\n\n[HarnessGrid] web_fetch 未成功，不能据此认定已核实原文。")
                self._emit_event(task_id=task_id, stage_id=stage.stage_id, event_type="attempt_finished",
                                 user_message=notice,
                                 tech_detail={"duration_ms": resp.duration_ms, "exit_code": resp.exit_code,
                                              "web_events": list(resp.web_events),
                                              "route_id": route.route_id})
                if resp.exit_code == 65 and resp.stderr in {
                    "permission_cancelled", "permission_denied", "turn_cancelled",
                    "grok_events_unreadable", "grok_incomplete_turn", "grok_invalid_result"
                }:
                    code = resp.stderr
                    self._record_stage_error(self.runs_dir / task_id, stage_id=stage.stage_id,
                                             route_id=route.route_id, exit_code=65, error_code=code,
                                             stderr=code, stdout="")
                    if (code in {"grok_invalid_result", "grok_incomplete_turn"}
                            and route.harness == "grok" and stage.write_mode == "read_only"
                            and (stage.parallel_group or stage.collect_from_group)
                            and confirmed_set and route.cost_mode == CostMode.SUBSCRIPTION_QUOTA):
                        others = [item for item in ranked[idx + 1:]
                                  if item.route.route_id in confirmed_set
                                  and item.route.harness != route.harness
                                  and item.route.cost_mode == CostMode.SUBSCRIPTION_QUOTA
                                  and self.selector._is_eligible(item.route)[0]]
                        if others and failover_hops < MAX_STAGE_FAILOVERS:
                            ranked[idx + 1:] = others
                            nxt = others[0].route
                            entry = dict(stage=stage.stage_id, skipped_route=route.route_id,
                                         next_route=nxt.route_id, reason=code)
                            failovers.append(entry)
                            self.state_db.update_decision_record_execution(task_id=task_id, runtime_failover=entry)
                            self._emit_event(task_id=task_id, stage_id=stage.stage_id, event_type="route_failover",
                                             user_message=f"{stage.stage_id} Grok 未返回有效终态（{code}），切换到已确认的 {nxt.harness} / {nxt.model}。",
                                             tech_detail={**entry, "code": code})
                            continue
                    self._emit_event(task_id=task_id, stage_id=stage.stage_id, event_type="stage_failed",
                                     user_message=f"{stage.stage_id} 未正常结束（{code}），保留已完成报告，未重放受阻操作。",
                                     tech_detail={"code": code, "route_id": route.route_id})
                    return False, resp, candidate, code
                # Only retry unavailable reviewers. A negative review must never be shopped around.
                if stage.role_type == "verifier":
                    output = resp.stdout or ""
                    denied = re.search(r"""required the ["']read_file["'] permission that headless mode cannot prompt for""",
                                       resp.stderr or "", re.I)
                    verdicts = re.findall(r"(?m)^[ \t]*VERDICT:[ \t]*(PASS|FAIL)[ \t]*\r?$", output.upper())
                    if "FAIL" in verdicts:
                        stages_dir = ensure_secure_dir(self.runs_dir / task_id / "stages")
                        atomic_write_text(stages_dir / f"{stage.stage_id}.rejected.md", sanitize_text(output.strip()) + "\n")
                        self.state_db.record_route_outcome(route.route_id, outcome="repair_needed", duration_ms=resp.duration_ms)
                        return False, resp, candidate, "reviewer_rejected"
                    missing_final = resp.exit_code == 65 and resp.stderr == "missing_final_message"
                    if denied or missing_final or (resp.exit_code == 0 and not verdicts):
                        resp = replace(resp, exit_code=65, stderr="verifier_read_denied" if denied else "missing_verdict")
                if (resp.exit_code == 0 and not (resp.stdout or "").strip()
                        and stage.write_mode != "sandbox_write" and stage.role_type != "verifier") and not (
                        stage.parallel_group or stage.collect_from_group):
                    resp = replace(resp, exit_code=65, stderr="empty_cli_output")
                if resp.exit_code == 0:
                    if stage.parallel_group or stage.collect_from_group:
                        valid_review, invalid_code = validate_parallel_review(
                            resp.stdout or "",
                            goal=council_goal,
                            cwd=exec_cwd,
                            is_adjudicator=bool(stage.collect_from_group),
                        )
                        invalid_reasons: list[str] = []
                        next_repair_hint = ""
                        if not valid_review and invalid_code == "incomplete_review":
                            existing_refs = _extract_existing_referenced_files(council_goal, exec_cwd)
                            ref_list = "、".join(existing_refs[:5]) if existing_refs else "当前工作区中的指定文件"
                            next_repair_hint = (
                                f"上次输出未读取指定材料或声明评审未完成。当前工作区中以下本地文件可直接只读访问：{ref_list}。"
                                "请立即使用允许的只读工具读取上述指定文件，基于核实后的真实数据和证据提交完整独立报告，不要提交未完成框架。"
                            )
                        if valid_review and adjudication_seats is not None:
                            from .adjudication import format_adjudication_repair_hint, parse_adjudication_decision
                            decision = parse_adjudication_decision(resp.stdout or "", available_seats=adjudication_seats)
                            if not decision["valid_response"]:
                                valid_review, invalid_code = False, "invalid_adjudication"
                                invalid_reasons = list(decision.get("invalid_reasons") or [])
                                next_repair_hint = format_adjudication_repair_hint(decision)
                        if stage.parallel_group == "custom_parallel":
                            valid_review = bool((resp.stdout or "").strip())
                        if not valid_review:
                            code = invalid_code or "empty_review"
                            self.state_db.record_route_outcome(
                                route.route_id, outcome="repair_needed", duration_ms=resp.duration_ms
                            )
                            invalid_detail: dict[str, Any] = {"route_id": route.route_id, "code": code}
                            if invalid_reasons:
                                invalid_detail["invalid_reasons"] = invalid_reasons
                            if (resp.stdout or "").strip():
                                stages_dir = ensure_secure_dir(self.runs_dir / task_id / "stages")
                                rejected = sanitize_text(resp.stdout.strip()) + "\n"
                                if code == "invalid_adjudication":
                                    # Keep distinct attempts out of the deliverable manifest.
                                    digest = sha256_bytes(rejected.encode())[:16]
                                    snapshot = f"{stage.stage_id}.invalid.{digest}.md"
                                    atomic_write_text(stages_dir / snapshot, rejected)
                                    invalid_detail["invalid_artifact"] = f"stages/{snapshot}"
                                atomic_write_text(stages_dir / f"{stage.stage_id}.invalid.md", rejected)
                            self._emit_event(
                                task_id=task_id,
                                stage_id=stage.stage_id,
                                event_type="stage_invalid_report",
                                user_message=humanize_invalid_review(stage.stage_id, code, invalid_reasons=invalid_reasons),
                                tech_detail=invalid_detail,
                            )
                            diag_stderr = resp.stderr or ""
                            if invalid_reasons:
                                reasons_line = f"invalid_reasons={','.join(invalid_reasons)}"
                                diag_stderr = f"{reasons_line}\n{diag_stderr}".strip()
                            self._record_stage_error(self.runs_dir / task_id, stage_id=stage.stage_id,
                                                     route_id=route.route_id, exit_code=resp.exit_code,
                                                     error_code=code, stderr=diag_stderr, stdout=resp.stdout)
                            if stage.write_mode == "read_only" and stage.parallel_group != "custom_parallel":
                                if (repairing is None and route.cost_mode == CostMode.SUBSCRIPTION_QUOTA
                                        and stage.confirmed_route_ids and code != "pending_roster_review"):
                                    repairing = candidate
                                    repair_hint = next_repair_hint
                                    ranked.insert(idx + 1, candidate)
                                    self._emit_event(task_id=task_id, stage_id=stage.stage_id,
                                        event_type="repair_triggered",
                                        user_message=("正在请原裁决席按校验提示补交一次，已完成的报告将保留。"
                                                      if code == "invalid_adjudication" else "报告不完整，请原席补交一次。"),
                                        tech_detail=invalid_detail)
                                    continue
                                if idx + 1 < len(ranked) and stage.confirmed_route_ids:
                                    nxt = ranked[idx + 1].route.route_id
                                    if nxt in stage.confirmed_route_ids and ranked[idx + 1].route.cost_mode == CostMode.SUBSCRIPTION_QUOTA:
                                        entry = dict(stage=stage.stage_id, skipped_route=route.route_id,
                                                     next_route=nxt, reason=code)
                                        failovers.append(entry)
                                        self.state_db.update_decision_record_execution(task_id=task_id, runtime_failover=entry)
                                        self._emit_event(task_id=task_id, stage_id=stage.stage_id,
                                            event_type="route_failover", user_message=f"{stage.stage_id} 报告无效（{code}），转已确认替补 {ranked[idx + 1].route.model}。",
                                            tech_detail={**entry, "code": code})
                                        continue
                            return False, resp, candidate, code
                    self.state_db.record_route_outcome(route.route_id, outcome="success", duration_ms=resp.duration_ms)
                    routes_used.append(
                        {
                            "stage": stage.stage_id,
                            "route": route.route_id,
                            "family": route.family,
                            "requested_model": resp.requested_model,
                            "observed_model": resp.observed_model,
                            "evidence": resp.evidence_level,
                            **({"same_family_analysts": [
                                item["stage"] for item in routes_used
                                if item.get("stage", "").startswith("analyst_") and item.get("family") == route.family
                            ]} if stage.stage_id == "decision" else {}),
                            "single_family_fallback": candidate.single_family_fallback or (
                                stage.role_type == "verifier" and route.family in stage.exclude_families
                            ),
                        }
                    )
                    self._emit_event(
                        task_id=task_id,
                        stage_id=stage.stage_id,
                        event_type="stage_completed",
                        user_message=humanize_stage_completed(stage.stage_id, route.model, route.family, resp.duration_ms),
                        tech_detail={
                            "route_id": route.route_id,
                            "duration_ms": resp.duration_ms,
                            "observed_model": resp.observed_model,
                        },
                    )
                    return True, resp, candidate, None

                if resp.exit_code == 124:
                    self._emit_event(
                        task_id=task_id, stage_id=stage.stage_id, event_type="stage_timeout",
                        user_message=f"{stage.title or stage.stage_id} 执行超时（上限 {timeout} 秒），请检查阶段产出。",
                        tech_detail={"code": "stage_timeout", "timeout_seconds": timeout,
                                     "duration_ms": resp.duration_ms, "route_id": route.route_id},
                    )
                classified = classify_failure(
                    exit_code=resp.exit_code,
                    stdout=resp.stdout,
                    stderr=resp.stderr,
                    timed_out=(resp.exit_code == 124),
                )
                self._record_stage_error(
                    self.runs_dir / task_id,
                    stage_id=stage.stage_id,
                    route_id=route.route_id,
                    exit_code=resp.exit_code,
                    error_code="stage_timeout" if resp.exit_code == 124 else classified.code,
                    stderr=resp.stderr or "",
                    stdout=resp.stdout or "",
                )

                remaining = ranked[idx + 1:]
                if stage.confirmed_route_ids is not None:
                    remaining = [item for item in remaining if self.selector._is_eligible(item.route)[0]]
                next_id = remaining[0].route.route_id if remaining else None

                can_failover = classified.bucket == FailureBucket.FAILOVER_ROUTE or (
                    classified.code == "stage_execution_failed" and next_id is not None
                ) or (
                    classified.code == "empty_cli_output" and not writer
                    and next_id is not None and next_id in (stage.confirmed_route_ids or ())
                )
                if can_failover or classified.code in ("missing_final_message", "empty_cli_output"):
                    if writer:
                        partial_art = writer.capture_and_verify(sandbox)
                        if partial_art.patch_sha256 != before:
                            run_dir = self.runs_dir / task_id
                            cp = self._load_checkpoint(run_dir)
                            cp["partial_side_effect"] = {
                                "stage_id": stage.stage_id,
                                "route_id": route.route_id,
                                "patch_sha256": partial_art.patch_sha256,
                                "files_changed": list(partial_art.files_changed),
                                "recorded_at": now_utc_iso(),
                                "reason": "stage_timeout" if resp.exit_code == 124 else classified.code,
                            }
                            self._save_checkpoint(run_dir, cp)
                            self._emit_event(
                                task_id=task_id, stage_id=stage.stage_id, event_type="task_failed_closed",
                                user_message=(f"执行达到 {limit} 秒上限，已保留部分改动（{len(partial_art.files_changed)} 个文件）。请检查后从本环节继续，严禁自动从头重跑。"
                                              if resp.exit_code == 124 else
                                              f"Work stopped after a partial edit ({len(partial_art.files_changed)} file(s) changed). Review the workspace before resuming."),
                                tech_detail={
                                    "code": "partial_write",
                                    "route_id": route.route_id,
                                    "patch_sha256": partial_art.patch_sha256,
                                    "files_changed": list(partial_art.files_changed)[:30],
                                },
                            )
                            return False, resp, candidate, "partial_write"
                # A local tool permission or malformed review is not an account quota problem.
                if classified.code in ("verifier_read_denied", "missing_verdict"):
                    self.state_db.record_route_outcome(route.route_id, outcome="repair_needed", duration_ms=resp.duration_ms)
                    fo_entry = {"stage": stage.stage_id, "skipped_route": route.route_id, "next_route": next_id, "reason": classified.code}
                    failovers.append(fo_entry)
                    self.state_db.update_decision_record_execution(task_id=task_id, runtime_failover=fo_entry)
                    why = "验证工具无法在无交互模式读取文件" if classified.code == "verifier_read_denied" else "验证模型未返回明确结论"
                    self._emit_event(task_id=task_id, stage_id=stage.stage_id,
                                     event_type="route_failover" if next_id else "stage_failed",
                                     user_message=why + ("，将尝试已确认的替补。" if next_id else "，请检查验证配置后恢复。"),
                                     tech_detail={"skipped_route": route.route_id, "next_route": next_id, "code": classified.code})
                    if next_id:
                        continue
                    return False, resp, candidate, classified.code
                if can_failover:
                    if classified.bucket == FailureBucket.FAILOVER_ROUTE:
                        self._record_cooldown(route, classified)
                        next_id = next((item.route.route_id for item in remaining
                                        if self.selector._is_eligible(item.route)[0]), None)
                        self.state_db.record_route_outcome(route.route_id, outcome="rate_limit", duration_ms=resp.duration_ms)
                    else:
                        self.state_db.record_route_outcome(route.route_id, outcome="repair_needed", duration_ms=resp.duration_ms)
                    fo_entry = {"stage": stage.stage_id, "skipped_route": route.route_id, "next_route": next_id, "reason": classified.code}
                    failovers.append(fo_entry)
                    self.state_db.update_decision_record_execution(task_id=task_id, runtime_failover=fo_entry)
                    self._emit_event(
                        task_id=task_id,
                        stage_id=stage.stage_id,
                        event_type="route_failover",
                        user_message=humanize_failover(route.route_id, next_id, classified),
                        tech_detail={"skipped_route": route.route_id, "next_route": next_id, "code": classified.code},
                    )
                    continue

                # Non-failover failure (REPAIR_STAGE or FAIL_CLOSED): settle budget, log diagnostics, and stop!
                self.state_db.record_route_outcome(route.route_id, outcome="repair_needed", duration_ms=resp.duration_ms)
                stderr_excerpt = sanitize_text((resp.stderr or resp.stdout or "").strip())[:400]
                self._emit_event(
                    task_id=task_id,
                    stage_id=stage.stage_id,
                    event_type="stage_failed",
                    user_message=humanize_stage_failed(
                        stage.stage_id, route.model, route.family, classified.code, stderr_excerpt
                    ),
                    tech_detail={
                        "route_id": route.route_id,
                        "exit_code": resp.exit_code,
                        "code": classified.code,
                        "stderr_excerpt": stderr_excerpt,
                    },
                )
                return False, resp, candidate, classified.code
            finally:
                self.state_db.release_pool_lease(pool_lease.lease_id)

        return False, None, None, "all_routes_exhausted"

    @guarded
    def run_task(
        self,
        *,
        goal: str,
        workspace_path: str | Path,
        playbook_id: str = "code_strict",
        design_context: str | None = None,
        task_tags: Sequence[str] = (),
        strategy_override: str | None = None,
        check_command: Sequence[str] | None = None,
        pinned_routes: Mapping[str, str] | None = None,
        confirmed_routes: Mapping[str, Sequence[str]] | None = None,
        workflow: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        stop_after_stage: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        playbook = build_effective_playbook(playbook_id, **(workflow or {}))
        if pinned_routes is None and confirmed_routes is None:
            pinned_routes = requested_council_pins(playbook_id, goal)
        source_path = Path(workspace_path).resolve()
        driver = self._select_driver(playbook, source_path)
        if workflow and playbook.default_workspace_driver == "read_only_ref":
            driver = ReadOnlyWorkspaceDriver(self.runs_dir)
        if workflow and isinstance(driver, ReadOnlyWorkspaceDriver) and any(
                s.write_mode == "sandbox_write" for s in playbook.stages):
            raise ValueError("Writing requires an isolated workspace")

        task_id = task_id or f"tsk_{uuid.uuid4().hex[:10]}"
        idem_key = idempotency_key or f"idem_{uuid.uuid4().hex[:12]}"
        frozen_design_sha = sha256_json({"design_context": design_context}) if design_context else None

        plan_payload = {
            "schema_version": "1.0",
            "task_id": task_id,
            "goal": goal,
            "playbook_id": playbook.playbook_id,
            "workspace_path": str(source_path),
            "task_tags": list(task_tags),
            "frozen_design_sha256": frozen_design_sha,
            "check_command": list(check_command) if check_command else None,
            "pinned_routes": dict(pinned_routes or {}),
            **({"confirmed_routes": {stage: list(routes) for stage, routes in confirmed_routes.items()}}
               if confirmed_routes is not None else {}),
            "strategy_override": strategy_override,
            "stages": [s.stage_id for s in playbook.stages],
            **({"workflow": workflow} if workflow else {}),
        }
        plan_sha = sha256_json(plan_payload)

        task_row = self.state_db.create_task(
            task_id=task_id,
            idempotency_key=idem_key,
            title=goal[:80],
            goal=goal,
            playbook_id=playbook.playbook_id,
            workspace_driver=driver.driver_name,
            source_path=str(source_path),
            plan_sha256=plan_sha,
            status="running",
        )
        task_id = str(task_row["task_id"])
        if task_id != plan_payload["task_id"]:
            return {"task_id": task_id, "status": task_row["status"], "replayed": True}
        run_dir = ensure_secure_dir(self.runs_dir / task_id)
        atomic_write_json(run_dir / "plan.json", plan_payload)

        if design_context:
            atomic_write_json(run_dir / "frozen_design.json", {"sha256": frozen_design_sha, "content": design_context})

        try:
            sandbox = driver.prepare(task_id, source_path)
        except WorkspaceViolationError as exc:
            failure = classify_failure(exit_code=1, security_violation=exc.code)
            self.state_db.update_task(task_id, status="failed")
            self.state_db.append_event(
                task_id=task_id,
                event_type="task_failed_closed",
                user_message=humanize_failure(failure),
                tech_detail={"code": exc.code, "error": sanitize_text(str(exc))},
            )
            return {"task_id": task_id, "status": "failed", "error_code": exc.code}

        self.state_db.update_task(
            task_id,
            status="running",
            sandbox_path=str(sandbox.sandbox_path),
            branch_name=sandbox.branch_name,
            base_snapshot_ref=sandbox.base_snapshot_ref,
        )
        return self._execute_from_checkpoint(
            task_id=task_id,
            playbook=playbook,
            plan_payload=plan_payload,
            plan_sha=plan_sha,
            driver=driver,
            sandbox=sandbox,
            stop_after_stage=stop_after_stage,
        )

    def _invalid_resume(self, task_id: str, code: str) -> dict[str, Any]:
        message = ("断点损坏或缺失，请先恢复已保存的进度，避免重复执行。"
                   if code == "invalid_resume_checkpoint" else "执行计划或工作区不完整，请核对后重新准备。")
        self._emit_event(task_id=task_id, event_type="task_failed_closed",
                         user_message=message, tech_detail={"code": code})
        self.state_db.update_task(task_id, status="failed")
        return dict(task_id=task_id, status="failed", error_code=code)

    @guarded
    def resume_task(self, task_id: str, *, stop_after_stage: str | None = None) -> dict[str, Any]:
        task_row = self.state_db.get_task(task_id)
        if not task_row:
            return dict(task_id=task_id, status="failed", error_code="task_not_found")
        run_dir = self.runs_dir / task_id
        try:
            plan_payload = json.loads((run_dir / "plan.json").read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return self._invalid_resume(task_id, "invalid_resume_plan")
        if (not isinstance(plan_payload, dict) or not plan_payload.get("playbook_id")
                or sha256_json(plan_payload) != task_row["plan_sha256"] or not task_row.get("sandbox_path")
                or not Path(task_row["sandbox_path"]).is_dir()):
            return self._invalid_resume(task_id, "invalid_resume_plan")
        events = self.state_db.list_events(task_id)
        try:
            cp = self._load_checkpoint(run_dir)
        except (OSError, ValueError):
            return self._invalid_resume(task_id, "invalid_resume_checkpoint")
        if not (run_dir / "checkpoint.json").is_file() and any(e["event_type"] == "stage_completed" for e in events):
            return self._invalid_resume(task_id, "invalid_resume_checkpoint")
        playbook = build_effective_playbook(plan_payload["playbook_id"], **plan_payload.get("workflow", {}))
        driver = self._driver_for_task(task_row)
        sandbox = self._sandbox_from_task(task_row)
        last = next((e for e in reversed(events) if e.get("stage_id")), {})
        partial_meta = cp.get("partial_side_effect") if isinstance(cp, Mapping) else None
        partial = (
            partial_meta.get("stage_id")
            if isinstance(partial_meta, Mapping) and partial_meta.get("stage_id")
            else (last.get("stage_id") if (last.get("tech_detail") or {}).get("code") == "partial_write" else None)
        )
        if not (partial and isinstance(partial_meta, Mapping)):
            self._emit_event(task_id=task_id, event_type="worker_resumed",
                             user_message="正在从上次保存的进度恢复。", tech_detail={"from": task_row["status"]})
        else:
            self._emit_event(
                task_id=task_id,
                stage_id=str(partial),
                event_type="worker_resumed",
                user_message=f"已核对断点变更（{len(partial_meta.get('files_changed') or ())} 个文件），从 {partial} 安全续接。",
                tech_detail={
                    "code": "partial_checkpoint_resumed",
                    "patch_sha256": partial_meta.get("patch_sha256"),
                    "files_changed": list(partial_meta.get("files_changed") or ())[:20],
                },
            )
        self._refresh_cached_quota(waiting=task_row["status"] == "waiting_quota")
        self.state_db.update_task(task_id, status="running")
        return self._execute_from_checkpoint(
            partial_stage=partial,
            task_id=task_id,
            playbook=playbook,
            plan_payload=plan_payload,
            plan_sha=str(task_row["plan_sha256"]),
            driver=driver,
            sandbox=sandbox,
            stop_after_stage=stop_after_stage,
        )

    def resume_due_tasks(self) -> list[dict[str, Any]]:
        due = self.state_db.list_due_waiting_tasks()
        return [self.resume_task(str(row["task_id"])) for row in due]

    def _execute_from_checkpoint(self, *, task_id: str, **kwargs: Any) -> dict[str, Any]:
        try:
            return self._execute_stages(task_id=task_id, **kwargs)
        except Exception as exc:
            # Detached and threaded workers must not leave a perpetual running card.
            self.state_db.update_task(task_id, status="failed")
            self._emit_event(task_id=task_id, event_type="task_failed_closed",
                             user_message="任务异常中断，已保留工作区。请检查后继续。",
                             tech_detail={"code": "worker_error", "type": type(exc).__name__})
            raise

    def _execute_stages(
        self,
        *,
        task_id: str,
        partial_stage: str | None = None,
        playbook: PlaybookSpec,
        plan_payload: Mapping[str, Any],
        plan_sha: str,
        driver: WorkspaceDriver,
        sandbox: SandboxInfo,
        stop_after_stage: str | None = None,
    ) -> dict[str, Any]:
        run_dir = self.runs_dir / task_id
        checkpoint = self._load_checkpoint(run_dir)
        completed: list[str] = list(checkpoint["completed_stages"])
        hashes = checkpoint.get("stage_hashes", {})
        for stage_id in completed:
            if stage_id not in hashes:
                continue
            saved = run_dir / "stages" / f"{stage_id}.md"
            if not saved.is_file() or sha256_bytes(saved.read_bytes()) != hashes[stage_id]:
                self._emit_event(task_id=task_id, stage_id=stage_id, event_type="task_failed_closed",
                                 user_message="已保存的阶段结果缺失或已更改，请核对文件后恢复。",
                                 tech_detail={"code": "invalid_stage_artifact"})
                self.state_db.update_task(task_id, status="failed")
                return dict(task_id=task_id, status="failed", error_code="invalid_stage_artifact")
        stage_outputs: dict[str, str] = dict(checkpoint["stage_outputs"])
        group_outputs: dict[str, dict[str, dict[str, Any]]] = dict(checkpoint.get("group_outputs") or {})
        group_absent: dict[str, list[dict[str, Any]]] = dict(checkpoint.get("group_absent") or {})
        impl_families: list[str] = list(checkpoint["implementer_families"])
        routes_used: list[dict[str, Any]] = list(checkpoint["routes_used"])
        failovers: list[dict[str, Any]] = list(checkpoint["failovers"])
        used_accounts: list[str] = []
        for ru in routes_used:
            r_id = str(ru.get("route") or "")
            parts = r_id.split(":")
            if len(parts) >= 4 and parts[2] and parts[2] not in used_accounts:
                used_accounts.append(parts[2])

        check_cmd = tuple(plan_payload["check_command"]) if plan_payload.get("check_command") else None
        if playbook.playbook_id == "code_strict" and (not check_cmd or not check_cmd[0].strip()):
            self.state_db.update_task(task_id, status="failed")
            self._emit_event(task_id=task_id, event_type="task_failed_closed",
                             user_message="Provide a verification command (--check or check_command) before running.",
                             tech_detail={"code": "check_command_required"})
            return {"task_id": task_id, "status": "failed", "error_code": "check_command_required"}
        pinned_routes: Mapping[str, str] = plan_payload.get("pinned_routes") or {}
        confirmed_routes: Mapping[str, Sequence[str]] = plan_payload.get("confirmed_routes") or {}
        strategy_override: str | None = plan_payload.get("strategy_override")
        has_frozen_design = bool(plan_payload.get("frozen_design_sha256"))
        last_artifact = None

        # Announce upfront collaboration roster (parallel vs synthesis/serial assignments)
        council_runtime_meta: dict[str, Any] = {}
        roster = self._build_execution_roster(
            playbook,
            pinned_routes=pinned_routes,
            strategy_override=strategy_override,
            has_frozen_design=has_frozen_design,
            confirmed_routes=confirmed_routes or None,
            goal=str(plan_payload.get("goal") or ""),
            council_meta_out=council_runtime_meta,
        )
        analysis = council_runtime_meta.get("task_analysis")
        brief_council = (playbook.playbook_id == "council_decision" and brief_comparison(plan_payload["goal"])
                         and (analysis is None or analysis.final_level == "L1"))
        roster_by_stage = {str(r["stage_id"]): r for r in roster}
        self._emit_event(
            task_id=task_id,
            event_type="execution_plan_announced",
            user_message=humanize_execution_plan(playbook.playbook_id, playbook.title, roster),
            tech_detail={"playbook_id": playbook.playbook_id, "roster": roster},
        )

        # Group consecutive stages sharing the same parallel_group into fan-out batches
        from .planner import preferred_tier_for_task, task_complexity
        complexity = task_complexity(str(plan_payload.get("goal") or ""))
        strategy = strategy_override or self.config.routing.strategy
        batches: list[tuple[str | None, list[StageRequirement]]] = []
        for st in playbook.stages:
            st = replace(st, preferred_tier=preferred_tier_for_task(st, complexity, strategy))
            if st.parallel_group and batches and batches[-1][0] == st.parallel_group:
                batches[-1][1].append(st)
            else:
                batches.append((st.parallel_group, [st]))

        for group_name, batch in batches:
            if group_name is not None:
                # Safety invariant: parallel fan-out is strictly read-only (single-writer guarantee)
                if any(s.write_mode != "read_only" for s in batch):
                    failure = classify_failure(exit_code=1, security_violation="parallel_write_forbidden")
                    self.state_db.update_task(task_id, status="failed")
                    self.state_db.append_event(
                        task_id=task_id,
                        event_type="task_failed_closed",
                        user_message=humanize_failure(failure),
                        tech_detail={"code": "parallel_write_forbidden", "parallel_group": group_name},
                    )
                    return {"task_id": task_id, "status": "failed", "error_code": "parallel_write_forbidden"}

                active_batch: list[StageRequirement] = []
                for s in batch:
                    s_pin = pinned_routes.get(s.stage_id)
                    cfg_chain = self.config.routing.council_chains.get(s.stage_id, ())
                    is_opt_skip = s.stage_id in OPTIONAL_SKIPPABLE_ANALYSTS and (
                        s_pin == SKIP_ROUTE_SENTINEL
                        or (s_pin is None and cfg_chain == (SKIP_ROUTE_SENTINEL,))
                    )
                    if is_opt_skip:
                        if s.stage_id not in completed:
                            completed.append(s.stage_id)
                        continue
                    active_batch.append(s)

                if playbook.playbook_id == "council_decision":
                    bucket = group_outputs.setdefault(group_name, {})
                    for seat in active_batch:
                        sid = seat.stage_id
                        if sid not in completed:
                            continue
                        info = bucket.get(sid, {})
                        report = info.get("content") or ""
                        if sha256_bytes(report.encode()) != info.get("sha256"):
                            path = run_dir / "council" / f"{sid}.md"
                            report = path.read_text(encoding="utf-8").removesuffix("\n") if path.is_file() else ""
                        if info and sha256_bytes(report.encode()) != info.get("sha256"):
                            self.state_db.update_task(task_id, status="failed")
                            self._emit_event(task_id=task_id, stage_id=sid, event_type="task_failed_closed",
                                             user_message="席位报告校验值不匹配，恢复已停止。",
                                             tech_detail={"code": "incomplete_report"})
                            return dict(task_id=task_id, status="failed", error_code="incomplete_report")
                        if validate_parallel_review(
                            report,
                            goal=plan_payload["goal"],
                            cwd=sandbox.sandbox_path,
                        )[0]:
                            continue
                        for key in (sid, "decision"):
                            if key in completed:
                                completed.remove(key)
                            stage_outputs.pop(key, None)
                            hashes.pop(key, None)
                        bucket.pop(sid, None)
                        self._emit_event(task_id=task_id, stage_id=sid, event_type="stage_invalid_report",
                                         user_message=f"{sid} 断点报告无效，仅重做缺失席位和裁决。",
                                         tech_detail={"code": "invalid_checkpoint_review"})
                pending_batch = [s for s in active_batch if s.stage_id not in completed]
                if not pending_batch:
                    continue

                # Pre-assign distinct families across unpinned analysts so A/B/C stay genuinely diverse
                assigned_families: list[str] = []
                prepared_stages: list[StageRequirement] = []
                assigned_labels: list[str] = []
                all_db_routes = {r.route_id: r for r in self.state_db.list_routes(only_usable=True)}
                for s in pending_batch:
                    pin = pinned_routes.get(s.stage_id)
                    c_ids: tuple[str, ...] | None = (
                        tuple(confirmed_routes[s.stage_id]) if s.stage_id in confirmed_routes else None
                    )
                    if (
                        c_ids is None
                        and not pin
                        and playbook.playbook_id == "council_decision"
                        and self.config.routing.council_roster_policy == "adjudicator_first"
                    ):
                        r_row = roster_by_stage.get(s.stage_id) or {}
                        prim_id = r_row.get("route_id")
                        if prim_id and prim_id in all_db_routes:
                            prim_cost = all_db_routes[prim_id].cost_mode
                            auto_chain = [
                                rid
                                for rid in [prim_id, *(r_row.get("fallback_route_ids") or ())]
                                if rid in all_db_routes and all_db_routes[rid].cost_mode == prim_cost
                            ]
                            if auto_chain:
                                c_ids = tuple(auto_chain)
                    ex_fams = tuple(assigned_families) if (s.diversify_within_group and not pin) else ()
                    avoid_accs = tuple(used_accounts) if not pin else ()
                    st_cfg = replace(
                        s,
                        exclude_families=ex_fams,
                        avoid_accounts=avoid_accs,
                        pinned_route_id=pin,
                        confirmed_route_ids=c_ids,
                    )
                    preview = self.selector.rank_routes(st_cfg, strategy_override=strategy_override)
                    if preview:
                        fam = preview[0].route.family
                        if fam not in assigned_families:
                            assigned_families.append(fam)
                        acc_id = preview[0].route.account_id
                        if acc_id and acc_id not in used_accounts:
                            used_accounts.append(acc_id)
                        assigned_labels.append(
                            f"{s.stage_id}={preview[0].route.model} ({preview[0].route.harness})"
                        )
                    else:
                        assigned_labels.append(f"{s.stage_id}=unavailable")
                    prepared_stages.append(st_cfg)

                self._emit_event(
                    task_id=task_id,
                    event_type="council_fanout_started",
                    user_message=humanize_council_fanout(len(prepared_stages), assigned_labels),
                    tech_detail={
                        "parallel_group": group_name,
                        "stages": [s.stage_id for s in prepared_stages],
                        "assignments": assigned_labels,
                    },
                )

                def _run_analyst(st_req: StageRequirement) -> tuple[StageRequirement, bool, Any, RankedRoute | None, str | None, list[dict[str, Any]], list[dict[str, Any]]]:
                    local_routes: list[dict[str, Any]] = []
                    local_failovers: list[dict[str, Any]] = []
                    prompt_text = (
                        f"{council_prompt_goal(plan_payload['goal'])}\n"
                        f"Your seat is {st_req.stage_id} ({st_req.stage_id.removeprefix('analyst_').upper()}). "
                        "Independently answer the entire question using the same scope, materials and criteria "
                        "as every other analyst. Do not divide the work unless the user explicitly assigns "
                        "different subquestions to seats; in that case follow your assigned scope. "
                        "Lead with a short decision brief. Use headings for evidence, counterevidence, "
                        "risks and action items. Avoid repeating the question. "
                        "Return only the completed independent report without progress updates. "
                        "When the goal references local workspace files, read those files first with your "
                        "permitted read-only tools before writing your report; do not submit an unverified "
                        "framework or mark the review incomplete when local files are readable. "
                        "Use only permitted read-only tools. Never request new permissions or run tests. "
                        "If a source is inaccessible, do not retry that action. Identify missing evidence "
                        "and separate verified findings from assumptions. "
                        "Include concrete findings, supporting evidence, trade-offs, risks and a recommendation. "
                        "Keep the report concise and high-signal (target <= 1,800 words unless exhaustive length was requested)."
                    )
                    if brief_council:
                        prompt_text = (
                            council_prompt_goal(plan_payload["goal"])
                            + f"\nYour seat is {st_req.stage_id}. Give only the requested sentences. "
                            "Use general knowledge only. No tools, file access, web searches, "
                            "commands, headings, progress commentary or extra recommendations."
                        )
                    if group_name == "custom_parallel":
                        prompt_text = f"Goal: {plan_payload['goal']}\nIndependent output: {st_req.title}"
                    ok_r, resp_r, chosen_r, err_r = self._invoke_stage_with_failover(
                        council_goal=plan_payload["goal"] if playbook.playbook_id == "council_decision" else "",
                        brief_council=brief_council,
                        task_id=task_id,
                        stage=st_req,
                        prompt=prompt_text,
                        sandbox=sandbox,
                        strategy_override=strategy_override,
                        routes_used=local_routes,
                        failovers=local_failovers,
                    )
                    return st_req, ok_r, resp_r, chosen_r, err_r, local_routes, local_failovers

                def results():
                    optional = []
                    required = []
                    for seat in prepared_stages:
                        defer = (self.config.routing.early_synthesis and playbook.playbook_id == "council_decision"
                                 and seat.stage_id in OPTIONAL_SKIPPABLE_ANALYSTS)
                        (optional if defer else required).append(seat)
                    with ThreadPoolExecutor(max_workers=len(prepared_stages)) as pool:
                        futures = [pool.submit(_run_analyst, seat) for seat in required]
                        error = None
                        for future in as_completed(futures):
                            if future.exception():
                                error = error or future.exception()
                            else:
                                yield future.result()
                        if error:
                            raise error
                        for seat in optional:
                            if all(
                                k in grp_bucket
                                and validate_parallel_review(
                                    grp_bucket[k]["content"],
                                    goal=plan_payload["goal"],
                                    cwd=sandbox.sandbox_path,
                                )[0]
                                and len(grp_bucket[k]["content"].strip()) >= 40
                                and sha256_bytes(grp_bucket[k]["content"].encode()) == grp_bucket[k]["sha256"]
                                for k in ("analyst_a", "analyst_b")
                            ):
                                self._emit_event(task_id=task_id, stage_id=seat.stage_id, event_type="seat_skipped",
                                                 user_message="必要席位报告已通过检查，提前汇总并披露未参与席位。",
                                                 tech_detail={"code": "early_synthesis"})
                                yield seat, False, None, None, "early_synthesis", [], []
                            else:
                                yield _run_analyst(seat)

                council_dir = ensure_secure_dir(run_dir / "council")
                grp_bucket = group_outputs.setdefault(group_name, {})
                busy_stages: set[str] = set()
                waits: dict[str, tuple[str | None, str]] = {}
                failed_analysts: list[dict[str, Any]] = []

                # First pass: persist ALL succeeded analyst reports so partial results are never lost
                for st_req, ok_r, resp_r, chosen_r, err_r, l_routes, l_failovers in results():
                    routes_used.extend(l_routes)
                    failovers.extend(l_failovers)
                    if not ok_r:
                        if any(f.get("reason") == "pool_concurrency_full" for f in l_failovers):
                            busy_stages.add(st_req.stage_id)
                            waits[st_req.stage_id] = (
                                (datetime.now(timezone.utc) + timedelta(seconds=15)).isoformat(timespec="seconds"),
                                "pool_concurrency_full",
                            )
                        elif err_r == "all_routes_exhausted":
                            waits[st_req.stage_id] = self._stage_wait(st_req, l_failovers)
                        stderr_excerpt = sanitize_text((resp_r.stderr or resp_r.stdout or "").strip())[:300] if resp_r else ""
                        failed_analysts.append(
                            {
                                "stage_id": st_req.stage_id,
                                "route": chosen_r.route.route_id if chosen_r else None,
                                "model": chosen_r.route.model if chosen_r else "unknown",
                                "error_code": str(err_r),
                                "stderr_excerpt": stderr_excerpt,
                            }
                        )
                        continue
                    text_out = sanitize_text((resp_r.stdout or "").strip() if resp_r else "")
                    report_sha = sha256_bytes(text_out.encode("utf-8"))
                    atomic_write_text(council_dir / f"{st_req.stage_id}.md", text_out + "\n")
                    if group_name == "custom_parallel":
                        atomic_write_text(ensure_secure_dir(run_dir / "stages") / f"{st_req.stage_id}.md", text_out + "\n")
                    grp_bucket[st_req.stage_id] = {
                        "route": chosen_r.route.route_id if chosen_r else "unknown",
                        "family": chosen_r.route.family if chosen_r else "unknown",
                        "model": chosen_r.route.model if chosen_r else "unknown",
                        "visual_witness": bool(chosen_r and "multimodal" in chosen_r.route.capabilities),
                        "sha256": report_sha,
                        "content": text_out,
                    }
                    stage_outputs[st_req.stage_id] = text_out[:500]
                    if chosen_r and chosen_r.route.account_id and chosen_r.route.account_id not in used_accounts:
                        used_accounts.append(chosen_r.route.account_id)
                    completed.append(st_req.stage_id)
                    self._save_checkpoint(run_dir, dict(completed_stages=completed, stage_outputs=stage_outputs,
                        stage_hashes=hashes,
                        group_outputs=group_outputs, group_absent=group_absent, implementer_families=impl_families,
                        routes_used=routes_used, failovers=failovers))

                if failed_analysts:
                    group_absent[group_name] = failed_analysts
                else:
                    group_absent.pop(group_name, None)

                self._save_checkpoint(
                    run_dir,
                    {
                        "completed_stages": completed,
                        "stage_outputs": stage_outputs,
                        "group_outputs": group_outputs,
                        "group_absent": group_absent,
                        "stage_hashes": hashes,
                        "implementer_families": impl_families,
                        "routes_used": routes_used,
                        "failovers": failovers,
                    },
                )

                if failed_analysts:
                    # Quorum degradation: if >= 2 independent analysts succeeded, proceed to synthesis transparently
                    min_quorum = 2 if len(active_batch) >= 3 else len(active_batch)
                    if len(grp_bucket) >= min_quorum:
                        early = all(a["error_code"] == "early_synthesis" for a in failed_analysts)
                        self._emit_event(
                            task_id=task_id,
                            event_type="council_early_synthesis" if early else "council_quorum_degraded",
                            user_message=("必要席位已提交有效报告，跳过可选席位并开始汇总。" if early
                                          else humanize_quorum_degraded(sorted(grp_bucket.keys()), failed_analysts)),
                            tech_detail={
                                "parallel_group": group_name,
                                "succeeded": sorted(grp_bucket.keys()),
                                "absent": failed_analysts,
                            },
                        )
                        continue

                    errors = {a["error_code"] for a in failed_analysts}
                    if ("all_routes_exhausted" in errors
                            and not errors.intersection({"permission_denied", "permission_cancelled", "turn_cancelled"})
                            and self.config.routing.on_all_routes_exhausted == "wait_reset"):
                        wakeup = min((end for end, _ in waits.values() if end), default=None)
                        self.state_db.update_task(task_id, status="waiting_quota", next_wakeup_at=wakeup)
                        for analyst in failed_analysts:
                            if analyst["error_code"] == "all_routes_exhausted":
                                self._emit_event(
                                    task_id=task_id, stage_id=analyst["stage_id"], event_type="waiting_quota",
                                    user_message=(f"并发槽位已满，15 秒后请手动运行 hgrid resume {task_id}。"
                                                  if analyst["stage_id"] in busy_stages else humanize_waiting_quota(task_id)),
                                    tech_detail={"next_wakeup_at": waits[analyst["stage_id"]][0],
                                                 "code": waits[analyst["stage_id"]][1], "auto_resume": False,
                                                 "pool_busy": analyst["stage_id"] in busy_stages},
                                )
                        return {"task_id": task_id, "status": "waiting_quota", "next_wakeup_at": wakeup, "roster": roster}

                    first_err = failed_analysts[0]["error_code"]
                    self.state_db.update_task(task_id, status="failed")
                    self._emit_event(
                        task_id=task_id,
                        event_type="task_failed",
                        user_message=humanize_quorum_insufficient(len(grp_bucket), len(active_batch)),
                        tech_detail={"failed_stages": failed_analysts},
                    )
                    return {
                        "task_id": task_id,
                        "status": "failed",
                        "error_code": first_err,
                        "failed_stages": failed_analysts,
                        "roster": roster,
                    }
                continue

            base_stage = batch[0]
            if base_stage.stage_id in completed:
                continue

            if has_frozen_design and base_stage.stage_id in playbook.skippable_stages:
                completed.append(base_stage.stage_id)
                stage_outputs[base_stage.stage_id] = "FROZEN_HOST_DESIGN_USED"
                self.state_db.append_event(
                    task_id=task_id,
                    stage_id=base_stage.stage_id,
                    event_type="stage_skipped_frozen_design",
                    user_message=humanize_frozen_design_skipped(),
                    tech_detail={"frozen_design_sha256": plan_payload["frozen_design_sha256"]},
                )
                checkpoint.update({"completed_stages": completed, "stage_outputs": stage_outputs})
                self._save_checkpoint(run_dir, checkpoint)
                continue

            exclude_fams = tuple(impl_families) if base_stage.role_type == "verifier" else ()
            stage_pin = pinned_routes.get(base_stage.stage_id)
            avoid_accs = tuple(used_accounts) if not stage_pin else ()
            eff_confirmed: tuple[str, ...] | None = (
                tuple(confirmed_routes[base_stage.stage_id]) if base_stage.stage_id in confirmed_routes else None
            )

            # Section 6.3.5 & 6.5: Adjudicator quorum/perspective check & runtime anti-self-adjudication guard
            if (
                base_stage.collect_from_group
                and playbook.playbook_id == "council_decision"
                and self.config.routing.council_roster_policy == "adjudicator_first"
            ):
                from .adjudication import check_adjudication_quorum_and_perspectives

                collected_for_gate = group_outputs.get(base_stage.collect_from_group) or {}
                q_ok, q_code, q_msg = check_adjudication_quorum_and_perspectives(
                    collected_for_gate,
                    pinned_routes=pinned_routes,
                    task_analysis=council_runtime_meta.get("task_analysis"),
                    planned_roster=roster,
                )
                if not q_ok:
                    self.state_db.update_task(task_id, status="failed")
                    self._emit_event(
                        task_id=task_id,
                        stage_id=base_stage.stage_id,
                        event_type="task_failed_closed",
                        user_message=q_msg or "独立分析视角不足，已暂停裁决。",
                        tech_detail={"code": q_code or "quorum_or_specialist_missing"},
                    )
                    return {"task_id": task_id, "status": "failed", "error_code": q_code or "quorum_or_specialist_missing"}

                all_usable = self.state_db.list_routes(only_usable=True)
                by_rid = {r.route_id: r for r in all_usable}
                active_seat_count = sum(1 for r in roster if not r.get("skipped"))
                distinct_pool_models = len({r.model for r in all_usable})
                active_analyst_models = {
                    str(info.get("model"))
                    for info in collected_for_gate.values()
                    if info.get("model")
                }

                if eff_confirmed is None and not stage_pin:
                    r_row = roster_by_stage.get(base_stage.stage_id) or {}
                    prim_id = r_row.get("route_id")
                    if prim_id and prim_id in by_rid:
                        prim_cost = by_rid[prim_id].cost_mode
                        eff_confirmed = tuple(
                            rid
                            for rid in [prim_id, *(r_row.get("fallback_route_ids") or ())]
                            if rid in by_rid and by_rid[rid].cost_mode == prim_cost
                        )

                # Enforce anti-self-adjudication on failover whenever pool had enough distinct models for all active seats
                if (not stage_pin or eff_confirmed) and distinct_pool_models >= active_seat_count:
                    candidate_ids = (
                        list(eff_confirmed)
                        if eff_confirmed is not None
                        else [item.route.route_id for item in self.selector.rank_routes(base_stage, strategy_override=strategy_override)]
                    )
                    # A manual exception applies to the primary only, never to a backup.
                    def explicitly_shared(rid: str) -> bool:
                        return rid == stage_pin and all(
                            pinned_routes.get(sid) and pinned_routes[sid] == report.get("route")
                            for sid, report in collected_for_gate.items()
                            if report.get("model") == by_rid[rid].model
                        )

                    explicit_all_same = (
                        eff_confirmed is not None
                        and len(eff_confirmed) == 1
                        and len({(confirmed_routes.get(k) or [None])[0] for k in confirmed_routes}) == 1
                    )
                    if not explicit_all_same:
                        non_self_ids = [
                            rid
                            for rid in candidate_ids
                            if rid in by_rid and (by_rid[rid].model not in active_analyst_models
                                                  or explicitly_shared(rid))
                        ]
                        eligible_non_self = [rid for rid in non_self_ids if self.selector._is_eligible(by_rid[rid])[0]]
                        if not eligible_non_self:
                            self._save_checkpoint(
                                run_dir,
                                {
                                    "completed_stages": completed,
                                    "stage_outputs": stage_outputs,
                                    "group_outputs": group_outputs,
                                    "group_absent": group_absent,
                                    "stage_hashes": hashes,
                                    "implementer_families": impl_families,
                                    "routes_used": routes_used,
                                    "failovers": failovers,
                                },
                            )
                            if self.config.routing.on_all_routes_exhausted == "wait_reset" and non_self_ids:
                                wakeup, _ = self._earliest_cooldown_reset(non_self_ids)
                                self.state_db.update_task(task_id, status="waiting_quota", next_wakeup_at=wakeup)
                                self._emit_event(
                                    task_id=task_id,
                                    stage_id=base_stage.stage_id,
                                    event_type="waiting_quota",
                                    user_message="独立裁决席暂无可用替补，已保留分析报告。" + humanize_waiting_quota(task_id),
                                    tech_detail={"code": "d_waiting_independent_quota", "next_wakeup_at": wakeup,
                                                 "auto_resume": False},
                                )
                                return {"task_id": task_id, "status": "waiting_quota", "next_wakeup_at": wakeup}
                            self.state_db.update_task(task_id, status="failed")
                            self._emit_event(
                                task_id=task_id,
                                stage_id=base_stage.stage_id,
                                event_type="confirmation_required",
                                user_message="独立裁决席可用候选与已出报告的分析席模型冲突，严禁静默同模自审；已保留全部报告，请重新指定独立裁决模型后恢复。",
                                tech_detail={
                                    "code": "adjudicator_conflicts_with_active_analyst",
                                    "active_analyst_models": sorted(active_analyst_models),
                                },
                            )
                            return {
                                "task_id": task_id,
                                "status": "failed",
                                "error_code": "adjudicator_conflicts_with_active_analyst",
                            }
                        eff_confirmed = tuple(non_self_ids)

            stage = replace(
                base_stage,
                exclude_families=exclude_fams,
                avoid_accounts=avoid_accs,
                pinned_route_id=stage_pin,
                confirmed_route_ids=eff_confirmed,
            )

            max_attempts = (stage.max_repairs + 1) if stage.write_mode == "sandbox_write" else 1
            repair_feedback = ""
            stage_passed = False
            clock: dict[str, float] = {}

            for attempt in range(1, max_attempts + 1):
                goal_line = (council_prompt_goal(plan_payload["goal"]) if stage.collect_from_group
                             else f"Goal: {plan_payload['goal']}")
                prompt = f"{goal_line}\nStage: {stage.stage_id} ({stage.role_type})"
                if stage.title:
                    prompt += f"\nStage instructions: {stage.title}"
                if partial_stage == stage.stage_id:
                    prompt += ("\nResuming after a partial edit. Inspect the existing changes first. "
                               "Keep the completed design and working changes. Finish only remaining gaps. "
                               "Do not restart, delegate, commit or apply. The engine runs the acceptance tests.")
                limit = min(8000, 16000 // max(1, len(completed)))
                verify_budget_meta: dict[str, Any] | None = None
                if stage.role_type == "verifier":
                    header_parts = [f"{goal_line}\nStage: {stage.stage_id} ({stage.role_type})"]
                    if stage.title:
                        header_parts.append(f"\nStage instructions: {stage.title}")
                    header_parts.append(
                        "\n\n=== VERIFICATION CONTRACT ===\n"
                        "Inspect the workspace changes and affected files against the goal/frozen design. "
                        "An authoritative host-captured workspace change snapshot is provided below. "
                        "In isolated git worktree sandboxes, running `git status` or `git diff` inside the sandbox "
                        "may fail because the parent repository `.git` metadata lives outside the sandbox; if `git` "
                        "is unavailable in the sandbox, rely on the host-captured change snapshot below and read the "
                        "actual workspace files directly—do not fail solely because `git` cannot access `.git` metadata. "
                        "Report concrete evidence and, for each failure, file location and reproduction steps. "
                        "On its own line, write exactly VERDICT:PASS or VERDICT:FAIL."
                    )
                    ev_sections = [self._build_verifier_workspace_snapshot(driver, sandbox)]
                    if last_artifact is not None and last_artifact.checks_run:
                        ev_sections.append(
                            f"\n\n=== DETERMINISTIC CHECK EVIDENCE ===\n"
                            f"Checks run: {' '.join(last_artifact.checks_run)}\n"
                            f"Verdict: {last_artifact.verdict}\n"
                            f"Output:\n{(last_artifact.check_output or '(no output)')[:3000]}"
                        )
                    prior_list: list[str] = []
                    for prior in playbook.stages:
                        if prior.stage_id in completed and not prior.parallel_group:
                            saved = run_dir / "stages" / f"{prior.stage_id}.md"
                            if saved.is_file():
                                prior_list.append(
                                    f"\n\n=== Prior {prior.title or prior.stage_id} ===\n{saved.read_text(encoding='utf-8')[:limit]}"
                                )
                    if has_frozen_design and (run_dir / "frozen_design.json").is_file():
                        try:
                            fd_obj = json.loads((run_dir / "frozen_design.json").read_text(encoding="utf-8"))
                            fd_content = str(fd_obj.get("content", "")).strip()
                            if fd_content:
                                prior_list.append(f"\n\n=== FROZEN DESIGN CONTEXT ===\n{fd_content[:12000]}")
                        except Exception:
                            pass
                    prompt, verify_budget_meta = self._apply_verifier_context_budget(
                        header_section="".join(header_parts),
                        evidence_section="".join(ev_sections),
                        prior_sections=prior_list,
                    )
                else:
                    for prior in playbook.stages:
                        if prior.stage_id in completed and not prior.parallel_group:
                            saved = run_dir / "stages" / f"{prior.stage_id}.md"
                            if saved.is_file():
                                prompt += f"\n\n=== Prior {prior.title or prior.stage_id} ===\n{saved.read_text(encoding='utf-8')[:limit]}"
                    if has_frozen_design and (run_dir / "frozen_design.json").is_file():
                        try:
                            fd_obj = json.loads((run_dir / "frozen_design.json").read_text(encoding="utf-8"))
                            fd_content = str(fd_obj.get("content", "")).strip()
                            if fd_content:
                                prompt += f"\n\n=== FROZEN DESIGN CONTEXT ===\n{fd_content[:12000]}"
                        except Exception:
                            pass
                if stage.collect_from_group and stage.collect_from_group in group_outputs:
                    from .adjudication import build_adjudication_prompt

                    collected = group_outputs[stage.collect_from_group]
                    hydrated_collected: dict[str, dict[str, Any]] = {}
                    for a_id, info in sorted(collected.items()):
                        # Older checkpoints contained only the first 4000 characters.
                        report = info["content"]
                        if sha256_bytes(report.encode("utf-8")) != info["sha256"]:
                            path = run_dir / "council" / f"{a_id}.md"
                            report = path.read_text(encoding="utf-8").removesuffix("\n") if path.is_file() else ""
                            if sha256_bytes(report.encode("utf-8")) != info["sha256"]:
                                self.state_db.update_task(task_id, status="failed")
                                self._emit_event(task_id=task_id, event_type="task_failed_closed",
                                                 user_message="An independent report is incomplete. Restore it before synthesis.",
                                                 tech_detail={"code": "incomplete_report", "seat": a_id})
                                return {"task_id": task_id, "status": "failed", "error_code": "incomplete_report"}
                        hydrated_collected[a_id] = {**info, "content": report}
                    absent_list = group_absent.get(stage.collect_from_group) or []
                    shared_ev_note = None
                    if has_frozen_design and (run_dir / "frozen_design.json").is_file():
                        try:
                            fd_obj = json.loads((run_dir / "frozen_design.json").read_text(encoding="utf-8"))
                            fd_content = str(fd_obj.get("content", "")).strip()
                            if fd_content:
                                shared_ev_note = fd_content[:12000]
                        except Exception:
                            pass
                    prompt = build_adjudication_prompt(
                        goal_header=goal_line,
                        raw_goal=str(plan_payload.get("goal") or ""),
                        stage_id=stage.stage_id,
                        role_type=stage.role_type,
                        stage_title=stage.title,
                        collected=hydrated_collected,
                        absent_list=absent_list,
                        task_analysis=council_runtime_meta.get("task_analysis"),
                        shared_evidence_note=shared_ev_note,
                        host_spot_check_supported=False,
                    )
                if repair_feedback:
                    prompt += f"\nRepair Attempt {attempt - 1} Feedback:\n{repair_feedback}"

                try:
                    ok, resp, chosen, err_code = self._invoke_stage_with_failover(
                        clock=clock,
                        task_id=task_id,
                        stage=stage,
                        prompt=prompt,
                        sandbox=sandbox,
                        strategy_override=strategy_override,
                        routes_used=routes_used,
                        failovers=failovers,
                        council_goal=(plan_payload["goal"] if stage.collect_from_group and brief_council else ""),
                        brief_council=bool(stage.collect_from_group and brief_council),
                        extra_start_detail=verify_budget_meta,
                        adjudication_seats=(
                            tuple(group_outputs.get(stage.collect_from_group) or {})
                            if stage.collect_from_group and playbook.playbook_id == "council_decision"
                            and self.config.routing.council_roster_policy == "adjudicator_first" else None
                        ),
                    )
                except StateStoreUnavailableError:
                    raise

                if not ok and err_code in {"partial_write", "authorization_boundary_changed", "scarce_confirmation_required", "only_scarce_impl_remaining", "only_metered_candidates_remaining"}:
                    self.state_db.update_task(task_id, status="failed")
                    self.state_db.update_decision_record_execution(task_id=task_id, outcome=err_code)
                    return {"task_id": task_id, "status": "failed", "error_code": err_code}
                if not ok and err_code == "all_routes_exhausted":
                    if self.config.routing.on_all_routes_exhausted == "wait_reset":
                        wakeup, wait_code = self._stage_wait(stage, failovers)
                        self.state_db.update_task(task_id, status="waiting_quota", next_wakeup_at=wakeup)
                        self._save_checkpoint(
                            run_dir,
                            {
                                "completed_stages": completed,
                                "stage_outputs": stage_outputs,
                                "group_outputs": group_outputs,
                                "group_absent": group_absent,
                                "stage_hashes": hashes,
                                "implementer_families": impl_families,
                                "routes_used": routes_used,
                                "failovers": failovers,
                            },
                        )
                        self.state_db.append_event(
                            task_id=task_id,
                            stage_id=stage.stage_id,
                            event_type="waiting_quota",
                            user_message=humanize_waiting_quota(task_id),
                            tech_detail={"next_wakeup_at": wakeup, "code": wait_code, "auto_resume": False},
                        )
                        return {"task_id": task_id, "status": "waiting_quota", "next_wakeup_at": wakeup}
                    self._emit_event(task_id=task_id, stage_id=stage.stage_id, event_type="task_failed_closed",
                                     user_message="没有可用线路，请检查额度和渠道后恢复。",
                                     tech_detail={"code": "all_routes_exhausted"})
                    self.state_db.update_task(task_id, status="failed")
                    return {"task_id": task_id, "status": "failed", "error_code": "all_routes_exhausted"}

                if not ok:
                    repair_feedback = _cap_tail(sanitize_text((resp.stderr or resp.stdout) if resp else str(err_code)))
                    if attempt < max_attempts and err_code != "stage_deadline":
                        self.state_db.append_event(
                            task_id=task_id,
                            stage_id=stage.stage_id,
                            event_type="repair_triggered",
                            user_message=humanize_repair(stage.stage_id, attempt, stage.max_repairs, str(err_code)),
                            tech_detail={"attempt": attempt, "reason": str(err_code)},
                        )
                        continue
                    failure_detail: dict[str, Any] = {"code": str(err_code)}
                    failure_message = "阶段未能完成，请检查最后一次尝试后恢复。"
                    if err_code == "invalid_adjudication":
                        from .adjudication import latest_adjudication_reasons
                        reasons = latest_adjudication_reasons(self.state_db.list_events(task_id), stage.stage_id)
                        failure_detail["invalid_reasons"] = reasons
                        failure_message = humanize_invalid_review(stage.stage_id, err_code, invalid_reasons=reasons)
                        failure_message += " " + humanize_adjudication_resume(task_id)
                    self._emit_event(task_id=task_id, stage_id=stage.stage_id, event_type="task_failed_closed",
                                     user_message=failure_message, tech_detail=failure_detail)
                    self.state_db.update_task(task_id, status="failed")
                    return {"task_id": task_id, "status": "failed", "error_code": str(err_code)}

                # For fan-in synthesis stages, persist decision.md in runs/<task_id>/council/
                # and mirror into sandbox only when sandbox is isolated (never mutate read_only_ref)
                if stage.collect_from_group and resp and (resp.stdout or "").strip():
                    council_dir = ensure_secure_dir(run_dir / "council")
                    decision_text = sanitize_text(resp.stdout.strip()) + "\n"
                    absent = group_absent.get(stage.collect_from_group, [])
                    if absent:
                        decision_text += "\n缺席席位 / Absent: " + ", ".join(
                            f"{item['stage_id']} ({item['error_code']})" for item in absent) + "\n"
                    atomic_write_text(council_dir / "decision.md", decision_text)
                    if sandbox.driver_name != "read_only_ref":
                        sandbox_decision = sandbox.sandbox_path / "decision.md"
                        if not sandbox_decision.exists():
                            atomic_write_text(sandbox_decision, decision_text)

                # Stage invocation returned 0: verify workspace invariants & deterministic checks
                if stage.write_mode == "sandbox_write":
                    if chosen and chosen.route.family not in impl_families:
                        impl_families.append(chosen.route.family)
                    started = time.monotonic()
                    try:
                        last_artifact = driver.capture_and_verify(sandbox, check_command=check_cmd)
                    except WorkspaceViolationError as exc:
                        self._emit_event(task_id=task_id, stage_id=stage.stage_id, event_type="check_finished",
                                         user_message="阶段验收因工作区违规中止。",
                                         tech_detail={"duration_ms": round((time.monotonic() - started) * 1000),
                                                      "attempt": attempt, "verdict": "FAIL", "code": exc.code})
                        failure = classify_failure(exit_code=1, security_violation=exc.code)
                        self.state_db.update_task(task_id, status="failed")
                        self.state_db.append_event(
                            task_id=task_id,
                            stage_id=stage.stage_id,
                            event_type="task_failed_closed",
                            user_message=humanize_failure(failure),
                            tech_detail={"code": exc.code, "error": sanitize_text(str(exc))},
                        )
                        return {"task_id": task_id, "status": "failed", "error_code": exc.code}

                    self._emit_event(task_id=task_id, stage_id=stage.stage_id, event_type="check_finished",
                                     user_message="阶段验收通过。" if last_artifact.verdict == "PASS" else "阶段验收失败。",
                                     tech_detail={"duration_ms": round((time.monotonic()-started)*1000),
                                                  "attempt": attempt, "verdict": last_artifact.verdict})
                    if last_artifact.verdict != "PASS":
                        repair_feedback = _cap_tail(sanitize_text(last_artifact.check_output or "Deterministic check failed"))
                        if attempt < max_attempts:
                            self.state_db.append_event(
                                task_id=task_id,
                                stage_id=stage.stage_id,
                                event_type="repair_triggered",
                                user_message=humanize_repair(
                                    stage.stage_id, attempt, stage.max_repairs, "acceptance_test_failed"
                                ),
                                tech_detail={"attempt": attempt, "code": "acceptance_test_failed"},
                            )
                            continue
                        self._emit_event(task_id=task_id, stage_id=stage.stage_id, event_type="task_failed_closed",
                                         user_message="验收命令失败，修复次数已用尽。请检查测试输出后恢复。",
                                         tech_detail={"code": "acceptance_test_failed"})
                        self.state_db.update_task(task_id, status="failed")
                        return {"task_id": task_id, "status": "failed", "error_code": "acceptance_test_failed"}


                # Persist full sanitized stage output to runs/<task_id>/stages/<stage_id>.md (never truncated)
                if resp and (resp.stdout or "").strip():
                    stages_dir = ensure_secure_dir(run_dir / "stages")
                    atomic_write_text(stages_dir / f"{stage.stage_id}.md", sanitize_text(resp.stdout.strip()) + "\n")
                    hashes[stage.stage_id] = sha256_bytes((stages_dir / f"{stage.stage_id}.md").read_bytes())

                stage_outputs[stage.stage_id] = sanitize_text(resp.stdout[:500] if resp else "OK")
                if chosen and chosen.route.account_id and chosen.route.account_id not in used_accounts:
                    used_accounts.append(chosen.route.account_id)
                completed.append(stage.stage_id)
                stage_passed = True
                self._save_checkpoint(
                    run_dir,
                    {
                        "completed_stages": completed,
                        "stage_outputs": stage_outputs,
                        "group_outputs": group_outputs,
                        "group_absent": group_absent,
                        "stage_hashes": hashes,
                        "implementer_families": impl_families,
                        "routes_used": routes_used,
                        "failovers": failovers,
                    },
                )
                break

            if not stage_passed:
                self.state_db.update_task(task_id, status="failed")
                return {"task_id": task_id, "status": "failed", "error_code": "stage_failed"}

            if stop_after_stage and stage.stage_id == stop_after_stage:
                return {"task_id": task_id, "status": "running", "stopped_after": stage.stage_id}

        # Finalize deliverables.json & proof.md
        self._emit_event(task_id=task_id, event_type="verification_started", user_message="正在核验交付内容。",
                         tech_detail={})
        if last_artifact is None:
            last_artifact = driver.capture_and_verify(sandbox, check_command=check_cmd)

        if last_artifact.verdict != "PASS" or driver.capture_and_verify(sandbox).patch_sha256 != last_artifact.patch_sha256:
            self.state_db.update_task(task_id, status="failed")
            self._emit_event(task_id=task_id, event_type="task_failed_closed",
                             user_message="Changes could not be verified. Review the workspace.",
                             tech_detail={"code": "verification_failed"})
            return {"task_id": task_id, "status": "failed", "error_code": "verification_failed"}
        readonly_flow = sandbox.driver_name == "read_only_ref"
        headline = humanize_task_headline(
            plan_payload["goal"], checks_run=bool(last_artifact.checks_run)
        )
        final_status = "completed" if readonly_flow else "ready_to_apply"
        self._emit_event(task_id=task_id, event_type="delivery_started", user_message="正在生成交付文件。",
                         tech_detail={"status": final_status})
        deliv_path, proof_path = write_deliverables_and_proof(
            run_dir,
            task_id=task_id,
            status=final_status,
            headline=headline,
            verdict=last_artifact.verdict,
            plan_sha256=plan_sha,
            patch_sha256=last_artifact.patch_sha256,
            files_changed=last_artifact.files_changed,
            checks_run=last_artifact.checks_run,
            routes_used=routes_used,
            failovers=failovers,
            worktree_branch=sandbox.branch_name,
            preview_kind="read_only" if readonly_flow else "files",
        )
        self.state_db.update_task(
            task_id,
            status=final_status,
            deliverables_path=str(deliv_path),
            proof_path=str(proof_path),
        )
        self.state_db.update_decision_record_execution(task_id=task_id, outcome=final_status)
        self._emit_event(
            task_id=task_id,
            event_type="task_completed" if readonly_flow else "task_ready_to_apply",
            user_message="所有只读环节已完成。" if readonly_flow else humanize_task_ready(headline),
            tech_detail={"patch_sha256": last_artifact.patch_sha256, "files_changed": list(last_artifact.files_changed)},
        )
        return {
            "task_id": task_id,
            "status": final_status,
            "deliverables_path": str(deliv_path),
            "proof_path": str(proof_path),
            "worktree_branch": sandbox.branch_name,
            "roster": roster,
        }

    def apply_task(self, task_id: str) -> dict[str, Any]:
        task_row = self.state_db.get_task(task_id)
        if not task_row:
            raise KeyError(f"Task not found: {task_id!r}")
        if task_row["workspace_driver"] == "read_only_ref":
            raise WorkspaceViolationError("read_only", "Read-only tasks have no changes to apply or roll back")
        driver = self._driver_for_task(task_row)
        sandbox = self._sandbox_from_task(task_row)
        if task_row["status"] != "ready_to_apply":
            raise WorkspaceViolationError("not_ready", "Only verified tasks can be applied")
        proof = json.loads(Path(task_row["deliverables_path"]).read_text(encoding="utf-8"))
        if task_row["playbook_id"] == "code_strict" and not proof["verification"].get("checks_run"):
            raise WorkspaceViolationError("check_command_required", "No deterministic check was recorded")
        if (proof["verification"]["verdict"] != "PASS"
                or driver.capture_and_verify(sandbox).patch_sha256 != proof["verification"]["patch_sha256"]):
            raise WorkspaceViolationError("patch_changed", "The reviewed patch has changed")
        driver.apply(sandbox)
        self.state_db.update_task(task_id, status="completed")
        self.state_db.append_event(
            task_id=task_id,
            event_type="task_applied",
            user_message=humanize_applied(),
            tech_detail={"source_path": str(sandbox.source_path)},
        )
        return {"task_id": task_id, "status": "completed"}

    def rollback_task(self, task_id: str) -> dict[str, Any]:
        task_row = self.state_db.get_task(task_id)
        if not task_row:
            raise KeyError(f"Task not found: {task_id!r}")
        if task_row["workspace_driver"] == "read_only_ref":
            raise WorkspaceViolationError("read_only", "Read-only tasks have no changes to apply or roll back")
        driver = self._driver_for_task(task_row)
        sandbox = self._sandbox_from_task(task_row)
        if task_row["status"] != "completed":
            raise WorkspaceViolationError("not_applied", "Only applied tasks can be rolled back")
        driver.rollback(sandbox)
        self.state_db.update_task(task_id, status="ready_to_apply")
        self.state_db.append_event(
            task_id=task_id,
            event_type="task_rolled_back",
            user_message=humanize_rolled_back(),
            tech_detail={"base_snapshot_ref": sandbox.base_snapshot_ref},
        )
        return {"task_id": task_id, "status": "rolled_back"}
