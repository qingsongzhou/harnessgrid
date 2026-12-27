"""Declarative TOML/JSON configuration loader and on-demand Secret URI resolver."""

from __future__ import annotations

import json
import os
import shlex
import sys
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .plugins.secrets_onepassword import OnePasswordSecretError, resolve_op_uri
from .security import GLOBAL_SECRET_REGISTRY, SecretRegistry


class ConfigError(ValueError):
    """Raised when configuration syntax, schema, or Secret URI resolution is invalid."""


VALID_ROUTING_MODES = {"auto", "preference", "pinned"}
VALID_STRATEGIES = {"balanced", "quota_saver", "quality_first", "speed_first"}
VALID_EXHAUSTED_POLICIES = {"fail", "wait_reset"}
VALID_ACCOUNT_KINDS = {"subscription_oauth", "subscription_plan", "metered_api"}
VALID_WORKSPACE_DRIVERS = {"auto", "git_worktree", "folder_sandbox"}
VALID_QUOTA_TIERS = {"abundant", "standard", "scarce"}
VALID_COUNCIL_ROSTER_POLICIES = {"adjudicator_first", "preview_only_compare", "legacy"}


@dataclass(frozen=True)
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 47120


@dataclass(frozen=True)
class RoutingConfig:
    mode: str = "auto"
    strategy: str = "quota_saver"
    enforce_cross_family_review: bool = True
    prefer_subscription_over_metered: bool = True
    auto_discover_harnesses: bool = True
    preferred_families: tuple[str, ...] = ()
    on_all_routes_exhausted: str = "wait_reset"
    role_chains: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    council_chains: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    implementation_timeout_seconds: int = 1800
    review_timeout_seconds: int = 600
    early_synthesis: bool = False
    plan_ttl_seconds: int = 1800
    max_pool_concurrency: int = 4
    verify_context_max_chars: int = 24000
    verify_context_max_tokens: int = 6000
    council_roster_policy: str = "adjudicator_first"
    council_offline_compare: bool = False


@dataclass(frozen=True)
class WorkspaceConfig:
    default_driver: str = "auto"
    worktree_branch_prefix: str = "hgrid/"
    keep_worktree_on_pass: bool = True


@dataclass(frozen=True)
class AccountConfig:
    account_id: str
    kind: str
    family: str
    harness: str
    display_name: str | None = None
    enabled: bool = True
    secret_uri: str | None = None
    currency: str = "USD"
    daily_budget: float | None = None
    attempt_reserve: float | None = None
    models: tuple[str, ...] = ()
    extra_env: Mapping[str, str] = field(default_factory=dict)
    model_quotas: Mapping[str, str] = field(default_factory=dict)
    pool_concurrency: int | None = None


@dataclass(frozen=True)
class GridConfig:
    version: int = 1
    server: ServerConfig = field(default_factory=ServerConfig)
    routing: RoutingConfig = field(default_factory=RoutingConfig)
    workspace: WorkspaceConfig = field(default_factory=WorkspaceConfig)
    accounts: Mapping[str, AccountConfig] = field(default_factory=dict)


def default_config_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "harnessgrid" / "config.toml"


def default_state_dir() -> Path:
    override = os.environ.get("HGRID_STATE_DIR")
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "harnessgrid"


