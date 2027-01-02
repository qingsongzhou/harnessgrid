"""Dynamic local harness discovery and pattern-based capability profiling."""

from __future__ import annotations

import fnmatch
import functools
import json
import os
import re
import shutil
import subprocess
import threading
import time
import tomllib
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..config import AccountConfig, GridConfig
from ..contracts import (
    CostMode,
    HarnessAdapter,
    HysteresisState,
    ModelTier,
    QuotaFreshness,
    QuotaSnapshot,
    QuotaSource,
    QuotaTier,
    RouteSpec,
)
from .state_db import StateDB

QUOTA_SOFT_TTL_SECONDS = 180
QUOTA_HARD_TTL_SECONDS = 900
QUOTA_CRITICAL_FRACTION = 0.01
QUOTA_HYSTERESIS_DEGRADE_THRESHOLD = 0.20
QUOTA_HYSTERESIS_RECOVER_THRESHOLD = 0.30
QUOTA_PROBE_DEFAULT_TIMEOUT = 2.0


@dataclass(frozen=True)
class CapabilityRule:
    pattern: str
    family: str
    tier: ModelTier
    capabilities: tuple[str, ...]


DEFAULT_FALLBACK_CAPABILITIES = ("reasoning", "backend_code", "verification", "fast_edit")

DEFAULT_HARNESS_MODELS: dict[str, tuple[str, ...]] = {
    "codex": ("gpt-6.2-sol", "gpt-6.3-astra", "gpt-5.6-luna"),
    "antigravity": ("gemini-4-carbon", "gemini-4-neon"),
    "claude-code": ("claude-sonnet-4-6",),
    "dsh": ("profile-default",),
    "grok": ("grok-4.7",),
    "opencode": ("default",),
}

HARNESS_SUPPORTS_MODEL_SELECTION: dict[str, bool] = {
    "dsh": False,
}


def harness_supports_model_selection(harness: str) -> bool:
    """Return False when a harness CLI has no per-invocation model flag (uses local profile config)."""
    return HARNESS_SUPPORTS_MODEL_SELECTION.get(harness.strip().lower(), True)

HARNESS_BINARIES: dict[str, tuple[str, ...]] = {
    "codex": ("codex",),
    "antigravity": ("agy",),
    "claude-code": ("claude",),
    "dsh": ("dsh", "dsh-tui"),
    "grok": ("grok",),
    "opencode": ("opencode",),
}

HARNESS_DEFAULT_FAMILY: dict[str, str] = {
    "codex": "openai",
    "antigravity": "gemini",
    "claude-code": "anthropic",
    "dsh": "deepseek",
    "grok": "xai",
    "opencode": "generic",
}


@functools.lru_cache(maxsize=8)
def _load_capability_rules_cached(resolved_path: str, mtime_ns: int) -> tuple[CapabilityRule, ...]:
    data = tomllib.loads(Path(resolved_path).read_text(encoding="utf-8"))
    rules: list[CapabilityRule] = []
    for item in data.get("rules", []):
        rules.append(
            CapabilityRule(
                pattern=str(item["pattern"]).lower(),
                family=str(item.get("family", "")).lower(),
                tier=ModelTier(str(item.get("tier", "balanced"))),
                capabilities=tuple(str(c) for c in item.get("capabilities", DEFAULT_FALLBACK_CAPABILITIES)),
            )
        )
    return tuple(rules)


_DEFAULT_RULES = Path(__file__).resolve().parent / "capability_rules.toml"


def load_capability_rules(rules_path: Path | None = None) -> tuple[CapabilityRule, ...]:
    path = rules_path.resolve() if rules_path else _DEFAULT_RULES
    if not path.is_file():
        return ()
    st = path.stat()
    return _load_capability_rules_cached(str(path), st.st_mtime_ns)


def infer_family(model_name: str, *, fallback_family: str = "generic") -> str:
    lower = model_name.lower()
    if lower.startswith("gemini"):
        return "gemini"
    if lower.startswith(("gpt-", "o1", "o3", "o4", "codex")):
        return "openai"
    if lower.startswith("claude"):
        return "anthropic"
    if lower.startswith("deepseek"):
        return "deepseek"
    if lower.startswith("grok"):
        return "xai"
    if lower.startswith(("glm-", "kimi-", "minimax", "doubao", "qwen")):
        return lower.split("-", 1)[0]
    return fallback_family or "generic"


def profile_model(
    model_name: str,
    *,
    account_family: str = "",
    rules: Sequence[CapabilityRule] | None = None,
) -> tuple[str, ModelTier, tuple[str, ...]]:
    """Map any model name (including unseen future models) to (family, tier, capabilities)."""
    active_rules = rules if rules is not None else load_capability_rules()
    return _profile_with_rules(model_name, account_family, tuple(active_rules))


@functools.lru_cache(maxsize=256)
def _profile_with_rules(
    model_name: str, account_family: str, active_rules: tuple[CapabilityRule, ...],
) -> tuple[str, ModelTier, tuple[str, ...]]:
    lower = model_name.lower()
    inferred_fam = infer_family(model_name, fallback_family="generic")
    recognized_fam = "" if inferred_fam == "generic" else inferred_fam

    for rule in active_rules:
        if fnmatch.fnmatch(lower, rule.pattern):
            fam = rule.family or recognized_fam or account_family or "generic"
            return fam, rule.tier, rule.capabilities

    return recognized_fam or account_family or "generic", ModelTier.BALANCED, DEFAULT_FALLBACK_CAPABILITIES


OFFICIAL_QUOTA_DOC_SOURCES: dict[str, tuple[str, ...]] = {
    "antigravity": (
        "https://antigravity.google/docs/plans.md",
        "https://antigravity.google/docs/models.md",
    ),
}


def _fraction(value: Any) -> float | None:
    if type(value) in (int, float) and 0 <= value <= 1:
        return float(value)
    return None


def normalize_quota_windows(items: Any) -> list[dict[str, Any]]:
    result = []
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, Mapping):
            continue
        def count(name: str) -> int | None:
            value = item.get(name)
            return value if type(value) is int and value >= 0 else None

        tokens, used, total = count("remaining_tokens"), count("used_tokens"), count("total_tokens")
        # Only infer counts from exact token limits, never from rounded percentages.
        # A lagging "remaining" field must never reopen a fully used pool.
        if total is not None and (used is not None or total == 0):
            available = max(0, total - (used or 0))
            tokens = available if tokens is None else min(tokens, available)
        if total and used is None and tokens is not None and tokens <= total:
            used = total - tokens
        left = _fraction(item.get("remaining_fraction"))
        if total and tokens is not None and tokens <= total:
            left = min(1 if left is None else left, tokens / total)
        reset = item.get("reset_time")
        result.append({
            "window": str(item.get("window") or item.get("id") or "—")[:64],
            "remaining_fraction": 0.0 if tokens == 0 else left,
            "remaining_tokens": tokens,
            **({"used_tokens": used} if used is not None else {}),
            **({"total_tokens": total} if total is not None else {}),
            "reset_time": reset if _parse_iso_utc(reset) else None,
        })
    return result


def _summary(windows: list[dict[str, Any]], bucket: Mapping[str, Any] | None = None) -> dict[str, Any]:
    known = [w for w in windows if w["remaining_fraction"] is not None]
    if bucket and (remaining := _fraction(bucket.get("min_remaining"))) is not None:
        known.append({"remaining_fraction": remaining, "reset_time": bucket.get("reset_time")})
    tightest = min(known, key=lambda w: w["remaining_fraction"], default={})
    return {"windows": windows, "min_remaining": tightest.get("remaining_fraction"),
            "reset_time": tightest.get("reset_time")}


