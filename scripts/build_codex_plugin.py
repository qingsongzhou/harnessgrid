"""Build a self-contained HarnessGrid marketplace for a local Codex installation."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MARKETPLACE = "harnessgrid-local"


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def build(destination: Path, *, overwrite: bool = False) -> None:
    if destination.is_symlink():
        raise FileExistsError(destination)
    if destination.exists() and not overwrite:
        raise FileExistsError(destination)
    python = str(Path(sys.executable).absolute())
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    version = re.sub(r"(a|b|rc)(\d+)$", r"-\1.\2", project["version"])
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
        marketplace = Path(staging) / "marketplace"
        plugin = marketplace / "plugins" / "harnessgrid"
        source = ROOT / "src" / "harnessgrid"
        shutil.copytree(source, plugin / "src" / "harnessgrid",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".*"))
        shutil.copytree(source / "skills", plugin / "skills")
        shutil.copy2(ROOT / "LICENSE", plugin / "LICENSE")
        write_json(plugin / ".codex-plugin" / "plugin.json", {
            "name": "harnessgrid",
            "version": version,
            "description": "Preview @HarnessGrid tasks immediately, including evaluations. Use chat on mobile or without visible cards. Pure lookups return directly. Run defaults only on explicit request.",
            "requires_local_executor": True,
            "skills": "./skills/",
            "mcpServers": "./.mcp.json",
            "interface": {"displayName": "HarnessGrid", "category": "Productivity"},
        })
        write_json(plugin / ".mcp.json", {
            "mcpServers": {"harnessgrid": {
                "command": python,
                "args": ["-m", "harnessgrid.cli", "mcp"],
                "cwd": "src",
                "env": {"HGRID_MCP_UI": "auto"},
            }},
        })
        write_json(marketplace / ".agents" / "plugins" / "marketplace.json", {
            "name": MARKETPLACE,
            "interface": {"displayName": "HarnessGrid Local"},
            "plugins": [{
                "name": "harnessgrid",
                "source": {"source": "local", "path": "./plugins/harnessgrid"},
                "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
                "category": "Productivity",
            }],
        })
        if destination.exists():
            previous = Path(staging) / "previous"
            destination.rename(previous)
            try:
                marketplace.rename(destination)
            except Exception:
                previous.rename(destination)
                raise
        else:
            marketplace.rename(destination)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="New directory for the local marketplace")
    parser.add_argument("--overwrite", action="store_true", help="Replace an existing marketplace directory")
    args = parser.parse_args()
    destination = args.destination.expanduser().absolute()
    try:
        build(destination, overwrite=args.overwrite)
    except FileExistsError:
        parser.error(f"Use a new output directory or pass --overwrite: {destination}")
    print(destination)


if __name__ == "__main__":
    main()
