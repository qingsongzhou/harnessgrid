"""`hgrid connect`: safely install/uninstall unified HarnessGrid Skill & Antigravity Plugin."""

from __future__ import annotations

import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__

MANAGED_MARKER = ".harnessgrid-managed"

LOGO_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" fill="none">
  <rect width="64" height="64" rx="14" fill="#18191B"/>
  <path d="M18 20h10v24H18zM36 20h10v24H36z" fill="#3B82F6"/>
  <path d="M26 30h12v4H26z" fill="#F2F3F5"/>
</svg>
"""


def _bundled_skill_path() -> Path:
    return Path(__file__).resolve().parent / "skills" / "harnessgrid" / "SKILL.md"


def mcp_config_snippet(*, ui_always: bool = False) -> dict[str, Any]:
    server_cfg: dict[str, Any] = {
        "command": sys.executable,
        "args": ["-m", "harnessgrid.cli", "mcp"],
    }
    if ui_always:
        server_cfg["env"] = {"HGRID_MCP_UI": "always"}
        server_cfg["tools"] = {
            "hgrid_capabilities": {"eager": True},
            "hgrid_plan": {"eager": True},
            "hgrid_run": {"eager": True},
            "hgrid_status": {"eager": True},
            "hgrid_apply": {"eager": True},
            "hgrid_rollback": {"eager": True},
        }
    return {"mcpServers": {"harnessgrid": server_cfg}}


def _install_antigravity_plugin(
    *,
    home: Path,
    skill_text: str,
    timestamp: str,
    dry_run: bool,
    uninstall: bool,
) -> dict[str, Any]:
    plugin_dir = home / ".gemini" / "config" / "plugins" / "harnessgrid"
    marker = plugin_dir / MANAGED_MARKER

    if uninstall:
        if marker.is_file():
            if not dry_run:
                shutil.rmtree(plugin_dir, ignore_errors=True)
            return {"target": "antigravity_plugin", "path": str(plugin_dir), "action": "remove_managed"}
        return {"target": "antigravity_plugin", "path": str(plugin_dir), "action": "skip_unmanaged"}

    if plugin_dir.exists() and not marker.is_file():
        raise FileExistsError("Unmanaged Antigravity plugin directory. Back it up before installing.")
    if not dry_run:
        plugin_dir.mkdir(parents=True, exist_ok=True)
        (plugin_dir / "assets").mkdir(parents=True, exist_ok=True)

        plugin_json = {
            "name": "harnessgrid",
            "displayName": "HarnessGrid",
            "version": __version__,
            "description": "Quota-aware multi-AI orchestration grid, fallback chain router, and MCP App console.",
            "icon": "assets/logo.svg",
        }
        (plugin_dir / "plugin.json").write_text(
            json.dumps(plugin_json, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (plugin_dir / "mcp_config.json").write_text(
            json.dumps(mcp_config_snippet(ui_always=True), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        # Avoid duplicate `/harnessgrid` skill when universal ~/.agents/skills/harnessgrid already exists
        universal_skill = home / ".agents" / "skills" / "harnessgrid" / "SKILL.md"
        plugin_skills_dir = plugin_dir / "skills"
        if universal_skill.is_file():
            if plugin_skills_dir.exists():
                shutil.rmtree(plugin_skills_dir, ignore_errors=True)
        else:
            (plugin_skills_dir / "harnessgrid").mkdir(parents=True, exist_ok=True)
            (plugin_skills_dir / "harnessgrid" / "SKILL.md").write_text(skill_text, encoding="utf-8")
        (plugin_dir / "assets" / "logo.svg").write_text(LOGO_SVG, encoding="utf-8")
        marker.write_text(f"managed_by=harnessgrid\ninstalled_at={timestamp}\n", encoding="utf-8")

    return {
        "target": "antigravity_plugin",
        "path": str(plugin_dir),
        "action": "dry_run_install" if dry_run else "installed",
        "backup": None,
    }


def connect_local_hosts(
    *,
    home_dir: Path | None = None,
    target: str = "skills",
    dry_run: bool = False,
    uninstall: bool = False,
) -> dict[str, Any]:
    home = (home_dir or Path.home()).resolve()
    skill_src = _bundled_skill_path()
    skill_text = skill_src.read_text(encoding="utf-8")
    actions: list[dict[str, Any]] = []
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")

    if target in {"skills", "all"}:
        targets: list[tuple[str, Path]] = [
            ("universal_agents_skill", home / ".agents" / "skills" / "harnessgrid"),
        ]
        if (home / ".claude").exists():
            targets.append(("claude_code_skill", home / ".claude" / "skills" / "harnessgrid"))

        for label, dest_dir in targets:
            dest_skill = dest_dir / "SKILL.md"
            marker = dest_dir / MANAGED_MARKER

            if uninstall:
                if marker.is_file():
                    actions.append({"target": label, "path": str(dest_dir), "action": "remove_managed"})
                    if not dry_run:
                        backups = sorted(dest_dir.glob("SKILL.md.bak-*"))
                        if dest_skill.is_file() and dest_skill.read_bytes() != _bundled_skill_path().read_bytes():
                            raise FileExistsError("Skill modified or from another version. Back it up before uninstalling.")
                        if backups:
                            shutil.copy2(backups[-1], dest_skill)
                        else:
                            dest_skill.unlink(missing_ok=True)
                        marker.unlink()
                        if not any(dest_dir.iterdir()):
                            dest_dir.rmdir()
                else:
                    actions.append({"target": label, "path": str(dest_dir), "action": "skip_unmanaged"})
                continue

            backup_path: str | None = None
            if dest_skill.is_file() and not marker.is_file():
                backup_file = dest_dir / f"SKILL.md.bak-{timestamp}-{datetime.now(timezone.utc).microsecond:06d}"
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

    if target in {"antigravity-plugin", "all"}:
        actions.append(
            _install_antigravity_plugin(
                home=home,
                skill_text=skill_text,
                timestamp=timestamp,
                dry_run=dry_run,
                uninstall=uninstall,
            )
        )

    return {
        "ok": True,
        "target": target,
        "dry_run": dry_run,
        "uninstall": uninstall,
        "actions": actions,
        "mcp_snippet": mcp_config_snippet(),
    }
