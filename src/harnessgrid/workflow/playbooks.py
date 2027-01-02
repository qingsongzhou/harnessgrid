"""Playbook loader mapping declarative TOML templates into capability-driven StageRequirements."""

from __future__ import annotations

import functools
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from ..contracts import ModelTier, StageRequirement


@dataclass(frozen=True)
class PlaybookSpec:
    playbook_id: str
    title: str
    description: str
    default_workspace_driver: str
    silent_git_init: bool
    stages: tuple[StageRequirement, ...]
    skippable_stages: frozenset[str]


@functools.cache
def _default_playbooks_dir() -> Path:
    return Path(__file__).resolve().parent / "templates"


@functools.lru_cache(maxsize=32)
def _load_playbook_cached(playbook_id: str, directory_str: str) -> PlaybookSpec:
    directory = Path(directory_str)
    path = directory / f"{playbook_id}.toml"
    if not path.is_file():
        raise FileNotFoundError(f"Playbook not found: {playbook_id!r} (checked {path})")
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    stages: list[StageRequirement] = []
    skippable: set[str] = set()
    for item in raw.get("stages", []):
        stage_id = str(item["stage_id"])
        if item.get("skippable_with_design_context"):
            skippable.add(stage_id)
        stages.append(
            StageRequirement(
                stage_id=stage_id,
                role_type=str(item["role_type"]),
                write_mode=str(item.get("write_mode", "read_only")),
                required_capabilities=tuple(str(c) for c in item.get("required_capabilities", ())),
                preferred_tier=ModelTier(str(item.get("preferred_tier", "balanced"))),
                max_repairs=int(item.get("max_repairs", 2)),
                parallel_group=str(item["parallel_group"]) if item.get("parallel_group") else None,
                collect_from_group=str(item["collect_from_group"]) if item.get("collect_from_group") else None,
                diversify_within_group=bool(item.get("diversify_within_group", False)),
            )
        )
    return PlaybookSpec(
        playbook_id=str(raw["id"]),
        title=str(raw.get("title", playbook_id)),
        description=str(raw.get("description", "")),
        default_workspace_driver=str(raw.get("default_workspace_driver", "git_worktree")),
        silent_git_init=bool(raw.get("silent_git_init", False)),
        stages=tuple(stages),
        skippable_stages=frozenset(skippable),
    )


def load_playbook(playbook_id: str, *, playbooks_dir: Path | None = None) -> PlaybookSpec:
    if playbooks_dir is None:
        return _load_playbook_cached(playbook_id, str(_default_playbooks_dir()))
    directory = playbooks_dir
    path = directory / f"{playbook_id}.toml"
    if not path.is_file():
        raise FileNotFoundError(f"Playbook not found: {playbook_id!r} (checked {path})")
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    stages: list[StageRequirement] = []
    skippable: set[str] = set()
    for item in raw.get("stages", []):
        stage_id = str(item["stage_id"])
        if item.get("skippable_with_design_context"):
            skippable.add(stage_id)
        stages.append(
            StageRequirement(
                stage_id=stage_id,
                role_type=str(item["role_type"]),
                write_mode=str(item.get("write_mode", "read_only")),
                required_capabilities=tuple(str(c) for c in item.get("required_capabilities", ())),
                preferred_tier=ModelTier(str(item.get("preferred_tier", "balanced"))),
                max_repairs=int(item.get("max_repairs", 2)),
                parallel_group=str(item["parallel_group"]) if item.get("parallel_group") else None,
                collect_from_group=str(item["collect_from_group"]) if item.get("collect_from_group") else None,
                diversify_within_group=bool(item.get("diversify_within_group", False)),
            )
        )
    return PlaybookSpec(
        playbook_id=str(raw["id"]),
        title=str(raw.get("title", playbook_id)),
        description=str(raw.get("description", "")),
        default_workspace_driver=str(raw.get("default_workspace_driver", "git_worktree")),
        silent_git_init=bool(raw.get("silent_git_init", False)),
        stages=tuple(stages),
        skippable_stages=frozenset(skippable),
    )


def list_playbooks(*, playbooks_dir: Path | None = None) -> list[PlaybookSpec]:
    directory = playbooks_dir or _default_playbooks_dir()
    if not directory.is_dir():
        return []
    result: list[PlaybookSpec] = []
    for path in sorted(directory.glob("*.toml")):
        result.append(load_playbook(path.stem, playbooks_dir=directory))
    return result


RELAY = (("ui_design", "UI 交互设计"), ("arch_design", "架构设计"),
         ("implement", "研发实现"), ("verify", "测试"))


def build_effective_playbook(playbook_id, workflow_mode=None, parallel=False,
                             custom_stages=None, workflow_title=None, **_):
    if workflow_mode is None:
        return load_playbook(playbook_id)
    if workflow_mode == "council":
        return load_playbook("council_decision")
    if workflow_mode not in ("relay", "custom") or type(parallel) is not bool:
        raise ValueError("Invalid workflow")
    if parallel and workflow_mode != "custom":
        raise ValueError("Only custom steps can run independently")
    if custom_stages is None:
        defaults = (("step_1", "独立输出 A"), ("step_2", "独立输出 B")) if parallel else RELAY
        custom_stages = [dict(stage_id=sid, title=name) for sid, name in defaults]
    if not isinstance(custom_stages, list) or not 1 <= len(custom_stages) <= (2 if parallel else 12):
        raise ValueError("Invalid stage count")
    stages = []
    for i, item in enumerate(custom_stages, 1):
        if not isinstance(item, dict):
            raise ValueError("Invalid stage")
        sid = item.get("stage_id", f"step_{i}")
        title = str(item.get("title") or "").strip()
        if (not re.fullmatch("[a-z0-9_]{1,32}", sid) or any(s.stage_id == sid for s in stages)
                or not 1 <= len(title) <= 80):
            raise ValueError("Invalid stage id or title")
        role = item.get("role_type")
        if parallel:
            role = "architect"
        elif not role:
            if re.search(r"测试|验收|验证|test|verify|\bqa\b", title, re.I):
                role = "verifier"
            elif re.search("研发|实现|开发|编码|构建|制作|修复|build|implement|code|fix", title, re.I):
                role = "implementer"
            else:
                role = "architect"
        ui = re.search("UI|交互|界面|前端|ux|frontend", title, re.I)
        caps = {"architect": ("reasoning", "frontend_ui") if ui else ("reasoning", "architecture", "backend_code"),
                "implementer": ("frontend_ui", "backend_code"), "verifier": ("verification",),
                "adjudicator": ("reasoning", "verification")}
        if role not in caps:
            raise ValueError("Invalid stage role")
        stages.append(StageRequirement(
            sid, role, title=title, required_capabilities=caps[role],
            write_mode="sandbox_write" if role == "implementer" else "read_only",
            preferred_tier=ModelTier.FLAGSHIP if role in ("architect", "adjudicator") else ModelTier.BALANCED,
            parallel_group="custom_parallel" if parallel else None, diversify_within_group=parallel))
    driver = "auto" if any(s.write_mode == "sandbox_write" for s in stages) else "read_only_ref"
    return PlaybookSpec(playbook_id, workflow_title or workflow_mode, "", driver, False,
                        tuple(stages), frozenset())
