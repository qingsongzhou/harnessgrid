"""Shared environment isolation helpers for HarnessGrid unit tests."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from typing import Iterable, Mapping
from unittest.mock import patch

_REPO_SRC = str(Path(__file__).resolve().parents[1] / "src")
if sys.path[:1] != [_REPO_SRC]:
    if _REPO_SRC in sys.path:
        sys.path.remove(_REPO_SRC)
    sys.path.insert(0, _REPO_SRC)


def clean_hgrid_env(
    base_env: Mapping[str, str] | None = None,
    *,
    extra: Mapping[str, str] | None = None,
    strip_prefixes: Iterable[str] = ("HGRID_",),
) -> dict[str, str]:
    """Return a copy of env with inherited HGRID_* host variables removed."""
    source = os.environ if base_env is None else base_env
    prefixes = tuple(strip_prefixes)
    cleaned = {k: v for k, v in source.items() if not any(k.startswith(p) for p in prefixes)}
    if extra:
        cleaned.update(extra)
    return cleaned


class IsolatedEnvTestCase(unittest.TestCase):
    """TestCase base class that removes inherited HGRID_* env vars and restores them after each test."""

    def setUp(self) -> None:
        super().setUp()
        saved = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("HGRID_")}

        def _restore() -> None:
            for k in list(os.environ):
                if k.startswith("HGRID_"):
                    os.environ.pop(k, None)
            os.environ.update(saved)

        self.addCleanup(_restore)
        # A fake route or a local binary on PATH must not query a real subscription.
        # Leave scheduling and injected probe functions available for quota tests.
        self.enterContext(patch("harnessgrid.router.discovery._subscription_probe", return_value=None))
        self.enterContext(patch("harnessgrid.router.discovery.AsyncQuotaProbeManager._default_agy_probe", return_value=None))

    def join_mock_worker(self, server, task_id):
        # A terminal status may precede the last event and SQLite cleanup.
        worker = server._launches[task_id]
        worker.join(timeout=10)
        self.assertFalse(worker.is_alive(), "Mock worker still writing state")