def parse_agy_usage_json(raw_text: str) -> dict[str, dict[str, Any]]:
    """Parse `agy usage --json` output into normalized per-pool remaining quota fractions.

    Returns a dict keyed by pool ('gemini' and/or 'third_party') containing:
      - min_remaining: float in [0.0, 1.0] across 5h and weekly windows
      - reset_time: ISO-8601 reset timestamp of the tightest bucket (or None)
      - models_hint: raw group description string
    """
    if not raw_text or not raw_text.strip():
        return {}
    try:
        payload = json.loads(raw_text)
    except ValueError:
        return {}
    command = payload.get("command") if isinstance(payload, dict) else None
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return {}
    parsed: dict[str, dict[str, Any]] = {}
    for grp in groups:
        if not isinstance(grp, Mapping):
            continue
        gname = str(grp.get("name", "")).strip().lower()
        desc = str(grp.get("description", ""))
        buckets = grp.get("buckets") or []
        if not isinstance(buckets, list) or not buckets:
            continue
        pool_key = "gemini" if "gemini" in gname else ("third_party" if ("claude" in gname or "gpt" in gname or "3p" in gname) else gname)
        windows = parsed.get(pool_key, {}).get("windows", []) + normalize_quota_windows(buckets)
        if windows:
            parsed[pool_key] = {**_summary(windows), "models_hint": desc[:240]}
    return parsed


def parse_official_quota_docs(harness: str, markdown_texts: Sequence[str]) -> dict[str, Any]:
    """Extract native shared-pool vs third-party partner model rules from official docs markdown."""
    joined = "\n".join(markdown_texts)
    lower = joined.lower()
    if harness == "antigravity":
        has_shared_gemini = "shared gemini quota" in lower or "frontier gemini models" in lower
        has_separate_3p = "third-party" in lower or "claude" in lower
        native_families = ["gemini"] if has_shared_gemini else ["gemini"]
        scarce_families = ["anthropic", "openai"] if has_separate_3p else ["anthropic", "openai"]
        return {
            "harness": "antigravity",
            "native_abundant_families": native_families,
            "partner_scarce_families": scarce_families,
            "supports_live_usage_cli": "agy usage" in lower,
        }
    return {"harness": harness}


def refresh_official_quota_profiles(
    state_dir: Path | None = None,
    *,
    timeout: float = 4.0,
    fetcher: Any = None,
) -> dict[str, Any]:
    """Fetch official public quota documentation (zero auth, stdlib urllib) and cache extracted rules."""
    profiles: dict[str, Any] = {}
    for harness, urls in OFFICIAL_QUOTA_DOC_SOURCES.items():
        texts: list[str] = []
        for url in urls:
            try:
                if fetcher is not None:
                    body = fetcher(url, timeout)
                else:
                    req = urllib.request.Request(url, headers={"User-Agent": "HarnessGrid-QuotaProbe/1.0"})
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        body = resp.read(262144).decode("utf-8", errors="replace")
                if body:
                    texts.append(body)
            except (OSError, urllib.error.URLError, ValueError):
                continue
        if texts:
            profiles[harness] = parse_official_quota_docs(harness, texts)
    result = {"updated_at": int(time.time()), "profiles": profiles}
    if state_dir is not None and profiles:
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "official_quota_profiles.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass
    return result


def load_cached_official_quota_profiles(state_dir: Path | None) -> dict[str, Any]:
    if state_dir is None:
        return {}
    path = state_dir / "official_quota_profiles.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return dict(data.get("profiles") or {}) if isinstance(data, Mapping) else {}
    except (OSError, ValueError):
        return {}


def resolve_quota_pool_id(
    *,
    harness: str,
    account_id: str,
    model_name: str,
    model_family: str,
    cost_mode: CostMode,
) -> str:
    """Deterministic shared quota pool identifier: {harness}:{account_id}:{pool}."""
    h_key = harness.strip().lower() or "generic"
    acc_key = account_id.strip() or "default"
    if cost_mode == CostMode.METERED_API:
        return f"{h_key}:{acc_key}:metered"
    m_fam = model_family.strip().lower()
    lower = model_name.strip().lower()
    if h_key == "antigravity":
        pool = "gemini" if m_fam == "gemini" else "third_party"
    elif h_key == "grok":
        pool = "native" if m_fam == "xai" else "third_party"
    elif h_key == "claude-code":
        if "opus" in lower:
            pool = "opus"
        elif "haiku" in lower:
            pool = "haiku"
        else:
            pool = "sonnet"
    else:
        pool = "default"
    return f"{h_key}:{acc_key}:{pool}"


def _parse_iso_utc(ts_str: str | None) -> datetime | None:
    if not ts_str or not isinstance(ts_str, str):
        return None
    raw = ts_str.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def compute_quota_freshness(
    observed_at: str | int | float | None,
    *,
    now_dt: datetime | None = None,
    soft_ttl: int = QUOTA_SOFT_TTL_SECONDS,
    hard_ttl: int = QUOTA_HARD_TTL_SECONDS,
) -> tuple[str, str | None]:
    """Compute freshness ('fresh' | 'stale' | 'unknown') and normalized ISO observed_at."""
    ref = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    obs_dt: datetime | None = None
    if isinstance(observed_at, (int, float)):
        try:
            obs_dt = datetime.fromtimestamp(float(observed_at), tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return QuotaFreshness.UNKNOWN.value, None
    elif isinstance(observed_at, str):
        obs_dt = _parse_iso_utc(observed_at)
    if obs_dt is None:
        return QuotaFreshness.UNKNOWN.value, None
    age = (ref - obs_dt).total_seconds()
    # Reject grossly future timestamps (> 5 min clock skew) or hard-expired samples
    if age < -300 or age > hard_ttl:
        return QuotaFreshness.UNKNOWN.value, obs_dt.isoformat(timespec="seconds")
    if age <= soft_ttl:
        return QuotaFreshness.FRESH.value, obs_dt.isoformat(timespec="seconds")
    return QuotaFreshness.STALE.value, obs_dt.isoformat(timespec="seconds")


def read_cached_live_quota_usage(
    state_dir: Path | None,
    *,
    now_dt: datetime | None = None,
    hard_ttl: int = QUOTA_HARD_TTL_SECONDS,
) -> dict[str, dict[str, Any]]:
    """Pure local cache read (zero subprocess, zero HTTP). Malformed or expired files degrade safely."""
    if state_dir is None:
        return {}
    cache_path = state_dir / "live_quota_usage.json"
    if not cache_path.is_file():
        return {}
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(cached, Mapping):
        return {}
    updated_at = cached.get("observed_at") or cached.get("updated_at")
    freshness, obs_iso = compute_quota_freshness(updated_at, now_dt=now_dt, hard_ttl=hard_ttl)
    snap = cached.get("harnesses")
    if not isinstance(snap, Mapping):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for h_name, pools in snap.items():
        if not isinstance(pools, Mapping):
            continue
        h_out: dict[str, Any] = {}
        for p_key, bucket in pools.items():
            if not isinstance(bucket, Mapping):
                continue
            b_obs = bucket.get("observed_at") or obs_iso or updated_at
            b_fresh, b_iso = compute_quota_freshness(b_obs, now_dt=now_dt, hard_ttl=hard_ttl)
            rem = bucket.get("min_remaining")
            rem_f = _fraction(rem)
            windows = normalize_quota_windows(bucket.get("windows"))
            h_out[str(p_key)] = {
                "min_remaining": rem_f,
                "reset_time": bucket.get("reset_time") if isinstance(bucket.get("reset_time"), str) else None,
                **(_summary(windows, bucket) if windows else {}),
                "models_hint": str(bucket.get("models_hint", ""))[:240],
                "observed_at": b_iso,
                "freshness": b_fresh if b_obs is not None else freshness,
            }
        if h_out:
            out[str(h_name)] = h_out
    return out


_cache_lock = threading.Lock()


def _merge_usage(state_dir, result, now_dt):
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "live_quota_usage.json"
    with _cache_lock, path.with_suffix(".lock").open("a") as lock:
        if os.name == "posix":
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        cached = read_cached_live_quota_usage(state_dir, now_dt=now_dt)
        for harness, pools in result.items():
            cached.setdefault(harness, {}).update(pools)
        payload = {"updated_at": int(now_dt.timestamp()), "observed_at": now_dt.isoformat(),
                   "harnesses": cached}
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, path)
        return cached


