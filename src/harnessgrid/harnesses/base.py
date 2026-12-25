"""Shared isolated subprocess execution helpers for HarnessAdapter implementations."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Mapping, Sequence

from ..contracts import HarnessAdapter, HarnessRequest, HarnessResponse

_STRIPPED_ENV_KEYS = {
    "OP_SERVICE_ACCOUNT_TOKEN",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "GITHUB_TOKEN",
    "GH_TOKEN",
}


def build_clean_subprocess_env(extra_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build a minimal child environment that drops inherited service credentials."""
    env = {k: v for k, v in os.environ.items() if k not in _STRIPPED_ENV_KEYS}
    if extra_env:
        env.update(extra_env)
    env["HGRID_CHILD_WORKER"] = "1"
    return env


def run_subprocess_isolated(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout_seconds: int = 600,
    stdin_text: str | None = None,
) -> tuple[int, str, str, int, bool]:
    """Run a child harness in its own process group so timeouts cleanly reap descendants."""
    start = time.monotonic()
    try:
        proc = subprocess.Popen(
            list(argv),
            cwd=str(cwd),
            env=dict(env),
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        elapsed = int((time.monotonic() - start) * 1000)
        return 127, "", f"binary not found: {exc}", elapsed, False
    except OSError as exc:
        elapsed = int((time.monotonic() - start) * 1000)
        return 126, "", f"binary launch failed: {exc}", elapsed, False

    try:
        stdout, stderr = proc.communicate(input=stdin_text, timeout=timeout_seconds)
        elapsed = int((time.monotonic() - start) * 1000)
        return proc.returncode, stdout or "", stderr or "", elapsed, False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=3)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            stdout, stderr = "", ""
        elapsed = int((time.monotonic() - start) * 1000)
        return 124, stdout or "", (stderr or "") + "\nexecution timed out", elapsed, True


__all__ = [
    "HarnessAdapter",
    "HarnessRequest",
    "HarnessResponse",
    "build_clean_subprocess_env",
    "run_subprocess_isolated",
]
