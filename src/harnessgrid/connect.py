"""`hgrid connect`: safely install/uninstall unified HarnessGrid Skill & Antigravity Plugin."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .mcp_server import INTERACTIVE_CORE_TOOLS

MANAGED_MARKER = ".harnessgrid-managed"

LOGO_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" fill="none">
  <rect width="64" height="64" rx="14" fill="#18191B"/>
  <path d="M18 20h10v24H18zM36 20h10v24H36z" fill="#3B82F6"/>
  <path d="M26 30h12v4H26z" fill="#F2F3F5"/>
</svg>
"""


def _bundled_skill_path() -> Path:
    return Path(__file__).resolve().parent / "skills" / "harnessgrid" / "SKILL.md"


def mcp_config_snippet(*, ui_always: bool = False, include_plugin_tools: bool = False) -> dict[str, Any]:
    server_cfg: dict[str, Any] = {
        "command": sys.executable,
        "args": ["-m", "harnessgrid.cli", "mcp"],
    }
    if ui_always:
        server_cfg["env"] = {"HGRID_MCP_UI": "always"}
    elif include_plugin_tools:
        server_cfg["env"] = {"HGRID_MCP_UI": "auto"}
    # The desktop host starts Python directly, bypassing the local release
    # launcher. Pin just this release, never the caller's full PYTHONPATH.
    runtime = Path(__file__).resolve().parents[1]
    if include_plugin_tools and runtime.name == "runtime" and runtime.parent.name.startswith("release-"):
        server_cfg["env"]["PYTHONPATH"] = str(runtime)
    if ui_always or include_plugin_tools:
        server_cfg["tools"] = {name: {"eager": True} for name in INTERACTIVE_CORE_TOOLS}
    return {"mcpServers": {"harnessgrid": server_cfg}}


def _guides() -> dict[str, str]:
    root = _bundled_skill_path().parent / "references"
    return {name: (root / name).read_text(encoding="utf-8")
            for name in ("routing.md", "execution.md", "monitoring.md")}


def _sync_guides(folder: Path, *, uninstall: bool = False) -> None:
    root = folder / "references"
    if folder.is_symlink() or root.is_symlink():
        raise FileExistsError("Refusing symlinked skill directories")
    guides = _guides()
    for name, content in guides.items():
        path = root / name
        if path.is_symlink() or (path.exists() and path.read_bytes() != content.encode()):
            raise FileExistsError(f"Back up conflicting guide before continuing: {path}")
    if uninstall:
        for name in guides:
            (root / name).unlink(missing_ok=True)
        if root.is_dir() and not any(root.iterdir()):
            root.rmdir()
    else:
        root.mkdir(exist_ok=True)
        for name, content in guides.items():
            _write_atomic(root / name, content)


