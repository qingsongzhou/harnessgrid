"""Optional 1Password Secret URI (`op://...`) resolver plugin with isolated HOME cache.

Prevents macOS GUI/TCC authorization popups during headless or background agent runs
by isolating HOME and unsetting biometric/daemon cache flags when invoking `op read`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path


class OnePasswordSecretError(RuntimeError):
    """Raised when an op:// URI cannot be resolved cleanly."""


def resolve_op_uri(
    uri: str,
    *,
    op_bin: str | None = None,
    timeout_seconds: int = 20,
) -> str:
    if not uri.startswith("op://"):
        raise OnePasswordSecretError(f"Invalid 1Password URI (expected op://...): {uri!r}")

    binary = op_bin or os.environ.get("HGRID_OP_BIN") or shutil.which("op-cli") or shutil.which("op")
    if not binary:
        raise OnePasswordSecretError("1Password CLI (`op` or `op-cli`) not found in PATH")

    env = dict(os.environ)
    env.pop("OP_BIOMETRIC_UNLOCK_ENABLED", None)
    env.pop("OP_CACHE", None)
    for proxy_key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(proxy_key, None)

    isolated_home = Path(tempfile.gettempdir()) / f"harnessgrid-op-home-{os.getuid()}"
    isolated_home.mkdir(parents=True, exist_ok=True)
    os.chmod(isolated_home, 0o700)
    env["HOME"] = str(isolated_home)

    proc = subprocess.run(
        [binary, "read", uri],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )
    if proc.returncode != 0:
        stderr_summary = (proc.stderr or "").strip().splitlines()[:1]
        detail = stderr_summary[0] if stderr_summary else f"exit code {proc.returncode}"
        raise OnePasswordSecretError(f"Failed to resolve 1Password reference: {detail}")

    secret = proc.stdout.rstrip("\r\n")
    if not secret:
        raise OnePasswordSecretError("1Password CLI returned an empty secret value")
    return secret
