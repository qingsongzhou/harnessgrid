import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from harnessgrid.router.discovery import AsyncQuotaProbeManager, read_cached_live_quota_usage
from harnessgrid.router.subscription_usage import codex_windows, grok_windows


class SubscriptionUsageTests(unittest.TestCase):
    def test_conflicting_quota_uses_most_restrictive_signal(self):
        from harnessgrid.router.discovery import normalize_quota_windows

        rows = normalize_quota_windows([
            {"total_tokens": 100, "used_tokens": 100, "remaining_tokens": 100},
            {"total_tokens": 100, "used_tokens": 101},
            {"total_tokens": 0, "remaining_fraction": 1},
            {"total_tokens": 100, "used_tokens": 10, "remaining_tokens": 1},
            {"total_tokens": 100, "used_tokens": 50, "remaining_fraction": .03},
        ])
        self.assertEqual([r["remaining_fraction"] for r in rows], [0, 0, 0, .01, .03])
        self.assertEqual([r["remaining_tokens"] for r in rows], [0, 0, 0, 1, 50])
        self.assertEqual(rows[1]["used_tokens"], 101)

    def test_cli_usage_is_cache_only_by_default(self):
        import io
        import json
        from contextlib import redirect_stdout
        from harnessgrid.cli import main
        from harnessgrid.router.state_db import StateDB
        from harnessgrid.contracts import RouteSpec

        with tempfile.TemporaryDirectory() as tmp, patch("harnessgrid.control.probe_local_harnesses", return_value={}), \
                patch("harnessgrid.router.discovery.GLOBAL_QUOTA_PROBE_MANAGER.schedule_probe") as probe:
            config = Path(tmp) / "config.toml"
            config.write_text("version = 1\n[routing]\nauto_discover_harnesses = false\n")
            db = StateDB(Path(tmp))
            db.upsert_route(RouteSpec("local", "mock", "sample", "family", "test",
                                      quota_freshness="fresh", remaining_fraction=.25))
            args = ["--config", str(config), "--state-dir", tmp, "usage"]
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args + ["--json"]), 0)
            pool = json.loads(out.getvalue())["subscription_usage"][0]["quota_pools"][0]
            self.assertEqual(pool["remaining_fraction"], .25)
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args), 0)
            self.assertIn("used 75.0% | left 25.0%", out.getvalue())
            probe.assert_not_called()

    def test_exact_counts_only_and_no_fraction_to_token_conversion(self):
        from harnessgrid.router.discovery import normalize_quota_windows

        windows = normalize_quota_windows([
            {"total_tokens": 1000, "used_tokens": 997},
            {"total_tokens": 1000, "remaining_tokens": 0, "remaining_fraction": 1},
            {"remaining_fraction": .45},
            {"remaining_tokens": True, "total_tokens": -1},
        ])
        self.assertEqual(windows[0]["remaining_tokens"], 3)
        self.assertEqual(windows[0]["remaining_fraction"], .003)
        self.assertEqual(windows[1]["remaining_fraction"], 0)
        self.assertEqual(windows[1]["used_tokens"], 1000)
        self.assertIsNone(windows[2]["remaining_tokens"])
        self.assertIsNone(windows[3]["remaining_tokens"])

    def test_limits(self):
        windows = codex_windows({"primary": {"usedPercent": 100, "windowDurationMins": 300},
                                 "secondary": {"usedPercent": 12, "windowDurationMins": 10080}})
        self.assertEqual([w["remaining_fraction"] for w in windows], [0, .88])
        self.assertFalse(codex_windows({"primary": {"usedPercent": -1}}))
        self.assertFalse(grok_windows("Session 100% Resets: December 29, 21:37"))
        screen = "Weekly limit (SuperGrok)││████░░32%││Resets: December 29, 21:37"
        self.assertEqual(grok_windows(screen)[0]["remaining_fraction"], .68)
        self.assertEqual(grok_windows(screen.replace("32%", "100%"))[0]["remaining_fraction"], 0)

    @unittest.skipUnless(os.name == "posix", "Grok uses a POSIX pseudo-terminal")
    def test_dashboard_lifetime_and_usage_only(self):
        from harnessgrid.router.subscription_usage import read_grok

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "pid"
            # Limit PATH to this fixture. Never start the user's real dashboard.
            exe = root / "grok"
            exe.write_text('#!/bin/sh\nexec "$TEST_PYTHON" "$0.py" "$@"\n')
            exe.chmod(0o700)
            (root / "grok.py").write_text(
                "import os, sys, time, tty\n"
                "assert sys.argv[1:] == ['dashboard']\n"
                "tty.setraw(0)\n"
                "with open(os.environ['PID_MARKER'], 'w') as f: f.write(str(os.getpid()))\n"
                "if os.environ.get('STALL'): time.sleep(15)\n"
                "print('shortcuts prompt', flush=True)\n"
                "assert os.read(0, 6) == b'/usage'\n"
                "print('/usage View usage', flush=True)\n"
                "assert os.read(0, 1) == b'\\r'\n"
                "print('Weekly limit 32% Resets: December 29, 21:37', flush=True)\n"
                "time.sleep(15)\n"
            )

            def exited():
                try:
                    os.kill(int(marker.read_text()), 0)
                except ProcessLookupError:
                    return True
                return False

            env = dict(PATH=tmp, TEST_PYTHON=sys.executable, PID_MARKER=str(marker), STALL="",
                       PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
            with patch.dict(os.environ, env):
                self.assertEqual(read_grok(4)[0]["remaining_fraction"], .68)
                self.assertTrue(exited())
                os.environ["STALL"] = "yes"
                marker.unlink()
                self.assertEqual(read_grok(0.6), [])
                self.assertTrue(exited())
                marker.unlink()
                command = "from harnessgrid.router.subscription_usage import read_grok; read_grok(12)"
                with subprocess.Popen([sys.executable, "-c", command]) as host:
                    try:
                        deadline = time.monotonic() + 4
                        while time.monotonic() < deadline:
                            if marker.is_file() and marker.read_text().isdigit():
                                break
                            time.sleep(.02)
                        self.assertTrue(marker.is_file() and marker.read_text().isdigit())
                    finally:
                        host.kill()
                deadline = time.monotonic() + 3
                while not exited() and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(exited(), "dashboard survived abrupt host exit")

    def test_parallel_refresh(self):
        manager = AsyncQuotaProbeManager()
        with tempfile.TemporaryDirectory() as tmp, patch(
            "harnessgrid.router.subscription_usage.read_codex", return_value=codex_windows({"primary": {"usedPercent": 100}})
        ), patch("harnessgrid.router.subscription_usage.read_grok", return_value=[{"window": "weekly", "remaining_fraction": .7}]):
            for name in ("codex", "grok"):
                manager.schedule_probe(name, Path(tmp))
            for name in ("codex", "grok"):
                manager.wait_for_pool(name)
            cached = read_cached_live_quota_usage(Path(tmp))
            self.assertEqual(cached["codex"]["default"]["min_remaining"], 0)
            self.assertEqual(cached["grok"]["native"]["min_remaining"], .7)