def _write_atomic(path: Path, text: str) -> None:
    with tempfile.TemporaryDirectory(dir=path.parent) as staging:
        staged = Path(staging) / path.name
        staged.write_text(text, encoding="utf-8")
        staged.replace(path)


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

    if plugin_dir.is_symlink() or marker.is_symlink():
        raise FileExistsError("Refusing linked plugin directory or marker.")
    managed = marker.is_file() and marker.read_text(encoding="utf-8").startswith("managed_by=harnessgrid\n")
    if uninstall and not managed:
        return {"target": "antigravity_plugin", "path": str(plugin_dir), "action": "skip_unmanaged"}
    if plugin_dir.exists() and not managed:
        raise FileExistsError("Unmanaged Antigravity plugin directory. Back it up before installing.")

    metadata = {
        "name": "harnessgrid",
        "displayName": "HarnessGrid",
        "version": __version__,
        "description": "Quota-aware multi-AI orchestration grid, fallback chain router, and MCP App console.",
        "icon": "assets/logo.svg",
    }
    skill = Path("skills/harnessgrid/SKILL.md")
    files = {
        Path("plugin.json"): json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        Path("mcp_config.json"): json.dumps(mcp_config_snippet(include_plugin_tools=True), ensure_ascii=False, indent=2) + "\n",
        Path("assets/logo.svg"): LOGO_SVG,
    }
    universal = home / ".agents" / "skills" / "harnessgrid" / "SKILL.md"
    universal_marker = universal.parent / MANAGED_MARKER
    universal_sync: str | None = None
    warning: str | None = None
    if not universal.is_file():
        # Standalone plugins manage a single skill file.
        guides = _guides()
        for name in guides:
            skill_text = skill_text.replace(f"(references/{name})", "")
        files[skill] = skill_text + "\n" + "\n".join(guides.values())
    elif not uninstall:
        existing_universal = universal.read_text(encoding="utf-8")
        if existing_universal != skill_text:
            if universal_marker.is_file() and universal_marker.read_text(encoding="utf-8").startswith("managed_by=harnessgrid\n"):
                if dry_run:
                    universal_sync = "dry_run_update"
                else:
                    _sync_guides(universal.parent)
                    _write_atomic(universal, skill_text)
                    universal_sync = "updated"
            else:
                warning = (
                    f"Existing unmanaged universal skill at {universal} differs from bundled SKILL.md. "
                    "Review or sync it to avoid stale instructions."
                )
    # Older markers predate the file list. Preserve their original files before migration.
    previous = marker.read_text(encoding="utf-8").splitlines() if managed else []
    if not uninstall and skill in files and "bundled_skill=no" in previous and (plugin_dir / skill).exists():
        raise FileExistsError("Unmanaged plugin skill already exists.")
    targets = list(files)
    if skill not in files and managed and "bundled_skill=no" not in previous:
        targets.append(skill)
    if uninstall and "bundled_skill=no" in previous and skill in targets:
        targets.remove(skill)
    for relative in targets:
        path = plugin_dir / relative
        if path.resolve() != path or path.is_symlink() or (path.exists() and not path.is_file()):
            raise FileExistsError(f"Unsafe plugin file: {relative}")

    action = "remove_managed" if uninstall else ("dry_run_install" if dry_run else "installed")
    result: dict[str, Any] = {
        "target": "antigravity_plugin",
        "path": str(plugin_dir),
        "action": action,
        "backup": None,
    }
    if universal_sync:
        result["universal_skill_sync"] = universal_sync
    if warning:
        result["warning"] = warning
    if dry_run:
        return result

    bundled = "yes" if skill in files else "no"
    marker_text = f"managed_by=harnessgrid\ninstalled_at={timestamp}\nbundled_skill={bundled}\n"
    if not managed:
        plugin_dir.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=plugin_dir.parent) as staging:
            staged = Path(staging) / "plugin"
            for relative, content in files.items():
                destination = staged / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_text(content, encoding="utf-8")
            (staged / MANAGED_MARKER).write_text(marker_text, encoding="utf-8")
            staged.rename(plugin_dir)
        return result

    backups = home / ".harnessgrid" / "plugin-backups"
    backups.mkdir(parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix=timestamp + "-", dir=backups))
    result["backup"] = str(backup)
    for relative in [*targets, Path(MANAGED_MARKER)]:
        source = plugin_dir / relative
        if source.is_file():
            (backup / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, backup / relative)

    def _restore_from_backup() -> None:
        for relative in [*targets, Path(MANAGED_MARKER)]:
            dest = plugin_dir / relative
            saved = backup / relative
            try:
                if saved.is_file():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    _write_atomic(dest, saved.read_text(encoding="utf-8"))
                elif dest.is_file():
                    dest.unlink(missing_ok=True)
            except OSError:
                pass

    try:
        if not uninstall and skill in files and "bundled_skill=no" in previous:
            _write_atomic(marker, "managed_by=harnessgrid\nbundled_skill=yes\n")
        for relative in targets:
            path = plugin_dir / relative
            if uninstall or relative not in files:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                _write_atomic(path, files[relative])
        if uninstall:
            for directory in [plugin_dir / skill.parent, plugin_dir / "skills", plugin_dir / "assets"]:
                if directory.resolve() == directory and directory.is_dir() and not any(directory.iterdir()):
                    directory.rmdir()
            marker.unlink()
            if not any(plugin_dir.iterdir()):
                plugin_dir.rmdir()
        else:
            _write_atomic(marker, marker_text)
    except Exception:
        _restore_from_backup()
        raise
    return result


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
                        _sync_guides(dest_dir, uninstall=True)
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
                _sync_guides(dest_dir)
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
