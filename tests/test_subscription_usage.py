import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harnessgrid.router.discovery import AsyncQuotaProbeManager, read_cached_live_quota_usage
from harnessgrid.router.subscription_usage import codex_windows, grok_windows


class SubscriptionUsageTests(unittest.TestCase):
    def test_limits(self):
        windows = codex_windows({"primary": {"usedPercent": 100, "windowDurationMins": 300},
                                 "secondary": {"usedPercent": 12, "windowDurationMins": 10080}})
        self.assertEqual([w["remaining_fraction"] for w in windows], [0, .88])
        self.assertFalse(codex_windows({"primary": {"usedPercent": -1}}))
        self.assertFalse(grok_windows("Session 100% Resets: December 29, 21:37"))
        screen = "Weekly limit (SuperGrok)││████░░32%││Resets: December 29, 21:37"
        self.assertEqual(grok_windows(screen)[0]["remaining_fraction"], .68)
        self.assertEqual(grok_windows(screen.replace("32%", "100%"))[0]["remaining_fraction"], 0)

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
