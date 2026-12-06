"""Playbook loader mapping declarative TOML templates into capability-driven StageRequirements."""

from __future__ import annotations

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


def _default_playbooks_dir() -> Path:
    # Support both editable source tree (<repo>/playbooks) and packaged installs
    here = Path(__file__).resolve()
    repo_candidate = here.parents[3] / "playbooks"
    if repo_candidate.is_dir():
        return repo_candidate
    return here.parent / "playbooks"


def load_playbook(playbook_id: str, *, playbooks_dir: Path | None = None) -> PlaybookSpec:
    directory = playbooks_dir or _default_playbooks_dir()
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
