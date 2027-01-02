"""Offline source installer for HarnessGrid on macOS and Linux."""
import argparse
import runpy
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import venv

ROOT = Path(__file__).resolve().parent


def run(*args):
    subprocess.run(args, check=True, cwd=Path.home())


def main():
    if sys.version_info < (3, 11):
        runpy.run_path(str(ROOT / "scripts" / "require_python.py"), {"entry_script": __file__})
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=["cli", "codex", "antigravity"], nargs="?", default="cli")
    target = parser.parse_args().target
    if sys.version_info < (3, 11) or os.name != "posix" or not shutil.which("git"):
        parser.error("Use Python 3.11+ and Git on macOS or Linux.")
    if target == "codex" and not shutil.which("codex"):
        parser.error("Install the Codex CLI first.")
    if target == "codex":
        listing = subprocess.check_output(["codex", "plugin", "marketplace", "list", "--json"],
                                          cwd=Path.home())
        if any(item["name"] == "harnessgrid-local" for item in json.loads(listing)["marketplaces"]):
            parser.error("Existing harnessgrid-local preserved. See docs/hosts.md.")
    base = Path.home() / ".local"
    folder = base / "share" / "harnessgrid" / "offline"
    link = base / "bin" / "hgrid"
    launcher = folder / "bin" / "hgrid"
    python = folder / "bin" / "python"
    if link.is_symlink() or link.exists():
        if not link.is_symlink() or link.readlink() != launcher:
            parser.error(f"Existing command preserved: {link}. Check its installation source first.")
    if folder.is_symlink():
        parser.error(f"Refusing linked installation directory: {folder}")
    if not folder.exists():
        folder.parent.mkdir(parents=True, exist_ok=True)
        # No pip, build downloads or dependency resolution. Copy only the runtime.
        with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
            staged = Path(tmp) / "offline"
            venv.EnvBuilder(with_pip=False, symlinks=True).create(staged)
            lib = subprocess.check_output(
                [staged / "bin/python", "-I", "-c", "import sysconfig;print(sysconfig.get_path('purelib'))"],
                text=True,
            ).strip()
            shutil.copytree(ROOT / "src/harnessgrid", Path(lib) / "harnessgrid",
                            ignore=shutil.ignore_patterns(".*", "__pycache__", "*.pyc"))
            entry = staged / "bin/hgrid"
            entry.write_text(f'#!/bin/sh\nexec {shlex.quote(str(python))} -I -m harnessgrid.cli "$@"\n')
            entry.chmod(0o755)
            run(staged / "bin/python", "-I", "-c", "import harnessgrid.cli")
            staged.rename(folder)
    elif not launcher.is_file() or not link.is_symlink():
        parser.error(f"Existing installation preserved: {folder}. Inspect it before retrying.")
    else:
        lib = subprocess.check_output(
            [python, "-I", "-c", "import sysconfig;print(sysconfig.get_path('purelib'))"],
            text=True,
        ).strip()

        def runtime_files(root):
            return {p.relative_to(root): p.read_bytes() for p in root.rglob("*")
                    if p.is_file() and p.suffix != ".pyc"
                    and not any(s.startswith(".") or s == "__pycache__" for s in p.relative_to(root).parts)}

        if runtime_files(ROOT / "src/harnessgrid") != runtime_files(Path(lib) / "harnessgrid"):
            parser.error("Installed runtime differs. Existing files preserved. See Upgrade in docs/hosts.md.")
        print("Reusing installed CLI. This command does not upgrade it.")
    link.parent.mkdir(parents=True, exist_ok=True)
    if not link.is_symlink():
        link.symlink_to(launcher)
    run(link, "--version")
    print(f"Try: {shlex.quote(str(link))} demo --council", flush=True)
    if shutil.which("hgrid") != str(link):
        print('For this shell: export PATH="$HOME/.local/bin:$PATH"')
    if target == "codex":
        market = folder.parent / "offline-market"
        run(python, "-I", ROOT / "scripts/build_codex_plugin.py", market)
        run("codex", "plugin", "marketplace", "add", market)
        run("codex", "plugin", "add", "harnessgrid@harnessgrid-local")
    elif target == "antigravity":
        run(link, "connect", "--target", "antigravity-plugin")
    if target != "cli":
        print("Reload the desktop app and open a new chat. See docs/hosts.md.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, subprocess.CalledProcessError, KeyError, TypeError, ValueError) as exc:
        sys.exit(f"Setup stopped: {exc}. Check existing installations and docs/hosts.md.")