def parse_config_mapping(raw: Mapping[str, Any]) -> GridConfig:
    version = raw.get("version", 1)
    if version != 1:
        raise ConfigError(f"Unsupported configuration version: {version!r} (expected 1)")

    srv_raw = raw.get("server") or {}
    if not isinstance(srv_raw, Mapping):
        raise ConfigError("[server] must be a table/object")
    port = int(srv_raw.get("port", 47120))
    if not (1024 <= port <= 65535):
        raise ConfigError(f"server.port out of valid range (1024-65535): {port}")
    server = ServerConfig(host=str(srv_raw.get("host", "127.0.0.1")), port=port)

    rt_raw = raw.get("routing") or {}
    if not isinstance(rt_raw, Mapping):
        raise ConfigError("[routing] must be a table/object")
    mode = str(rt_raw.get("mode", "auto"))
    if mode not in VALID_ROUTING_MODES:
        raise ConfigError(f"Invalid routing.mode: {mode!r}")
    strategy = str(rt_raw.get("strategy", "quota_saver"))
    if strategy not in VALID_STRATEGIES:
        raise ConfigError(f"Invalid routing.strategy: {strategy!r}")
    exhausted = str(rt_raw.get("on_all_routes_exhausted", "wait_reset"))
    if exhausted not in VALID_EXHAUSTED_POLICIES:
        raise ConfigError(f"Invalid routing.on_all_routes_exhausted: {exhausted!r}")
    council_policy = str(rt_raw.get("council_roster_policy", "adjudicator_first"))
    if council_policy not in VALID_COUNCIL_ROSTER_POLICIES:
        raise ConfigError(f"Invalid routing.council_roster_policy: {council_policy!r}")
    council_compare_raw = rt_raw.get("council_offline_compare", False)
    if not isinstance(council_compare_raw, bool):
        raise ConfigError("routing.council_offline_compare must be a boolean")
    prefs = rt_raw.get("preferred_families", ())
    if not isinstance(prefs, (list, tuple)) or not all(isinstance(x, str) for x in prefs):
        raise ConfigError("routing.preferred_families must be a list of strings")
    def _parse_chains(raw_map: Any, label: str) -> dict[str, tuple[str, ...]]:
        if not raw_map:
            return {}
        if not isinstance(raw_map, Mapping):
            raise ConfigError(f"routing.{label} must be a table/object")
        out: dict[str, tuple[str, ...]] = {}
        for k, v in raw_map.items():
            if not isinstance(v, (list, tuple)) or not all(isinstance(x, str) for x in v):
                raise ConfigError(f"routing.{label}.{k} must be a list of strings")
            out[str(k)] = tuple(x.strip() for x in v if x.strip())
        return out

    def timeout(key: str, default: int) -> int:
        value = rt_raw.get(key, default)
        if type(value) is not int or not 1 <= value <= 7200:
            raise ConfigError(f"routing.{key} must be an integer between 1 and 7200 seconds")
        return value

    def positive_int(key: str, default: int, *, min_val: int = 1, max_val: int = 86400) -> int:
        value = rt_raw.get(key, default)
        if type(value) is not int or not min_val <= value <= max_val:
            raise ConfigError(f"routing.{key} must be an integer between {min_val} and {max_val}")
        return value

    routing = RoutingConfig(
        implementation_timeout_seconds=timeout("implementation_timeout_seconds", 1800),
        review_timeout_seconds=timeout("review_timeout_seconds", 600),
        early_synthesis=rt_raw.get("early_synthesis") is True,
        plan_ttl_seconds=positive_int("plan_ttl_seconds", 1800, min_val=5, max_val=86400),
        max_pool_concurrency=positive_int("max_pool_concurrency", 4, min_val=1, max_val=64),
        verify_context_max_chars=positive_int("verify_context_max_chars", 24000, min_val=1000, max_val=200000),
        verify_context_max_tokens=positive_int("verify_context_max_tokens", 6000, min_val=256, max_val=64000),
        council_roster_policy=council_policy,
        council_offline_compare=council_compare_raw,
        mode=mode,
        strategy=strategy,
        enforce_cross_family_review=bool(rt_raw.get("enforce_cross_family_review", True)),
        prefer_subscription_over_metered=bool(rt_raw.get("prefer_subscription_over_metered", True)),
        auto_discover_harnesses=bool(rt_raw.get("auto_discover_harnesses", True)),
        preferred_families=tuple(x.strip() for x in prefs if x.strip()),
        on_all_routes_exhausted=exhausted,
        role_chains=_parse_chains(rt_raw.get("role_chains"), "role_chains"),
        council_chains=_parse_chains(rt_raw.get("council_chains"), "council_chains"),
    )

    ws_raw = raw.get("workspace") or {}
    if not isinstance(ws_raw, Mapping):
        raise ConfigError("[workspace] must be a table/object")
    driver = str(ws_raw.get("default_driver", "auto"))
    if driver not in VALID_WORKSPACE_DRIVERS:
        raise ConfigError(f"Invalid workspace.default_driver: {driver!r}")
    workspace = WorkspaceConfig(
        default_driver=driver,
        worktree_branch_prefix=str(ws_raw.get("worktree_branch_prefix", "hgrid/")),
        keep_worktree_on_pass=bool(ws_raw.get("keep_worktree_on_pass", True)),
    )

    accounts_raw = raw.get("accounts") or {}
    if not isinstance(accounts_raw, Mapping):
        raise ConfigError("[accounts] must be a table/object")
    accounts: dict[str, AccountConfig] = {}
    for acc_id, item in accounts_raw.items():
        if not isinstance(item, Mapping):
            raise ConfigError(f"Account {acc_id!r} must be a table/object")
        kind = str(item.get("kind", ""))
        if kind not in VALID_ACCOUNT_KINDS:
            raise ConfigError(f"Account {acc_id!r} has invalid kind {kind!r}")
        family = str(item.get("family", "")).strip()
        harness = str(item.get("harness", "")).strip()
        if not family or not harness:
            raise ConfigError(f"Account {acc_id!r} requires non-empty 'family' and 'harness'")

        secret_uri = item.get("secret_uri")
        if secret_uri is not None:
            secret_uri = str(secret_uri).strip()
            if not any(secret_uri.startswith(p) for p in ("env://", "file://", "cmd://", "keychain://", "op://")):
                raise ConfigError(
                    f"Account {acc_id!r} secret_uri must use env://, file://, cmd://, keychain://, or op:// "
                    "(never store plaintext API keys in config)"
                )

        daily_budget = float(item["daily_budget"]) if item.get("daily_budget") is not None else None
        attempt_reserve = float(item["attempt_reserve"]) if item.get("attempt_reserve") is not None else None
        if daily_budget is not None and daily_budget < 0:
            raise ConfigError(f"Account {acc_id!r} daily_budget must be >= 0")
        if attempt_reserve is not None and attempt_reserve < 0:
            raise ConfigError(f"Account {acc_id!r} attempt_reserve must be >= 0")

        models_raw = item.get("models", ())
        if not isinstance(models_raw, (list, tuple)) or not all(isinstance(m, str) for m in models_raw):
            raise ConfigError(f"Account {acc_id!r} models must be a list of strings")

        extra_env_raw = item.get("extra_env") or {}
        if not isinstance(extra_env_raw, Mapping):
            raise ConfigError(f"Account {acc_id!r} extra_env must be a string mapping")

        model_quotas_raw = item.get("model_quotas") or {}
        if not isinstance(model_quotas_raw, Mapping):
            raise ConfigError(f"Account {acc_id!r} model_quotas must be a mapping")
        model_quotas: dict[str, str] = {}
        for mq_k, mq_v in model_quotas_raw.items():
            tier_val = str(mq_v).strip().lower()
            if tier_val not in VALID_QUOTA_TIERS:
                raise ConfigError(
                    f"Account {acc_id!r} model_quotas.{mq_k} must be one of {sorted(VALID_QUOTA_TIERS)}, got {mq_v!r}"
                )
            model_quotas[str(mq_k).strip()] = tier_val

        pool_conc_raw = item.get("pool_concurrency")
        pool_concurrency: int | None = None
        if pool_conc_raw is not None:
            if type(pool_conc_raw) is not int or not (1 <= pool_conc_raw <= 64):
                raise ConfigError(f"Account {acc_id!r} pool_concurrency must be an integer between 1 and 64")
            pool_concurrency = pool_conc_raw

        display_name_raw = item.get("display_name")
        display_name = str(display_name_raw).strip() if display_name_raw is not None and str(display_name_raw).strip() else None

        accounts[str(acc_id)] = AccountConfig(
            account_id=str(acc_id),
            kind=kind,
            family=family,
            harness=harness,
            display_name=display_name,
            enabled=bool(item.get("enabled", True)),
            secret_uri=secret_uri,
            currency=str(item.get("currency", "USD")),
            daily_budget=daily_budget,
            attempt_reserve=attempt_reserve,
            models=tuple(m.strip() for m in models_raw if m.strip()),
            extra_env={str(k): str(v) for k, v in extra_env_raw.items()},
            model_quotas=model_quotas,
            pool_concurrency=pool_concurrency,
        )

    return GridConfig(
        version=1,
        server=server,
        routing=routing,
        workspace=workspace,
        accounts=accounts,
    )


