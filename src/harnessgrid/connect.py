"""`hgrid connect`: safely install/uninstall unified HarnessGrid Skill & MCP snippets across local hosts."""

from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MANAGED_MARKER = ".harnessgrid-managed"


def _bundled_skill_path() -> Path:
    return Path(__file__).resolve().parent / "skills" / "harnessgrid" / "SKILL.md"


def mcp_config_snippet() -> dict[str, Any]:
    return {
        "mcpServers": {
            "harnessgrid": {
                "command": "hgrid",
                "args": ["mcp"],
            }
        }
    }


def connect_local_hosts(
    *,
    home_dir: Path | None = None,
    dry_run: bool = False,
    uninstall: bool = False,
) -> dict[str, Any]:
    home = (home_dir or Path.home()).resolve()
    skill_src = _bundled_skill_path()
    skill_text = skill_src.read_text(encoding="utf-8")

    # Universal ~/.agents/skills/ (Antigravity, Codex, DSH) + ~/.claude/skills/ (when ~/.claude exists)
    targets: list[tuple[str, Path]] = [
        ("universal_agents_skill", home / ".agents" / "skills" / "harnessgrid"),
    ]
    if (home / ".claude").exists():
        targets.append(("claude_code_skill", home / ".claude" / "skills" / "harnessgrid"))

    actions: list[dict[str, Any]] = []
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")

    for label, dest_dir in targets:
        dest_skill = dest_dir / "SKILL.md"
        marker = dest_dir / MANAGED_MARKER

        if uninstall:
            if marker.is_file():
                actions.append({"target": label, "path": str(dest_dir), "action": "remove_managed"})
                if not dry_run:
                    shutil.rmtree(dest_dir, ignore_errors=True)
            else:
                actions.append({"target": label, "path": str(dest_dir), "action": "skip_unmanaged"})
            continue

        backup_path: str | None = None
        if dest_skill.is_file() and not marker.is_file():
            backup_file = dest_dir / f"SKILL.md.bak-{timestamp}"
            backup_path = str(backup_file)
            if not dry_run:
                shutil.copy2(dest_skill, backup_file)

        actions.append(
            {
                "target": label,
                "path": str(dest_skill),
                "action": "dry_run_install" if dry_run else "installed",
                "backup": backup_path,
            }
        )
        if not dry_run:
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_skill.write_text(skill_text, encoding="utf-8")
            marker.write_text(f"managed_by=harnessgrid\ninstalled_at={timestamp}\n", encoding="utf-8")

    return {
        "ok": True,
        "dry_run": dry_run,
        "uninstall": uninstall,
        "actions": actions,
        "mcp_snippet": mcp_config_snippet(),
    }
