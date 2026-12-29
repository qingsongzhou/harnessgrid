import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from harnessgrid.cli import main
from harnessgrid.connect import MANAGED_MARKER
from harnessgrid.runtime_check import plugin_runtime_checks


class PluginRuntimeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.ref = self.home / "cli"
        market = self.home / "local market"
        self.shop = market / "plugins/harnessgrid"
        self.codex = self.home / ".codex"
        self.cache = self.codex / "plugins/cache/harnessgrid-local/harnessgrid/0.2.2-rc.2"
        self.ag = self.home / ".gemini/config/plugins/harnessgrid"
        self.runtime = self.home / "release/runtime"
        self.write(self.ag / MANAGED_MARKER, "managed_by=harnessgrid\n")
        self.write(self.codex / "config.toml", (
            '[plugins."harnessgrid@harnessgrid-local"]\nenabled = true\n'
            '[marketplaces.harnessgrid-local]\nsource_type = "local"\n'
            f'source = {json.dumps(str(market))}\n'
        ))
        self.write(self.shop / ".codex-plugin/plugin.json", json.dumps({"version": self.cache.name}))
        for plugin in (self.ag, self.shop, self.cache):
            server = {"command": "do-not-execute", "args": ["-m", "harnessgrid.cli", "mcp"]}
            if plugin == self.ag:
                server["env"] = {"PYTHONPATH": str(self.runtime)}
            else:
                server["cwd"] = "src"
            config = "mcp_config.json" if plugin == self.ag else ".mcp.json"
            self.write(plugin / config, json.dumps({"mcpServers": {"harnessgrid": server}}))
        for folder in (self.ref, self.runtime / "harnessgrid", self.shop / "src/harnessgrid",
                       self.cache / "src/harnessgrid"):
            self.write(folder / "workflow/adjudication.py", "raise RuntimeError()")
            self.write(folder / "ui_assets/app.html", "new")

    @staticmethod
    def write(path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def check_installs(self):
        return plugin_runtime_checks(home=self.home, reference=self.ref)

    def test_same_version_different_files_isolated_to_affected_install(self):
        self.write(self.cache.parent / "0.1.0/src/harnessgrid/ui_assets/app.html", "old")
        self.assertEqual(self.check_installs(), {name: {"status": "match"} for name in (
            "antigravity", "codex_marketplace", "codex_cache")})
        self.write(self.cache / "src/harnessgrid/ui_assets/app.html", "old")
        self.write(self.runtime / "harnessgrid/workflow/adjudication.py", "old")
        results = self.check_installs()
        self.assertEqual(results["codex_marketplace"], {"status": "match"})
        self.assertEqual(results["antigravity"], {"status": "different", "files": ["workflow/adjudication.py"]})
        self.assertEqual(results["codex_cache"], {"status": "different", "files": ["ui_assets/app.html"]})
        self.assertNotIn(str(self.home), json.dumps(results))
        self.assertEqual((self.cache / "src/harnessgrid/ui_assets/app.html").read_text(), "old")

    def test_missing_cache_and_invalid_managed_config_do_not_mask_other_hosts(self):
        self.write(self.shop / ".codex-plugin/plugin.json", '{"version":"2.0.0"}')
        self.write(self.ag / "mcp_config.json", "{")
        self.assertEqual(self.check_installs(), {
            "antigravity": {"status": "unverified"}, "codex_marketplace": {"status": "match"},
            "codex_cache": {"status": "missing"}})
        self.write(self.shop / ".codex-plugin/plugin.json", '{"version":"../invalid"}')
        self.assertEqual(self.check_installs()["codex_cache"], {"status": "unverified"})

    def test_disabled_and_unmanaged_installs_ignored(self):
        self.write(self.ag / MANAGED_MARKER, "unmanaged")
        config = self.codex / "config.toml"
        self.write(config, config.read_text().replace("enabled = true", "enabled = false"))
        self.assertEqual(self.check_installs(), {})

    def test_offline_doctor_exposes_warning_without_changing_smoke_result(self):
        self.write(self.shop / "src/harnessgrid/ui_assets/app.html", "old")
        results = self.check_installs()
        args = ["--state-dir", str(self.home / "state"), "doctor", "--smoke"]
        with (patch("harnessgrid.runtime_check.plugin_runtime_checks", return_value=results),
              patch("harnessgrid.cli.probe_local_harnesses", return_value={}),
              patch("harnessgrid.cli.sync_discovered_routes", return_value=[]),
              patch("harnessgrid.cli.WorkflowEngine")):
            with redirect_stdout(io.StringIO()) as text:
                self.assertEqual(main(args), 0)
            self.assertIn("Doctor WARN", text.getvalue())
            self.assertIn("[different] codex_marketplace", text.getvalue())
            with redirect_stdout(io.StringIO()) as data:
                self.assertEqual(main([*args, "--json"]), 0)
            self.assertEqual(json.loads(data.getvalue())["plugin_runtimes"], results)