def load_config(path: str | os.PathLike[str] | None = None, cwd: Path | None = None) -> GridConfig:
    """Load configuration from explicit path, project root, user config dir, or zero-config defaults."""
    candidates: list[Path] = []
    if path is not None:
        explicit = Path(path)
        if not explicit.exists():
            raise ConfigError(f"Configuration file not found: {explicit}")
        candidates.append(explicit)
    else:
        work = cwd or Path.cwd()
        candidates.extend(
            [
                work / ".harnessgrid.toml",
                work / "harnessgrid.toml",
                work / ".harnessgrid.json",
                default_config_path(),
            ]
        )

    for candidate in candidates:
        if candidate.is_file():
            content = candidate.read_text(encoding="utf-8")
            try:
                if candidate.suffix.lower() == ".json":
                    data = json.loads(content)
                else:
                    data = tomllib.loads(content)
            except (json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
                raise ConfigError(f"Failed to parse {candidate}: {exc}") from exc
            if not isinstance(data, Mapping):
                raise ConfigError(f"Top-level config in {candidate} must be a mapping")
            return parse_config_mapping(data)

    return GridConfig()


class SecretResolver:
    """On-demand Secret URI resolver that auto-registers resolved secrets for redaction."""

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        registry: SecretRegistry = GLOBAL_SECRET_REGISTRY,
    ) -> None:
        self._env = env
        self._registry = registry

    def resolve(self, uri: str, *, timeout_seconds: int = 15) -> str:
        env = self._env if self._env is not None else os.environ
        if uri.startswith("env://"):
            var_name = uri[len("env://") :].strip()
            if not var_name:
                raise ConfigError("Empty variable name in env:// URI")
            val = env.get(var_name, "").strip()
            if not val:
                raise ConfigError(f"Environment variable {var_name!r} is unset or empty")
            self._registry.register(val)
            return val

        if uri.startswith("file://"):
            file_path = Path(uri[len("file://") :]).expanduser()
            if not file_path.is_file():
                raise ConfigError(f"Secret file does not exist: {file_path}")
            val = file_path.read_text(encoding="utf-8").strip()
            if not val:
                raise ConfigError(f"Secret file is empty: {file_path}")
            self._registry.register(val)
            return val

        if uri.startswith("cmd://"):
            cmd_text = uri[len("cmd://") :].strip()
            argv = shlex.split(cmd_text)
            if not argv:
                raise ConfigError("Empty command in cmd:// URI")
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
            if proc.returncode != 0:
                raise ConfigError(f"Secret command {argv[0]!r} failed with exit code {proc.returncode}")
            val = proc.stdout.strip()
            if not val:
                raise ConfigError(f"Secret command {argv[0]!r} returned empty output")
            self._registry.register(val)
            return val

        if uri.startswith("keychain://"):
            if sys.platform != "darwin":
                raise ConfigError("keychain:// Secret URIs are only supported on macOS")
            spec = uri[len("keychain://") :].strip("/")
            parts = spec.split("/", 1)
            if len(parts) != 2 or not parts[0] or not parts[1]:
                raise ConfigError("keychain:// URI must have format keychain://<service>/<account>")
            proc = subprocess.run(
                ["/usr/bin/security", "find-generic-password", "-s", parts[0], "-a", parts[1], "-w"],
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
            if proc.returncode != 0:
                raise ConfigError(f"macOS Keychain lookup failed for service={parts[0]!r}")
            val = proc.stdout.strip()
            if not val:
                raise ConfigError(f"macOS Keychain item is empty for service={parts[0]!r}")
            self._registry.register(val)
            return val

        if uri.startswith("op://"):
            try:
                val = resolve_op_uri(uri, timeout_seconds=timeout_seconds)
            except OnePasswordSecretError as exc:
                raise ConfigError(str(exc)) from exc
            self._registry.register(val)
            return val

        raise ConfigError(f"Unsupported Secret URI scheme: {uri!r}")
