"""Dynamic local harness discovery and pattern-based capability profiling."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..config import AccountConfig, GridConfig
from ..contracts import CostMode, HarnessAdapter, ModelTier, RouteSpec
from .state_db import StateDB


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


def load_capability_rules(rules_path: Path | None = None) -> tuple[CapabilityRule, ...]:
    path = rules_path or (Path(__file__).resolve().parent / "capability_rules.toml")
    if not path.is_file():
        return ()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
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
    lower = model_name.lower()
    inferred_fam = infer_family(model_name, fallback_family="generic")
    recognized_fam = "" if inferred_fam == "generic" else inferred_fam

    for rule in active_rules:
        if fnmatch.fnmatch(lower, rule.pattern):
            fam = rule.family or recognized_fam or account_family or "generic"
            return fam, rule.tier, rule.capabilities

    return recognized_fam or account_family or "generic", ModelTier.BALANCED, DEFAULT_FALLBACK_CAPABILITIES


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
) -> list[RouteSpec]:
    """Generate dynamic RouteSpec entries from configured accounts + auto-discovered harnesses."""
    active_rules = rules if rules is not None else load_capability_rules()
    probed = probe_report if probe_report is not None else (
        probe_local_harnesses() if config.routing.auto_discover_harnesses else {}
    )

    routes: dict[str, RouteSpec] = {}
    covered_harnesses: set[str] = set()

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
            fam, tier, caps = profile_model(model, account_family=acc.family, rules=active_rules)
            spec = RouteSpec(
                node=node,
                harness=acc.harness,
                account_id=acc_id,
                family=fam,
                model=model,
                tier=tier,
                capabilities=caps,
                cost_mode=cost_mode,
                source="configured",
                usable=bool(installed),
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
                fam, tier, caps = profile_model(model, account_family=default_fam, rules=active_rules)
                spec = RouteSpec(
                    node=node,
                    harness=harness_name,
                    account_id=acc_id,
                    family=fam,
                    model=model,
                    tier=tier,
                    capabilities=caps,
                    cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                    source="auto_discovered",
                    usable=True,
                )
                routes[spec.route_id] = spec

    return list(routes.values())


def sync_discovered_routes(
    config: GridConfig,
    state_db: StateDB,
    *,
    probe_report: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[RouteSpec]:
    routes = build_routes_from_config(config, probe_report=probe_report)
    active_ids = {r.route_id for r in routes}
    for route in routes:
        state_db.upsert_route(route)
    # Mark stale non-mock routes (e.g. removed or disabled accounts) as unusable
    for existing in state_db.list_routes():
        if existing.harness != "mock" and existing.usable and existing.route_id not in active_ids:
            state_db.upsert_route(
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
                )
            )
    return routes
