"""Filesystem permission guards, atomic writers, path safety, and secret redaction."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Mapping
from typing import Any, Iterable

REDACTED = "[REDACTED]"


class SecurityError(RuntimeError):
    """Base error for security boundary violations."""


class SecretLeakError(SecurityError):
    """Raised when unredacted secret material is detected before persistence."""


class PathSafetyError(SecurityError):
    """Raised when a relative path escapes the workspace or touches forbidden git internals."""


_API_PREFIX_PATTERN = re.compile(
    r"\b(?:"
    + "|".join(
        [
            r"s" + r"k-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_\-]{16,}",
            r"gh[pousr]_[A-Za-z0-9]{20,}",
            r"github_pat_[A-Za-z0-9_]{22,}",
            r"xox[baprs]-[A-Za-z0-9\-]{16,}",
            r"AIza[0-9A-Za-z_\-]{30,}",
        ]
    )
    + r")\b"
)
_BEARER_PATTERN = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._\-+/=]{16,}")
_PRIVATE_KEY_PATTERN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")


class SecretRegistry:
    """Thread-safe in-memory registry of resolved runtime secrets to redact/block."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._secrets: set[str] = set()

    def register(self, secret_value: str) -> None:
        cleaned = secret_value.strip()
        if len(cleaned) >= 6:
            with self._lock:
                self._secrets.add(cleaned)

    def snapshot(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._secrets, key=len, reverse=True))

    def clear(self) -> None:
        with self._lock:
            self._secrets.clear()


GLOBAL_SECRET_REGISTRY = SecretRegistry()


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_json(value: Any) -> str:
    return sha256_bytes(canonical_json(value).encode("utf-8"))


def ensure_secure_dir(path: str | os.PathLike[str], mode: int = 0o700) -> Path:
    target = Path(path)
    try:
        current = target.stat().st_mode
    except FileNotFoundError:
        target.mkdir(mode=mode, parents=True, exist_ok=True)
    else:
        if not stat.S_ISDIR(current):
            raise FileExistsError(target)
        if stat.S_IMODE(current) == mode:
            return target
    os.chmod(target, mode)
    return target


def ensure_secure_file(path: str | os.PathLike[str], mode: int = 0o600) -> Path:
    target = Path(path)
    if target.exists() and not target.is_symlink():
        os.chmod(target, mode)
    return target


def _may_have_token(text: str) -> bool:
    # Match every prefix in _API_PREFIX_PATTERN before scanning word boundaries.
    return ("sk-" in text or "xox" in text or "AIza" in text or
            "github_pat_" in text or
            ("gh" in text and any(p in text for p in ("ghp_", "gho_", "ghu_", "ghs_", "ghr_"))))


def find_secret_matches(text: str, extra_secrets: Iterable[str] = ()) -> list[str]:
    reasons: list[str] = []
    # Skip expensive Unicode boundary scans on large, ordinary audit snapshots.
    if _may_have_token(text) and _API_PREFIX_PATTERN.search(text):
        reasons.append("matched_api_token_pattern")
    if b"bearer" in text.encode("utf-8", "surrogatepass").lower() and _BEARER_PATTERN.search(text):
        reasons.append("matched_bearer_token")
    if _PRIVATE_KEY_PATTERN.search(text):
        reasons.append("matched_private_key_header")

    known = set(GLOBAL_SECRET_REGISTRY.snapshot())
    for item in extra_secrets:
        if item and len(item.strip()) >= 6:
            known.add(item.strip())
    for secret in known:
        if secret in text:
            reasons.append("matched_registered_runtime_secret")
            break
    return reasons


def assert_no_secret_literals(
    text: str,
    context: str = "artifact",
    extra_secrets: Iterable[str] = (),
) -> None:
    reasons = find_secret_matches(text, extra_secrets=extra_secrets)
    if reasons:
        joined = ", ".join(reasons)
        raise SecretLeakError(f"Refusing to persist {context}: secret material detected ({joined})")