def _subscription_probe(harness, timeout):
    from .subscription_usage import read_codex, read_grok
    pool, reader = {"codex": ("default", read_codex), "grok": ("native", read_grok)}[harness]
    windows = reader(timeout)
    if windows:
        return {harness: {pool: {**_summary(windows), "observed_at": datetime.now(timezone.utc).isoformat()}}}


class AsyncQuotaProbeManager:
    """Asynchronous background quota probe with per-pool deduplication, timeout, and exponential backoff."""

    def __init__(self, *, base_backoff_seconds: float = 15.0, max_backoff_seconds: float = 300.0) -> None:
        self._lock = threading.Lock()
        self._inflight: dict[str, threading.Event] = {}
        self._failures: dict[str, int] = {}
        self._next_retry_at: dict[str, float] = {}
        self._base_backoff = base_backoff_seconds
        self._max_backoff = max_backoff_seconds

    def is_in_backoff(self, pool_key: str, *, now_mono: float | None = None) -> bool:
        ref = time.monotonic() if now_mono is None else now_mono
        with self._lock:
            return ref < self._next_retry_at.get(pool_key, 0.0)

    def failure_count(self, pool_key: str) -> int:
        with self._lock:
            return self._failures.get(pool_key, 0)

    def reset_backoff(self, pool_key: str) -> None:
        with self._lock:
            self._failures.pop(pool_key, None)
            self._next_retry_at.pop(pool_key, None)

    def _run_probe(
        self,
        pool_key: str,
        state_dir: Path | None,
        probe_fn: Callable[[float], dict[str, dict[str, Any]] | None],
        timeout: float,
        done_event: threading.Event,
    ) -> None:
        succeeded = False
        try:
            result = probe_fn(timeout)
            if isinstance(result, Mapping) and result:
                succeeded = True
                if state_dir is not None:
                    _merge_usage(state_dir, result, datetime.now(timezone.utc))
        except Exception:
            succeeded = False
        finally:
            with self._lock:
                self._inflight.pop(pool_key, None)
                if succeeded:
                    self._failures.pop(pool_key, None)
                    self._next_retry_at.pop(pool_key, None)
                else:
                    fails = self._failures.get(pool_key, 0) + 1
                    self._failures[pool_key] = fails
                    delay = min(self._max_backoff, self._base_backoff * (2 ** (fails - 1)))
                    self._next_retry_at[pool_key] = time.monotonic() + delay
            done_event.set()

    @staticmethod
    def _default_agy_probe(timeout: float) -> dict[str, dict[str, Any]] | None:
        agy_bin = shutil.which("agy")
        if not agy_bin:
            return None
        try:
            proc = subprocess.run(
                [agy_bin, "usage", "--json"],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                parsed = parse_agy_usage_json(proc.stdout)
                if parsed:
                    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    for v in parsed.values():
                        v["observed_at"] = now_iso
                    return {"antigravity": parsed}
        except (OSError, subprocess.SubprocessError):
            return None
        return None

    def schedule_probe(
        self,
        pool_key: str,
        state_dir: Path | None = None,
        *,
        probe_fn: Callable[[float], dict[str, dict[str, Any]] | None] | None = None,
        timeout: float = 15.0,
    ) -> bool:
        """Schedule a non-blocking background probe, deduplicated per pool_key with failure backoff."""
        now_mono = time.monotonic()
        with self._lock:
            if pool_key in self._inflight:
                return False
            if now_mono < self._next_retry_at.get(pool_key, 0.0):
                return False
            done_event = threading.Event()
            self._inflight[pool_key] = done_event
        fn = probe_fn or self._default_agy_probe
        if probe_fn is None and pool_key in ("codex", "grok"):
            fn = functools.partial(_subscription_probe, pool_key)
        th = threading.Thread(
            target=self._run_probe,
            args=(pool_key, state_dir, fn, timeout, done_event),
            daemon=True,
            name=f"hgrid-quota-probe-{pool_key}",
        )
        th.start()
        return True

    def wait_for_pool(self, pool_key: str, timeout: float = 5.0) -> bool:
        with self._lock:
            ev = self._inflight.get(pool_key)
        if ev is None:
            return True
        return ev.wait(timeout)


GLOBAL_QUOTA_PROBE_MANAGER = AsyncQuotaProbeManager()


def probe_live_quota_usage(
    state_dir: Path | None = None,
    *,
    ttl_seconds: int = QUOTA_SOFT_TTL_SECONDS,
    allow_exec: bool = True,
    timeout: float = QUOTA_PROBE_DEFAULT_TIMEOUT,
    now_dt: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Read cached or zero-token CLI live quota snapshots (e.g. `agy usage --json`)."""
    cache_path = (state_dir / "live_quota_usage.json") if state_dir is not None else None
    ref = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if cache_path is not None and cache_path.is_file():
        cached_map = read_cached_live_quota_usage(state_dir, now_dt=ref)
        if cached_map:
            # Return immediately if within ttl_seconds or if exec is disallowed
            if not allow_exec:
                return cached_map
            try:
                raw_obj = json.loads(cache_path.read_text(encoding="utf-8"))
                obs = raw_obj.get("observed_at") or raw_obj.get("updated_at")
                freshness, _ = compute_quota_freshness(obs, now_dt=ref, soft_ttl=ttl_seconds)
                if freshness == QuotaFreshness.FRESH.value:
                    return cached_map
            except (OSError, ValueError):
                pass
    if not allow_exec:
        return {}
    harnesses_usage: dict[str, dict[str, Any]] = {}
    agy_bin = shutil.which("agy")
    now_iso = ref.isoformat(timespec="seconds")
    if agy_bin:
        try:
            proc = subprocess.run(
                [agy_bin, "usage", "--json"],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                parsed = parse_agy_usage_json(proc.stdout)
                if parsed:
                    for v in parsed.values():
                        v["observed_at"] = now_iso
                        v["freshness"] = QuotaFreshness.FRESH.value
                    harnesses_usage["antigravity"] = parsed
        except (OSError, subprocess.SubprocessError):
            pass
    if cache_path is not None and harnesses_usage:
        try:
            harnesses_usage = _merge_usage(state_dir, harnesses_usage, ref)
        except OSError:
            pass
    return harnesses_usage


def resolve_static_quota_tier(
    *,
    harness: str,
    account_family: str,
    model_name: str,
    model_family: str,
    model_tier: ModelTier,
    cost_mode: CostMode,
    official_profiles: Mapping[str, Any] | None = None,
    user_overrides: Mapping[str, str] | None = None,
) -> tuple[QuotaTier, str]:
    """Determine baseline static quota tier + source ('user_override' | 'static_rule')."""
    if cost_mode == CostMode.METERED_API:
        return QuotaTier.STANDARD, QuotaSource.STATIC_RULE.value

    # User static tier override (account-level model_quotas). Never overrides cooldown/exhaustion/auth.
    if user_overrides:
        lower_model = model_name.strip().lower()
        for pat, tier_str in user_overrides.items():
            pat_l = str(pat).strip().lower()
            if pat_l == lower_model or (pat_l != "*" and fnmatch.fnmatch(lower_model, pat_l)):
                if str(tier_str).strip().lower() in {"abundant", "standard", "scarce"}:
                    return QuotaTier(str(tier_str).strip().lower()), QuotaSource.USER_OVERRIDE.value
        if "*" in user_overrides:
            val = str(user_overrides["*"]).strip().lower()
            if val in {"abundant", "standard", "scarce"}:
                return QuotaTier(val), QuotaSource.USER_OVERRIDE.value

    h_key = harness.strip().lower()
    if h_key == "mock":
        return QuotaTier.STANDARD, QuotaSource.STATIC_RULE.value

    native_fam = HARNESS_DEFAULT_FAMILY.get(h_key) or account_family.strip().lower() or "generic"
    m_fam = model_family.strip().lower()
    lower = model_name.strip().lower()

    doc_prof = (official_profiles or {}).get(h_key)
    if isinstance(doc_prof, Mapping):
        scarce_fams = {str(x).lower() for x in (doc_prof.get("partner_scarce_families") or ())}
        abundant_fams = {str(x).lower() for x in (doc_prof.get("native_abundant_families") or ())}
        if m_fam in scarce_fams:
            return QuotaTier.SCARCE, QuotaSource.STATIC_RULE.value
        if m_fam in abundant_fams:
            return QuotaTier.ABUNDANT, QuotaSource.STATIC_RULE.value
        return QuotaTier.STANDARD, QuotaSource.STATIC_RULE.value

    if native_fam not in {"generic", ""} and m_fam not in {"generic", ""} and m_fam != native_fam:
        return QuotaTier.SCARCE, QuotaSource.STATIC_RULE.value
    if h_key in {"antigravity", "grok"}:
        return QuotaTier.ABUNDANT, QuotaSource.STATIC_RULE.value
    if h_key == "codex" or native_fam == "openai":
        if model_tier == ModelTier.ECONOMY_FAST or any(tok in lower for tok in ("-sol", "-mini", "-luna", "fast")):
            return QuotaTier.ABUNDANT, QuotaSource.STATIC_RULE.value
        return QuotaTier.STANDARD, QuotaSource.STATIC_RULE.value
    if h_key == "claude-code" or native_fam == "anthropic":
        if "opus" in lower:
            return QuotaTier.SCARCE, QuotaSource.STATIC_RULE.value
        if model_tier == ModelTier.ECONOMY_FAST or "haiku" in lower:
            return QuotaTier.ABUNDANT, QuotaSource.STATIC_RULE.value
        return QuotaTier.STANDARD, QuotaSource.STATIC_RULE.value
    return (
        (QuotaTier.ABUNDANT if model_tier == ModelTier.ECONOMY_FAST else QuotaTier.STANDARD),
        QuotaSource.STATIC_RULE.value,
    )


def evaluate_quota_snapshot(
    *,
    quota_pool_id: str,
    static_tier: QuotaTier,
    static_source: str,
    cost_mode: CostMode,
    live_bucket: Mapping[str, Any] | None = None,
    prior_pool_state: Mapping[str, Any] | None = None,
    active_cooldown: Mapping[str, Any] | None = None,
    now_dt: datetime | None = None,
) -> QuotaSnapshot:
    """Evaluate effective QuotaSnapshot with soft/hard TTL, hysteresis (20%/30%), and exhaustion/cooldown protection."""
    ref = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cooldown_until = str(active_cooldown["reset_at"]) if active_cooldown and active_cooldown.get("reset_at") else None

    if cost_mode == CostMode.METERED_API:
        return QuotaSnapshot(
            quota_pool_id=quota_pool_id,
            quota_tier=QuotaTier.STANDARD,
            static_tier=QuotaTier.STANDARD,
            quota_source=QuotaSource.STATIC_RULE.value,
            freshness=QuotaFreshness.UNKNOWN.value,
            cooldown_until=cooldown_until,
        )

    prior_hyst = str((prior_pool_state or {}).get("hysteresis_state") or HysteresisState.NORMAL.value)
    prior_exhausted = bool((prior_pool_state or {}).get("exhausted", False))
    prior_reset = (prior_pool_state or {}).get("reset_at")
    prior_reset_dt = _parse_iso_utc(prior_reset if isinstance(prior_reset, str) else None)
    prior_exhausted = prior_exhausted or (prior_pool_state or {}).get("remaining_fraction") == 0
    prior = prior_pool_state or {}
    previous = json.loads(prior.get("windows_json") or "[]")
    windows = normalize_quota_windows((live_bucket or {}).get("windows"))
    if windows:
        live_bucket = {**live_bucket, **_summary(windows, live_bucket)}

    # Extract live bucket fields
    rem_raw = live_bucket.get("min_remaining") if isinstance(live_bucket, Mapping) else None
    rem = _fraction(rem_raw)
    reset_at = live_bucket.get("reset_time") if isinstance(live_bucket, Mapping) and isinstance(live_bucket.get("reset_time"), str) else None
    obs_raw = live_bucket.get("observed_at") if isinstance(live_bucket, Mapping) else None
    if isinstance(live_bucket, Mapping) and live_bucket.get("freshness") in {
        QuotaFreshness.FRESH.value,
        QuotaFreshness.STALE.value,
        QuotaFreshness.UNKNOWN.value,
    } and obs_raw is None:
        freshness = str(live_bucket["freshness"])
        obs_iso = None
    elif obs_raw is not None:
        freshness, obs_iso = compute_quota_freshness(obs_raw, now_dt=ref)
    elif rem is not None:
        # Caller passed synthetic live_quota dict without observed_at (e.g. direct unit test)
        freshness = QuotaFreshness.FRESH.value
        obs_iso = ref.isoformat(timespec="seconds")
    else:
        freshness = QuotaFreshness.UNKNOWN.value
        obs_iso = None

    effective_tier = static_tier
    effective_source = static_source
    hyst_state = HysteresisState.NORMAL.value
    exhausted = False
    degrade_reason: str | None = None

    # An expired observation from a closed billing window cannot block the next
    # roster forever. Never infer positive headroom or discard a still-live cap.
    if active_cooldown is None:
        def closed_window(reset: str | None, observed: str | None, buckets: list[dict[str, Any]]) -> bool:
            end = _parse_iso_utc(reset)
            seen = _parse_iso_utc(observed)
            if not end or not seen or not seen < end <= ref:
                return False
            if compute_quota_freshness(observed, now_dt=ref)[0] != QuotaFreshness.UNKNOWN.value:
                return False
            return all(
                (limit := _parse_iso_utc(w.get("reset_time"))) and seen < limit <= ref
                for w in buckets if w.get("remaining_fraction") == 0
            )

        prior_left = _fraction(prior.get("remaining_fraction"))
        if (prior_exhausted or (prior_left is not None and prior_left <= QUOTA_CRITICAL_FRACTION)) and closed_window(
            prior_reset, prior.get("observed_at"), previous
        ):
            prior_exhausted = False
            degrade_reason = "expired_quota_window"
            prior_hyst = HysteresisState.NORMAL.value
        if closed_window(reset_at, obs_iso, windows):
            windows, reset_at = [], None

    latest_reading = None
    if prior_exhausted:
        observed = _parse_iso_utc(obs_iso)
        last = _parse_iso_utc(prior.get("observed_at"))
        # Duplicate labels (including unnamed windows) need complete evidence of recovery.
        required = Counter(w["window"] for w in previous)
        positive = Counter(w["window"] for w in windows if (w["remaining_fraction"] or 0) > 0)
        blocked = {w["window"] for w in previous if w["remaining_fraction"] == 0}
        incomplete = {key for key in blocked if positive[key] < required[key]}
        confirmed_window_recovery = bool(
            freshness == QuotaFreshness.FRESH.value
            and windows
            and rem is not None
            and rem > 0
            and not incomplete
            and (not previous or bool(blocked))
        )
        if (freshness != QuotaFreshness.FRESH.value or rem is None or not observed
                or (last and observed <= last)
                or (prior_reset_dt and observed < prior_reset_dt and rem > 0 and not confirmed_window_recovery)
                or (incomplete and rem > 0)):
            if observed and (not last or observed > last) and rem is not None and rem > 0:
                latest_reading = {
                    "remaining_fraction": rem, "observed_at": obs_iso, "freshness": freshness,
                    "windows": windows, "reset_time": reset_at,
                    "hold_reason": "awaiting_reset" if prior_reset_dt and observed < prior_reset_dt
                    else "unconfirmed_recovery",
                }
            rem, reset_at, obs_iso, windows = 0.0, prior_reset, prior.get("observed_at"), previous
            freshness, _ = compute_quota_freshness(obs_iso, now_dt=ref)
        elif rem == 0:
            counts = Counter(w["window"] for w in windows)
            still_zero = {w["window"] for w in windows if w["remaining_fraction"] == 0}
            missing = {key for key in incomplete if counts[key] < required[key] or key not in still_zero}
            windows = ([w for w in windows if w["window"] not in missing]
                       + [w for w in previous if w["window"] in missing])

    if freshness == QuotaFreshness.FRESH.value and rem is not None:
        effective_source = QuotaSource.LIVE_PROBE.value if static_source != QuotaSource.USER_OVERRIDE.value else static_source
        if rem <= 0.0:
            exhausted = True
            hyst_state = HysteresisState.EXHAUSTED.value
            effective_tier = QuotaTier.SCARCE
            degrade_reason = "quota_exhausted"
        elif rem < QUOTA_HYSTERESIS_DEGRADE_THRESHOLD:
            hyst_state = HysteresisState.DEGRADED.value
            effective_tier = QuotaTier.SCARCE
            degrade_reason = "quota_below_20pct"
        elif rem > QUOTA_HYSTERESIS_RECOVER_THRESHOLD:
            hyst_state = HysteresisState.NORMAL.value
            effective_tier = static_tier
        else:
            # Hysteresis deadband [20%, 30%]: preserve prior degraded/normal state
            if prior_hyst in {HysteresisState.DEGRADED.value, HysteresisState.EXHAUSTED.value}:
                hyst_state = HysteresisState.DEGRADED.value
                effective_tier = QuotaTier.SCARCE
                degrade_reason = "hysteresis_hold_degraded"
            else:
                hyst_state = HysteresisState.NORMAL.value
                effective_tier = static_tier
    elif freshness == QuotaFreshness.STALE.value:
        # Stale data may ONLY conservatively degrade or maintain prior degradation/exhaustion — NEVER upgrade!
        if (rem is not None and rem <= 0.0) or prior_exhausted:
            exhausted = True
            hyst_state = HysteresisState.EXHAUSTED.value
            effective_tier = QuotaTier.SCARCE
            degrade_reason = "stale_quota_exhausted"
        elif (rem is not None and rem < QUOTA_HYSTERESIS_DEGRADE_THRESHOLD) or prior_hyst in {
            HysteresisState.DEGRADED.value,
            HysteresisState.EXHAUSTED.value,
        }:
            hyst_state = HysteresisState.DEGRADED.value
            effective_tier = QuotaTier.SCARCE
            degrade_reason = "stale_conservative_degrade"
        else:
            hyst_state = HysteresisState.NORMAL.value
            effective_tier = static_tier
            degrade_reason = "stale_fallback_static"
    else:
        # UNKNOWN (expired > 900s, missing, malformed, probe error):
        # Fall back to static tier, NEVER clearing active known exhaustion or active cooldown!
        rem = None
        if prior_exhausted:
            exhausted = True
            hyst_state = HysteresisState.EXHAUSTED.value
            effective_tier = QuotaTier.SCARCE
            reset_at = reset_at or (str(prior_reset) if prior_reset else None)
            degrade_reason = "preserved_known_exhaustion"
        elif prior_hyst == HysteresisState.DEGRADED.value and active_cooldown is not None:
            hyst_state = HysteresisState.DEGRADED.value
            effective_tier = QuotaTier.SCARCE
            degrade_reason = "preserved_active_cooldown"
        else:
            hyst_state = HysteresisState.NORMAL.value
            effective_tier = static_tier
            effective_source = static_source

    # A cache timeout is not evidence of a refill. Preserve a known near-empty
    # window until its reset or a newer live reading, without inventing a zero.
    if freshness == QuotaFreshness.UNKNOWN.value and not exhausted:
        for left, end, observed, buckets in (
            (_fraction(rem_raw), reset_at, obs_iso, windows),
            (_fraction(prior.get("remaining_fraction")), prior_reset, prior.get("observed_at"), previous),
        ):
            until = _parse_iso_utc(end)
            if left is not None and 0 < left <= QUOTA_CRITICAL_FRACTION and until and until > ref:
                rem, reset_at, obs_iso, windows = left, end, observed, buckets
                effective_tier, hyst_state = QuotaTier.SCARCE, HysteresisState.DEGRADED.value
                degrade_reason = "quota_critical"
                break

    if active_cooldown is not None:
        cd_blocked = _parse_iso_utc(str(active_cooldown.get("blocked_at") or ""))
        obs_dt = _parse_iso_utc(obs_iso)
        if (
            not exhausted
            and active_cooldown.get("failure_class") == "quota_exhausted"
            and (
                freshness == QuotaFreshness.FRESH.value
                or (obs_dt is not None and (cd_blocked is None or obs_dt >= cd_blocked))
            )
        ):
            cooldown_until = None
        elif not degrade_reason:
            degrade_reason = "active_cooldown"

    return QuotaSnapshot(
        quota_pool_id=quota_pool_id,
        quota_tier=effective_tier,
        static_tier=static_tier,
        quota_source=effective_source,
        remaining_fraction=rem,
        observed_at=obs_iso,
        freshness=freshness,
        reset_at=reset_at,
        cooldown_until=cooldown_until,
        exhausted=exhausted,
        hysteresis_state=hyst_state,
        degrade_reason=degrade_reason,
        windows_json=json.dumps(windows, ensure_ascii=False) if windows else "[]",
        latest_reading=latest_reading,
    )


def infer_quota_tier(
    *,
    harness: str,
    account_family: str,
    model_name: str,
    model_family: str,
    model_tier: ModelTier,
    cost_mode: CostMode,
    official_profiles: Mapping[str, Any] | None = None,
    live_quota: Mapping[str, Mapping[str, Any]] | None = None,
    user_overrides: Mapping[str, str] | None = None,
    prior_pool_state: Mapping[str, Any] | None = None,
    active_cooldown: Mapping[str, Any] | None = None,
    now_dt: datetime | None = None,
) -> QuotaTier:
    """Auto-sense a subscription model's effective quota tier using static affinity, user overrides,
    freshness-checked live quota, and 20%/30% hysteresis.
    """
    static_tier, static_source = resolve_static_quota_tier(
        harness=harness,
        account_family=account_family,
        model_name=model_name,
        model_family=model_family,
        model_tier=model_tier,
        cost_mode=cost_mode,
        official_profiles=official_profiles,
        user_overrides=user_overrides,
    )
    h_key = harness.strip().lower()
    m_fam = model_family.strip().lower()
    live_bucket: Mapping[str, Any] | None = None
    h_live = (live_quota or {}).get(h_key)
    if isinstance(h_live, Mapping) and h_key == "antigravity":
        pool_key = "gemini" if m_fam == "gemini" else "third_party"
        b = h_live.get(pool_key)
        if isinstance(b, Mapping):
            live_bucket = b
    pool_id = resolve_quota_pool_id(
        harness=harness,
        account_id=account_family or h_key,
        model_name=model_name,
        model_family=model_family,
        cost_mode=cost_mode,
    )
    snap = evaluate_quota_snapshot(
        quota_pool_id=pool_id,
        static_tier=static_tier,
        static_source=static_source,
        cost_mode=cost_mode,
        live_bucket=live_bucket,
        prior_pool_state=prior_pool_state,
        active_cooldown=active_cooldown,
        now_dt=now_dt,
    )
    return snap.quota_tier


def _sanitize_home(path_str: str) -> str:
    home = str(Path.home())
    if path_str == home or path_str.startswith(home + os.sep):
        return "~" + path_str[len(home):]
    return path_str


def _find_broken_symlink(name: str) -> tuple[str, str] | None:
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        candidate = os.path.join(entry, name)
        if os.path.islink(candidate) and not os.path.exists(candidate):
            return _sanitize_home(candidate), _sanitize_home(os.path.realpath(candidate))
    return None


def _probe_binary(names: Sequence[str], *, versions: bool = True) -> dict[str, Any]:
    broken: tuple[str, str] | None = None
    for name in names:
        located = shutil.which(name)
        if located:
            if not versions:
                return {"installed": True, "binary": located, "version": ""}
            version_text = ""
            try:
                proc = subprocess.run(
                    [located, "--version"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                first = (proc.stdout or proc.stderr or "").strip().splitlines()
                version_text = first[0][:120] if first else ""
            except (OSError, subprocess.SubprocessError):
                version_text = ""
            return {"installed": True, "binary": located, "version": version_text}
        if broken is None:
            broken = _find_broken_symlink(name)
    if broken is not None:
        return {
            "installed": False,
            "binary": None,
            "version": "",
            "issue": "broken_symlink",
            "broken_path": broken[0],
            "broken_target": broken[1],
        }
    return {"installed": False, "binary": None, "version": ""}


def parse_grok_models_output(text: str) -> list[str]:
    """Parse `grok models` stdout into a clean deduplicated list of selectable model IDs."""
    models: list[str] = []
    seen: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or not (line.startswith("- ") or line.startswith("* ")):
            continue
        token = line[2:].strip().split()[0] if line[2:].strip() else ""
        if not token or token == "default":
            continue
        if token not in seen:
            seen.add(token)
            models.append(token)
    return models


def _codex_models() -> list[str]:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    try:
        cache = json.loads((home / "models_cache.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = cache.get("models") if isinstance(cache, dict) else None
    if not isinstance(entries, list):
        return []
    models = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("visibility", "list") != "list":
            continue
        slug = entry.get("slug")
        if isinstance(slug, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", slug):
            models.append(slug)
    return list(dict.fromkeys(models))


def discover_live_models(harness: str, *, timeout: int = 8) -> dict[str, Any]:
    """Query a local CLI harness for its live available model list (zero LLM tokens)."""
    harness_key = harness.strip().lower()
    if not harness_supports_model_selection(harness_key):
        return {
            "supported": False,
            "supports_model_selection": False,
            "ok": True,
            "source": "cli_profile_default",
            "models": list(DEFAULT_HARNESS_MODELS.get(harness_key, ("profile-default",))),
            "error": None,
        }
    if harness_key == "codex":
        models = _codex_models()
        if models:
            return {
                "supported": True,
                "supports_model_selection": True,
                "ok": True,
                "source": "codex_cache",
                "models": models,
                "error": None,
            }
    if harness_key == "grok":
        binary = _probe_binary(HARNESS_BINARIES.get("grok", ("grok",))).get("binary")
        if not binary:
            return {
                "supported": True,
                "supports_model_selection": True,
                "ok": False,
                "source": "cli_live",
                "models": [],
                "error": "binary_not_found",
            }
        try:
            proc = subprocess.run(
                [binary, "models"],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            parsed = parse_grok_models_output(proc.stdout or "")
            return {
                "supported": True,
                "supports_model_selection": True,
                "ok": proc.returncode == 0 and bool(parsed),
                "source": "cli_live",
                "models": parsed,
                "error": None if parsed else (proc.stderr.strip()[:160] or "empty_model_list"),
            }
        except (OSError, subprocess.SubprocessError) as exc:
            return {
                "supported": True,
                "supports_model_selection": True,
                "ok": False,
                "source": "cli_live",
                "models": [],
                "error": str(exc)[:160],
            }

    fallback = list(DEFAULT_HARNESS_MODELS.get(harness_key, ()))
    return {
        "supported": False,
        "supports_model_selection": True,
        "ok": True,
        "source": "builtin_fallback",
        "models": fallback,
        "error": None,
    }


def probe_local_harnesses(
    adapters: Mapping[str, HarnessAdapter] | None = None,
    *, versions: bool = True,
) -> dict[str, dict[str, Any]]:
    """Zero-token local probe of installed harnesses."""
    report: dict[str, dict[str, Any]] = {}
    for harness_name, binaries in HARNESS_BINARIES.items():
        if adapters and harness_name in adapters:
            info = dict(adapters[harness_name].probe_local())
            info.setdefault(
                "supports_model_selection",
                getattr(adapters[harness_name], "supports_model_selection", harness_supports_model_selection(harness_name)),
            )
            report[harness_name] = info
        else:
            info = _probe_binary(binaries, versions=versions)
            info["harness"] = harness_name
            info["supports_model_selection"] = harness_supports_model_selection(harness_name)
            info["models"] = list(DEFAULT_HARNESS_MODELS.get(harness_name, ())) if info["installed"] else []
            if harness_name == "codex" and info["installed"]:
                info["models"] = discover_live_models(harness_name)["models"]
            report[harness_name] = info
    return report


def build_routes_from_config(
    config: GridConfig,
    *,
    probe_report: Mapping[str, Mapping[str, Any]] | None = None,
    rules: Sequence[CapabilityRule] | None = None,
    node: str = "local",
    official_profiles: Mapping[str, Any] | None = None,
    live_quota: Mapping[str, Mapping[str, Any]] | None = None,
    prior_pool_states: Mapping[str, Mapping[str, Any]] | None = None,
    active_pool_cooldowns: Mapping[str, Mapping[str, Any]] | None = None,
    now_dt: datetime | None = None,
    snapshot_collector: dict[str, QuotaSnapshot] | None = None,
) -> list[RouteSpec]:
    """Generate dynamic RouteSpec entries from configured accounts + auto-discovered harnesses."""
    active_rules = rules if rules is not None else load_capability_rules()
    probed = probe_report if probe_report is not None else (
        probe_local_harnesses() if config.routing.auto_discover_harnesses else {}
    )

    routes: dict[str, RouteSpec] = {}
    covered_harnesses: set[str] = set()
    # A short pool key is safe only when one subscription could own it.
    subscription_counts = Counter(
        account.harness for account in config.accounts.values() if account.kind != "metered_api"
    )

    def _build_route(
        *,
        harness: str,
        account_id: str,
        account_family: str,
        model: str,
        cost_mode: CostMode,
        source: str,
        usable: bool,
        user_overrides: Mapping[str, str] | None,
    ) -> RouteSpec:
        fam, tier, caps = profile_model(model, account_family=account_family, rules=active_rules)
        pool_id = resolve_quota_pool_id(
            harness=harness,
            account_id=account_id,
            model_name=model,
            model_family=fam,
            cost_mode=cost_mode,
        )
        static_tier, static_source = resolve_static_quota_tier(
            harness=harness,
            account_family=account_family,
            model_name=model,
            model_family=fam,
            model_tier=tier,
            cost_mode=cost_mode,
            official_profiles=official_profiles,
            user_overrides=user_overrides,
        )
        h_key = harness.strip().lower()
        live_bucket: Mapping[str, Any] | None = None
        h_live = (live_quota or {}).get(h_key)
        if isinstance(h_live, Mapping):
            pool_key = pool_id.rsplit(":", 1)[-1]
            b = h_live.get(pool_id)
            if b is None and subscription_counts[harness] <= 1:
                b = h_live.get(pool_key)
            if isinstance(b, Mapping):
                live_bucket = b
        snap = evaluate_quota_snapshot(
            quota_pool_id=pool_id,
            static_tier=static_tier,
            static_source=static_source,
            cost_mode=cost_mode,
            live_bucket=live_bucket,
            prior_pool_state=(prior_pool_states or {}).get(pool_id),
            active_cooldown=(active_pool_cooldowns or {}).get(pool_id),
            now_dt=now_dt,
        )
        if snapshot_collector is not None:
            snapshot_collector[pool_id] = snap
        return RouteSpec(
            node=node,
            harness=harness,
            account_id=account_id,
            family=fam,
            model=model,
            tier=tier,
            capabilities=caps,
            cost_mode=cost_mode,
            source=source,
            usable=usable,
            quota_tier=snap.quota_tier,
            quota_pool_id=snap.quota_pool_id,
            quota_source=snap.quota_source,
            quota_freshness=snap.freshness,
            remaining_fraction=snap.remaining_fraction,
            quota_observed_at=snap.observed_at,
            quota_reset_at=snap.reset_at,
        )

    # 1. Accounts declared in config
    for acc_id, acc in config.accounts.items():
        covered_harnesses.add(acc.harness)
        if not acc.enabled:
            continue
        cost_mode = (
            CostMode.METERED_API if acc.kind == "metered_api" else CostMode.SUBSCRIPTION_QUOTA
        )
        harness_info = probed.get(acc.harness, {})
        installed = harness_info.get("installed", True) if config.routing.auto_discover_harnesses else True
        if not harness_supports_model_selection(acc.harness):
            models = DEFAULT_HARNESS_MODELS.get(acc.harness, ("profile-default",))
        else:
            models = acc.models or tuple(harness_info.get("models") or DEFAULT_HARNESS_MODELS.get(acc.harness, ("default",)))
        for model in models:
            spec = _build_route(
                harness=acc.harness,
                account_id=acc_id,
                account_family=acc.family,
                model=model,
                cost_mode=cost_mode,
                source="configured",
                usable=bool(installed),
                user_overrides=acc.model_quotas,
            )
            routes[spec.route_id] = spec

    # 2. Auto-discovered local harnesses not explicitly declared in config
    if config.routing.auto_discover_harnesses:
        for harness_name, info in probed.items():
            if harness_name in covered_harnesses or not info.get("installed"):
                continue
            acc_id = f"auto_{harness_name.replace('-', '_')}"
            default_fam = HARNESS_DEFAULT_FAMILY.get(harness_name, "generic")
            if not harness_supports_model_selection(harness_name):
                models = DEFAULT_HARNESS_MODELS.get(harness_name, ("profile-default",))
            else:
                models = tuple(info.get("models") or DEFAULT_HARNESS_MODELS.get(harness_name, ("default",)))
            for model in models:
                spec = _build_route(
                    harness=harness_name,
                    account_id=acc_id,
                    account_family=default_fam,
                    model=model,
                    cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                    source="auto_discovered",
                    usable=True,
                    user_overrides=None,
                )
                routes[spec.route_id] = spec

    return list(routes.values())


def sync_discovered_routes(
    config: GridConfig,
    state_db: StateDB,
    *,
    probe_report: Mapping[str, Mapping[str, Any]] | None = None,
    allow_live_exec: bool = False,
    trigger_async_probe: bool = False,
    force_quota_probe: bool = False,
    quota_only: bool = False,
    persist: bool = True,
    now_dt: datetime | None = None,
    out_snapshot: dict[str, Any] | None = None,
) -> list[RouteSpec]:
    """Synchronize routes using local cache/SQLite; never blocks card popups with CLI/HTTP calls."""
    official_profiles = load_cached_official_quota_profiles(state_db.state_dir)
    if allow_live_exec:
        live_quota = probe_live_quota_usage(
            state_db.state_dir,
            allow_exec=True,
            now_dt=now_dt,
        )
    else:
        live_quota = read_cached_live_quota_usage(state_db.state_dir, now_dt=now_dt)
        if trigger_async_probe or force_quota_probe:
            installed = probe_report if probe_report is not None else {
                r.harness: {"installed": True} for r in state_db.list_routes()
            }
            for harness in ("antigravity", "codex", "grok"):
                if not installed.get(harness, {}).get("installed"):
                    continue
                accounts = [a for a in config.accounts.values() if a.harness == harness]
                if accounts and (len(accounts) != 1 or not accounts[0].enabled or accounts[0].kind == "metered_api"):
                    continue
                pools = live_quota.get(harness) or {}
                # A short run can finish inside the cache TTL. A user-requested
                # reading must still go through the deduplicated probe manager.
                if force_quota_probe or not pools or any(
                    b.get("freshness") != QuotaFreshness.FRESH.value
                    or (b.get("min_remaining") == 0 and (reset := _parse_iso_utc(b.get("reset_time")))
                        and reset <= (now_dt or datetime.now(timezone.utc))
                        and (_parse_iso_utc(b.get("observed_at")) or reset) < reset)
                    for b in pools.values()
                ):
                    if out_snapshot is not None:
                        out_snapshot.setdefault("probe_targets", []).append(harness)
                    GLOBAL_QUOTA_PROBE_MANAGER.schedule_probe(harness, state_db.state_dir)

    snap_before = state_db.get_routing_snapshot(now_dt=now_dt, only_usable=True)
    prior_pool_states = snap_before["pool_states"]
    existing_routes = snap_before["routes"]
    active_pool_cooldowns: dict[str, dict[str, Any]] = {}
    for pool_id in prior_pool_states:
        cd = snap_before["cooldowns"].get(f"pool:{pool_id}")
        if cd:
            active_pool_cooldowns[pool_id] = cd

    if quota_only:
        # Reuse the installed inventory. Execution must never rediscover or enable a route.
        probe_report = {r.harness: {"installed": True} for r in existing_routes}
    snapshots: dict[str, QuotaSnapshot] = {}
    routes = build_routes_from_config(
        config,
        probe_report=probe_report,
        official_profiles=official_profiles,
        live_quota=live_quota,
        prior_pool_states=prior_pool_states,
        active_pool_cooldowns=active_pool_cooldowns,
        now_dt=now_dt,
        snapshot_collector=snapshots,
    )
    if quota_only:
        current = {r.route_id: r for r in existing_routes}
        routes = [replace(current[r.route_id], quota_tier=r.quota_tier, quota_source=r.quota_source,
                          quota_freshness=r.quota_freshness, remaining_fraction=r.remaining_fraction,
                          quota_reset_at=r.quota_reset_at, quota_observed_at=r.quota_observed_at)
                  for r in routes if r.route_id in current and r.harness in live_quota
                  and r.cost_mode == CostMode.SUBSCRIPTION_QUOTA
                  and r.effective_quota_pool_id == current[r.route_id].effective_quota_pool_id]
        active_pools = {r.effective_quota_pool_id for r in routes}
        snapshots = {k: v for k, v in snapshots.items() if k in active_pools}
    active_ids = {r.route_id for r in routes}
    stale_updates: list[RouteSpec] = []
    # Mark stale non-mock routes (e.g. removed or disabled accounts) as unusable
    for existing in existing_routes:
        if not quota_only and existing.harness != "mock" and existing.usable and existing.route_id not in active_ids:
            stale_updates.append(
                RouteSpec(
                    node=existing.node,
                    harness=existing.harness,
                    account_id=existing.account_id,
                    family=existing.family,
                    model=existing.model,
                    tier=existing.tier,
                    capabilities=existing.capabilities,
                    cost_mode=existing.cost_mode,
                    source=existing.source,
                    usable=False,
                    quota_tier=existing.quota_tier,
                    quota_pool_id=existing.quota_pool_id,
                    quota_source=existing.quota_source,
                    quota_freshness=existing.quota_freshness,
                    remaining_fraction=existing.remaining_fraction,
                    quota_observed_at=existing.quota_observed_at,
                    quota_reset_at=existing.quota_reset_at,
                )
            )
    ref = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    ts = ref.isoformat(timespec="seconds")
    pool_state_rows = [
        (
            pool_id,
            snap.hysteresis_state,
            snap.remaining_fraction,
            snap.observed_at,
            snap.reset_at,
            1 if snap.exhausted else 0,
            snap.quota_source,
            snap.degrade_reason,
            ts,
            snap.windows_json,
        )
        for pool_id, snap in snapshots.items()
        if snap.freshness != QuotaFreshness.UNKNOWN.value or snap.exhausted or snap.degrade_reason in {"expired_quota_window", "quota_critical"}
    ]
    pool_cooldown_rows = [
        (
            f"pool:{pool_id}",
            "quota_exhausted",
            snap.degrade_reason or "quota_exhausted",
            ts,
            snap.reset_at,
        )
        for pool_id, snap in snapshots.items()
        if snap.exhausted and (end := _parse_iso_utc(snap.reset_at)) and end > ref
    ]
    existing_by_id = {r.route_id: r for r in existing_routes}
    changed_routes = [r for r in routes if existing_by_id.get(r.route_id) != r]
    changed_pool_rows = []
    for row_tuple in pool_state_rows:
        pid = row_tuple[0]
        prev = prior_pool_states.get(pid)
        if (
            prev is None
            or prev.get("hysteresis_state") != row_tuple[1]
            or prev.get("remaining_fraction") != row_tuple[2]
            or prev.get("observed_at") != row_tuple[3]
            or prev.get("reset_at") != row_tuple[4]
            or bool(prev.get("exhausted")) != bool(row_tuple[5])
            or prev.get("quota_source") != row_tuple[6]
            or prev.get("degrade_reason") != row_tuple[7]
            or prev.get("windows_json") != row_tuple[9]
        ):
            changed_pool_rows.append(row_tuple)
    changed_cd_rows = [
        cd_row for cd_row in pool_cooldown_rows if cd_row[0] not in snap_before["cooldowns"]
    ]
    clear_cd_keys = []
    for pool_id, snap in snapshots.items():
        cd_key = f"pool:{pool_id}"
        cd_entry = snap_before["cooldowns"].get(cd_key)
        if not cd_entry or cd_entry.get("failure_class") != "quota_exhausted" or snap.exhausted:
            continue
        cd_blocked = _parse_iso_utc(str(cd_entry.get("blocked_at") or ""))
        obs_dt = _parse_iso_utc(snap.observed_at)
        if snap.freshness == QuotaFreshness.FRESH.value or (
            obs_dt is not None and (cd_blocked is None or obs_dt >= cd_blocked)
        ):
            clear_cd_keys.append(cd_key)
    if persist and (changed_routes or stale_updates or changed_pool_rows or changed_cd_rows or clear_cd_keys):
        state_db.sync_routes_and_pools_batch(
            routes=[*changed_routes, *stale_updates],
            pool_state_rows=changed_pool_rows,
            pool_cooldown_rows=changed_cd_rows,
            clear_cooldown_keys=clear_cd_keys,
        )
    if out_snapshot is not None:
        merged_routes: dict[str, RouteSpec] = {
            r.route_id: r for r in existing_routes if r.harness == "mock" and r.usable
        }
        for r in routes:
            if r.usable:
                merged_routes[r.route_id] = r
        merged_pool_states = dict(prior_pool_states)
        for row_tuple in pool_state_rows:
            merged_pool_states[row_tuple[0]] = {
                "quota_pool_id": row_tuple[0],
                "hysteresis_state": row_tuple[1],
                "remaining_fraction": row_tuple[2],
                "observed_at": row_tuple[3],
                "reset_at": row_tuple[4],
                "exhausted": bool(row_tuple[5]),
                "quota_source": row_tuple[6],
                "degrade_reason": row_tuple[7],
                "updated_at": row_tuple[8],
                "windows_json": row_tuple[9],
                **({"latest_reading": snapshots[row_tuple[0]].latest_reading}
                   if snapshots[row_tuple[0]].latest_reading else {}),
            }
        merged_cooldowns = dict(snap_before["cooldowns"])
        for key in clear_cd_keys:
            merged_cooldowns.pop(key, None)
        for cd_row in pool_cooldown_rows:
            merged_cooldowns[cd_row[0]] = {
                "scope_key": cd_row[0],
                "failure_class": cd_row[1],
                "reason": cd_row[2],
                "blocked_at": cd_row[3],
                "reset_at": cd_row[4],
            }
        out_snapshot.update(
            {
                "routes": sorted(merged_routes.values(), key=lambda x: x.route_id),
                "pool_states": merged_pool_states,
                "cooldowns": merged_cooldowns,
                "win_rates": snap_before["win_rates"],
                "daily_spend": snap_before["daily_spend"],
            }
        )
    return routes
