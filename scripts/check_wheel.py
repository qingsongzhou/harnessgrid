"""Install the release wheel without dependencies and exercise it outside the checkout."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import venv

CHECK = """
from importlib.metadata import version
from pathlib import Path
import sys
import harnessgrid
from harnessgrid.workflow.playbooks import load_playbook
from harnessgrid.ui_assets import load_app_html
assert Path(harnessgrid.__file__).is_relative_to(Path(sys.prefix))
assert version("harnessgrid") == harnessgrid.__version__
for name in ("app_builder", "code_strict", "council_decision", "research_ops"):
    spec = load_playbook(name)
    assert spec.playbook_id == name and spec.stages, name
    print(name, len(spec.stages))
assert 'hgrid_ui_execute_plan' in load_app_html()
"""

def main(wheel: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="hgrid-install-") as tmp:
        root = Path(tmp)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("PYTHON", "HGRID_", "GIT_", "XDG_", "PIP_"))}
        env.update(HOME=tmp, GIT_CONFIG_NOSYSTEM="1", PYTHONNOUSERSITE="1")
        venv.create(root / "env", with_pip=True, symlinks=True)
        bin_dir = root / "env/bin"
        python = bin_dir / "python"
        def run(*args):
            return subprocess.run(args, cwd=root, env=env, check=True, text=True,
                                  stdout=subprocess.PIPE, timeout=90).stdout
        run(python, "-I", "-m", "pip", "install", "--no-index", "--no-deps", wheel.resolve())
        print(run(python, "-I", "-c", CHECK))
        run(bin_dir / "hgrid", "connect", "--target", "all", "--home", tmp)
        plugin = root / ".gemini/config/plugins/harnessgrid"
        server = json.loads((plugin / "mcp_config.json").read_text())["mcpServers"]["harnessgrid"]
        messages = [
            {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "antigravity"}}},
            {"id": 2, "method": "resources/read", "params": {"uri": "ui://harnessgrid/app.html"}},
            {"id": 3, "method": "tools/call", "params": {"name": "hgrid_plan", "arguments": {
                "goal": "Review release readiness", "workspace_path": tmp, "playbook": "council_decision"}}},
        ]
        process = subprocess.run(
            [server["command"], *server["args"]], cwd=plugin,
            env={**env, **server["env"], "PATH": str(root / "empty-bin")},
            input="".join(json.dumps({"jsonrpc": "2.0", **m}) + "\n" for m in messages),
            capture_output=True, text=True, check=True, timeout=30)
        replies = [json.loads(line)["result"] for line in process.stdout.splitlines()]
        assert "hgrid_ui_execute_plan" in replies[1]["contents"][0]["text"]
        assert replies[2]["structuredContent"]["view"] == "plan"
        assert list((root / ".agents").rglob("SKILL.md"))
        run(bin_dir / "hgrid", "connect", "--target", "all", "--home", tmp, "--uninstall")
        assert not plugin.exists() and not list((root / ".agents").rglob("SKILL.md"))
        result = json.loads(run(bin_dir / "harnessgrid", "demo", "--json"))
        assert result["ok"] and len(result["deliverables"]["verification"]["failovers"]) == 2
        assert result["rollback_verified"]
        council = json.loads(run(bin_dir / "hgrid", "demo", "--council", "--json"))
        assert council["ok"] and council["valid_reviews"] == 2
        print("wheel OK:", wheel.name, result["status"])


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python scripts/check_wheel.py dist/<one-wheel>.whl")
    main(Path(sys.argv[1]))
