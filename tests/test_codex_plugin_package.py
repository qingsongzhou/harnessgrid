"""Check that the packaged Skill and MCP App run from the installed files."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

try:
    from _env import IsolatedEnvTestCase, clean_hgrid_env
except ImportError:
    from tests._env import IsolatedEnvTestCase, clean_hgrid_env

ROOT = Path(__file__).resolve().parents[1]


class CodexPluginPackageTest(IsolatedEnvTestCase):
    def test_installed_bundle_contains_shared_skill_playbooks_and_app(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marketplace = root / "marketplace"
            subprocess.run(
                [sys.executable, str(ROOT / "scripts/build_codex_plugin.py"), str(marketplace)],
                cwd=root, check=True, capture_output=True,
            )
            catalog = json.loads((marketplace / ".agents/plugins/marketplace.json").read_text())
            source = marketplace / catalog["plugins"][0]["source"]["path"]
            installed = source.rename(root / "installed plugin")
            manifest = json.loads((installed / ".codex-plugin/plugin.json").read_text())
            self.assertEqual(
                (installed / manifest["skills"] / "harnessgrid/SKILL.md").read_bytes(),
                (ROOT / "src/harnessgrid/skills/harnessgrid/SKILL.md").read_bytes(),
            )
            server = json.loads((installed / manifest["mcpServers"]).read_text())["mcpServers"]["harnessgrid"]
            import hashlib
            digest = hashlib.sha256((ROOT / "src/harnessgrid/ui_assets/app.html").read_bytes()).hexdigest()[:16]
            uri = f"ui://harnessgrid/{digest}/app.html"
            messages = [
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {"name": "codex-desktop"},
                        "capabilities": {"extensions": {"io.modelcontextprotocol/ui": {}}},
                    },
                },
                {"id": 2, "method": "tools/list"},
                {"id": 3, "method": "resources/read", "params": {"uri": uri}},
                {"id": 4, "method": "tools/call", "params": {"name": "hgrid_plan", "arguments": {
                    "goal": "Verify local plugin package",
                    "workspace_path": str(root),
                    "playbook": "council_decision",
                }}},
            ]
            env = clean_hgrid_env()
            env.pop("PYTHONPATH", None)
            env.update(server["env"])
            env.update({
                "HGRID_STATE_DIR": str(root / "state"),
                "XDG_CONFIG_HOME": str(root / "config"),
                "PATH": str(root / "empty-path"),
            })
            result = subprocess.run(
                [server["command"], *server["args"]],
                cwd=installed / server["cwd"],
                env=env,
                input="".join(json.dumps(msg) + "\n" for msg in messages),
                text=True, capture_output=True, check=True, timeout=15,
            )
            replies = {reply["id"]: reply["result"] for reply in map(json.loads, result.stdout.splitlines())}
            tools = {tool["name"]: tool for tool in replies[2]["tools"]}
            self.assertEqual(tools["hgrid_plan"]["_meta"]["ui"]["resourceUri"], uri)
            self.assertIn("hgrid_ui_execute_plan", tools)
            self.assertNotIn("hgrid_run", tools)
            self.assertIn("Never substitute", tools["hgrid_plan"]["description"])
            self.assertIn("FIRST action", tools["hgrid_plan"]["description"])
            self.assertFalse(tools["hgrid_plan"]["inputSchema"]["properties"]["execute_defaults"]["default"])
            self.assertIn("hgrid_ui_poll_events", tools)
            self.assertNotIn("hgrid_start_council", tools)
            self.assertNotIn("_meta", tools["hgrid_status"])
            self.assertEqual(
                replies[3]["contents"][0]["text"],
                (ROOT / "src/harnessgrid/ui_assets/app.html").read_text(encoding="utf-8"),
            )
            self.assertFalse(replies[4]["isError"])
            self.assertEqual(replies[4]["structuredContent"]["view"], "plan")

            # Text-only terminal client must not deadlock on HGRID_MCP_UI=auto
            cli_messages = [
                {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "codex-cli"}}},
                {"id": 2, "method": "tools/list"},
            ]
            cli_res = subprocess.run(
                [server["command"], *server["args"]],
                cwd=installed / server["cwd"],
                env=env,
                input="".join(json.dumps(msg) + "\n" for msg in cli_messages),
                text=True, capture_output=True, check=True, timeout=15,
            )
            cli_replies = {reply["id"]: reply["result"] for reply in map(json.loads, cli_res.stdout.splitlines())}
            cli_tools = {tool["name"] for tool in cli_replies[2]["tools"]}
            self.assertIn("hgrid_run", cli_tools)

            # --overwrite replaces an existing marketplace directory cleanly
            subprocess.run(
                [sys.executable, str(ROOT / "scripts/build_codex_plugin.py"), "--overwrite", str(marketplace)],
                cwd=root, check=True, capture_output=True,
            )
            self.assertTrue((marketplace / ".agents/plugins/marketplace.json").is_file())
