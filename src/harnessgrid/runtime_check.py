"""Compare managed desktop plugin files with this CLI without launching a host."""

from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path

from .connect import MANAGED_MARKER


def _compare(reference: Path, installed: Path) -> dict:
    # Only inspect paths shipped by this CLI. Never import a plugin or run its command.
    if not installed.is_dir():
        return {"status": "missing"}
    changed = []
    for src in reference.rglob("*"):
        if src.suffix not in {".py", ".html", ".toml", ".md"} or not src.is_file():
            continue
        rel = src.relative_to(reference)
        dest = installed / rel
        if (not dest.is_file() or dest.stat().st_size != src.stat().st_size
                or dest.read_bytes() != src.read_bytes()):
            changed.append(rel.as_posix())
    return {"status": "different", "files": sorted(changed)} if changed else {"status": "match"}


def _server(manifest: Path) -> dict:
    server = json.loads(manifest.read_bytes())["mcpServers"]["harnessgrid"]
    if not isinstance(server, dict) or server.get("args") != ["-m", "harnessgrid.cli", "mcp"]:
        raise ValueError("unknown launcher")
    return server


def _codex_package(plugin: Path) -> Path:
    if _server(plugin / ".mcp.json").get("cwd") != "src":
        raise ValueError("unknown working directory")
    return plugin / "src/harnessgrid"


def plugin_runtime_checks(*, home: Path | None = None, reference: Path | None = None) -> dict:
    """Read only configured local copies. A running host may still need a restart."""
    reference = reference or Path(__file__).resolve().parent
    user = home or Path.home()
    codex = user / ".codex" if home else Path(os.environ.get("CODEX_HOME") or user / ".codex")
    results = {}
    invalid = (OSError, ValueError, KeyError, TypeError, AttributeError)
    marker = user / ".gemini/config/plugins/harnessgrid" / MANAGED_MARKER
    try:
        if marker.is_file() and marker.read_text(encoding="utf-8").startswith("managed_by=harnessgrid\n"):
            server = _server(marker.parent / "mcp_config.json")
            root = server.get("env", {}).get("PYTHONPATH", "")
            if not Path(root).is_absolute() or os.pathsep in root:
                # A venv may resolve the package at startup. Do not guess its search path.
                results["antigravity"] = {"status": "unverified"}
            else:
                results["antigravity"] = _compare(reference, Path(root) / "harnessgrid")
    except invalid:
        results["antigravity"] = {"status": "unverified"}

    config = codex / "config.toml"
    target = "codex_marketplace"
    try:
        if not config.is_file():
            return results
        with config.open("rb") as f:
            settings = tomllib.load(f)
        plugin = settings.get("plugins", {}).get("harnessgrid@harnessgrid-local", {})
        if plugin.get("enabled") is not True:
            return results
        market = settings["marketplaces"]["harnessgrid-local"]
        if market.get("source_type") != "local" or not Path(market["source"]).is_absolute():
            raise ValueError("unknown marketplace")
        source = Path(market["source"]) / "plugins/harnessgrid"
        results[target] = _compare(reference, _codex_package(source))
        target = "codex_cache"
        version = json.loads((source / ".codex-plugin/plugin.json").read_bytes())["version"]
        if not re.fullmatch(r"[0-9][a-zA-Z0-9._+-]{0,79}", version):
            raise ValueError("unknown plugin version")
        cache = codex / "plugins/cache/harnessgrid-local/harnessgrid" / version
        results[target] = _compare(reference, _codex_package(cache))
    except FileNotFoundError:
        results[target] = {"status": "missing"}
    except invalid:
        results[target] = {"status": "unverified"}
    return results