def sanitize_text(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Mask known runtime secrets and high-confidence token patterns in log/event output."""
    return _mask_text(text, _known_secrets(extra_secrets))


def _known_secrets(extra_secrets: Iterable[str]) -> tuple[str, ...]:
    if not extra_secrets:
        return GLOBAL_SECRET_REGISTRY.snapshot()
    known = set(GLOBAL_SECRET_REGISTRY.snapshot())
    known.update(item.strip() for item in extra_secrets if item and len(item.strip()) >= 6)
    return tuple(sorted(known, key=len, reverse=True))


def _mask_text(text: str, secrets: tuple[str, ...]) -> str:
    result = text
    for secret in secrets:
        result = result.replace(secret, REDACTED)
    # No built-in token pattern can match a string shorter than 16 characters.
    if len(result) < 16:
        return result
    if _may_have_token(result):
        result = _API_PREFIX_PATTERN.sub(REDACTED, result)
    if "bearer" in result.lower():
        result = _BEARER_PATTERN.sub(r"\1" + REDACTED, result)
    if "-----BEGIN " in result:
        result = _PRIVATE_KEY_PATTERN.sub(REDACTED, result)
    return result


def sanitize_mapping(payload: Mapping[str, Any], extra_secrets: Iterable[str] = ()) -> dict[str, Any]:
    """Recursively sanitize strings inside a JSON-compatible mapping."""
    # One consistent registry snapshot per payload, not one lock per leaf.
    secrets = _known_secrets(extra_secrets)
    masked: dict[str, str] = {}

    def _walk(node: Any) -> Any:
        kind = type(node)
        if kind is str:
            if node not in masked:
                masked[node] = _mask_text(node, secrets)
            return masked[node]
        if kind is dict:
            return {str(k): _walk(v) for k, v in node.items()}
        if kind is list or kind is tuple:
            return [_walk(item) for item in node]
        if node is None or kind is int or kind is float or kind is bool:
            return node
        if isinstance(node, str):
            return _mask_text(node, secrets)
        if isinstance(node, Mapping):
            return {str(k): _walk(v) for k, v in node.items()}
        if isinstance(node, (list, tuple)):
            return [_walk(item) for item in node]
        return node

    return _walk(dict(payload))


def assert_safe_relative_paths(paths: Iterable[str]) -> tuple[str, ...]:
    """Ensure changed file paths stay strictly inside the workspace root."""
    validated: list[str] = []
    for raw in paths:
        norm = raw.strip().replace("\\", "/")
        if not norm:
            continue
        candidate = Path(norm)
        if candidate.is_absolute() or norm.startswith("/"):
            raise PathSafetyError(f"Absolute path forbidden in workspace artifact: {raw!r}")
        parts = candidate.parts
        if ".." in parts:
            raise PathSafetyError(f"Parent traversal forbidden in workspace artifact: {raw!r}")
        if parts and parts[0] == ".git":
            raise PathSafetyError(f"Direct .git metadata mutation forbidden: {raw!r}")
        validated.append(norm)
    return tuple(validated)


def atomic_write_bytes(path: str | os.PathLike[str], data: bytes, mode: int = 0o600) -> Path:
    target = Path(path)
    ensure_secure_dir(target.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
        # The renamed inode already has the requested mode from fchmod.
        return target
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def atomic_write_text(
    path: str | os.PathLike[str],
    text: str,
    *,
    mode: int = 0o600,
    check_secrets: bool = True,
    context: str | None = None,
) -> Path:
    if check_secrets:
        assert_no_secret_literals(text, context=context or str(path))
    return atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def atomic_write_json(
    path: str | os.PathLike[str],
    payload: Any,
    *,
    indent: int | None = 2,
    mode: int = 0o600,
) -> Path:
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=indent) + "\n"
    assert_no_secret_literals(serialized, context=str(path))
    return atomic_write_text(path, serialized, mode=mode, check_secrets=False)


def verify_mode_0600(path: str | os.PathLike[str]) -> bool:
    st = os.stat(path)
    return stat.S_IMODE(st.st_mode) == 0o600
