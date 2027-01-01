import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

try:
    from _env import IsolatedEnvTestCase
except ImportError:
    from tests._env import IsolatedEnvTestCase


class InstallerTests(IsolatedEnvTestCase):
    def setUp(self):
        super().setUp()
        home = tempfile.TemporaryDirectory(prefix="installer test ")
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.cli = self.home / ".local/bin/hgrid"
        self.install = (sys.executable, Path(__file__).resolve().parents[1] / "install.py")

    def invoke(self, *cmd, check=True):
        return subprocess.run(cmd, cwd=self.home, env={"HOME": str(self.home), "PATH": os.environ["PATH"]},
                              text=True, capture_output=True, check=check)

    def test_offline_install_and_reuse(self):
        self.invoke(*self.install)
        self.assertTrue(self.cli.is_symlink())
        self.invoke(self.cli, "demo", "--council")
        self.assertIn("Reusing", self.invoke(*self.install).stdout)

    def test_stale_runtime_preserved(self):
        self.invoke(*self.install)
        package = next(self.cli.resolve().parents[1].glob("lib/python*/site-packages/harnessgrid"))
        stale = package / "old.py"
        stale.write_text("old")
        result = self.invoke(*self.install, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Upgrade", result.stderr)
        self.assertEqual(stale.read_text(), "old")

    def test_existing_command_preserved(self):
        self.cli.parent.mkdir(parents=True)
        self.cli.write_text("existing")
        self.assertNotEqual(self.invoke(*self.install, check=False).returncode, 0)
        self.assertEqual(self.cli.read_text(), "existing")
