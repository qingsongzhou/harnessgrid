"""Transport-agnostic control plane (hgrid.control.v1) for MCP App (v0.2) and Studio GUI (v0.3)."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
import tomllib
import math
import uuid
from functools import wraps
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import __version__
from .config import (
    ConfigError,
    GridConfig,
    VALID_COUNCIL_ROSTER_POLICIES,
    VALID_QUOTA_TIERS,
    default_config_path,
    load_config,
    parse_config_mapping,
)
from .contracts import CostMode, HarnessRequest, ModelTier, QuotaTier, RouteSpec, StageRequirement
from .router.discovery import (
    DEFAULT_HARNESS_MODELS,
    GLOBAL_QUOTA_PROBE_MANAGER,
    discover_live_models,
    harness_supports_model_selection,
    normalize_quota_windows,
    probe_local_harnesses,
    sync_discovered_routes,
)
from .router.selector import SELECTOR_RULE_VERSION, SelectionDecision, SmartSelector, shared_pool_states
from .router.state_db import StateDB
from .security import atomic_write_json, sanitize_mapping, sanitize_text, sha256_bytes, sha256_json
from .workflow.engine import WorkflowEngine, requested_council_pins
from .workflow.playbooks import list_playbooks

CONTROL_SCHEMA_VERSION = "hgrid.control.v1"
MAX_MCP_PAYLOAD_BYTES = 512 * 1024  # 512 KiB hard guard (50% headroom under host 1 MiB cap)
DEFAULT_ARTIFACT_CHUNK_BYTES = 128 * 1024
MAX_SEAT_BACKUPS = 4
MAX_ROLLING_BACKUPS = 20

WHITELIST_PATCH_KEYS = frozenset(
    {
        "prefer_subscription_over_metered",
        "enforce_cross_family_review",
        "preferred_families",
        "council_roster_policy",
        "council_offline_compare",
        "account_enabled",
        "account_models",
        "account_quota_overrides",
        "role_chains",
        "council_chains",
    }
)


def decision_summary(markdown: str, limit: int = 1600, *, formatted: bool = False) -> str:
    """Prefer the deliverable over protocol fields. Never return a partial line."""
    plain = [
        re.sub(
            r"\[([^\]\n]+)\]\([^\n)]*\)",
            r"\1",
            re.sub(r"^\s*(?:#{1,6}\s+|[-+*]\s+)?", "", line),
        ).replace("**", "").replace("`", "").strip()
        for line in markdown.splitlines()
    ]
    start = next((i for i, line in enumerate(plain)
                  if re.match(r"^(?:最终交付|最终答案|Final answer|Final deliverable)(?:$|[：:（( ])", line, re.I)), None)
    if start is None:
        start = next((i for i, line in enumerate(plain)
                      if re.match(r"^(?:核心结论|最终结论|结论|Conclusion)(?:$|[：:])", line, re.I)), None)
    preview_lines: list[str] | None = None
    if start is None:
        from .workflow.adjudication import adjudication_preview
        preview = adjudication_preview(markdown[:limit if formatted else 16384], compact=not formatted)
        if preview:
            clean_preview = preview.replace("**", "").replace("`", "")
            if len(clean_preview) <= limit:
                return clean_preview
            preview_lines = clean_preview.splitlines()
    if start is not None:
        body = plain[start:]
        body[0] = re.sub(r"^[^：:]*[：:]?\s*", "", body[0], count=1)
    elif preview_lines is not None:
        body = preview_lines
    else:
        body = plain
    source = markdown.splitlines() if formatted and preview_lines is None else []
    result: list[str] = []
    used = 0
    numbered = re.compile(r"^\d+[.、)]\s*")
    for index, line in enumerate(body):
        if not line:
            continue
        raw = source[(start or 0) + index].strip() if source else ""
        if start is not None and result and (raw.startswith("#") or (
            numbered.match(result[0]) and not numbered.match(line) and
            (not formatted or re.match(r"^[-+*]\s", raw))
        )):
            break
        if preview_lines is None and (
            line == "---" or re.match(r"^(?:关键依据|未采纳理由|残余风险|下一步|改变结论的条件|裁决类型|OUTCOME)[：:]", line, re.I)
        ):
            if start is not None and result:
                break
            continue
        if source and (start is None or index > 0):
            line = raw
        space = limit - used
        if len(line) > space:
            complete = re.match(r"^.*(?:[。！？]|[.!?](?=\s))", line[:max(0, space - 2)])
            if complete:
                result.append(complete.group())
            if space > 0:
                result.append("…")
            break
        result.append(line)
        used += len(line) + 1
    if not result:
        result = [line for line in (preview_lines or plain) if line and len(line) <= limit][:1]
    return "\n".join(result)


def enforce_response_size_guard(
    payload: Mapping[str, Any],
    *,
    max_bytes: int = MAX_MCP_PAYLOAD_BYTES,
) -> dict[str, Any]:
    """Ensure no MCP tool response exceeds the 512 KiB hard safety ceiling."""
    sanitized = sanitize_mapping(payload)
    encoded = json.dumps(sanitized, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) <= max_bytes:
        return sanitized
    # Truncate gracefully if an oversized field slipped through
    return {
        "ok": False,
        "schema": CONTROL_SCHEMA_VERSION,
        "error": "response_payload_too_large",
        "size_bytes": len(encoded),
        "max_bytes": max_bytes,
        "hint": "Use hgrid_ui_read_artifact for chunked reading or narrow poll limit.",
    }


def _toml_literal(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_literal(v) for v in value) + "]"
    raise ConfigError(f"Unsupported TOML literal type: {type(value).__name__}")


def _patch_section_key(text: str, section: str, key: str, literal_val: str) -> str:
    """In-place replace `key = ...` inside `[section]` while preserving comments and formatting."""
    lines = text.splitlines(keepends=True)
    # Match both [table] and [[array_of_tables]] as section boundaries
    sec_header_re = re.compile(r"^\s*\[{1,2}([^\]]+)\]{1,2}\s*(?:#.*)?$")
    key_re = re.compile(rf"^(\s*){re.escape(key)}\s*=([^#\r\n]*)(#.*)?(\r?\n)?$")

    in_target = False
    sec_start: int | None = None
    sec_end: int | None = None

    for idx, line in enumerate(lines):
        m_sec = sec_header_re.match(line)
        if m_sec:
            raw_stripped = line.lstrip()
            is_array_table = raw_stripped.startswith("[[")
            name = m_sec.group(1).strip()
            if in_target:
                sec_end = idx
                break
            if not is_array_table and name == section:
                in_target = True
                sec_start = idx
                continue
        if in_target:
            m_key = key_re.match(line)
            if m_key:
                indent = m_key.group(1) or ""
                raw_rhs = (m_key.group(2) or "").strip()
                comment = (" " + m_key.group(3).strip()) if m_key.group(3) else ""
                nl = m_key.group(4) or "\n"
                end_idx = idx
                if raw_rhs.startswith("[") and raw_rhs.count("[") > raw_rhs.count("]"):
                    depth = raw_rhs.count("[") - raw_rhs.count("]")
                    while end_idx + 1 < len(lines) and depth > 0:
                        end_idx += 1
                        code_part = lines[end_idx].split("#", 1)[0]
                        depth += code_part.count("[") - code_part.count("]")
                lines[idx : end_idx + 1] = [f"{indent}{key} = {literal_val}{comment}{nl}"]
                return "".join(lines)

    if sec_start is not None:
        insert_at = sec_end if sec_end is not None else len(lines)
        while insert_at > sec_start + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
        prefix_nl = "" if (insert_at > 0 and lines[insert_at - 1].endswith("\n")) else "\n"
        lines.insert(insert_at, f"{prefix_nl}{key} = {literal_val}\n")
        return "".join(lines)

    # Section does not exist yet: append cleanly at EOF
    sep = "\n" if (text and not text.endswith("\n")) else ""
    lead = "\n" if text.strip() else ""
    return f"{text}{sep}{lead}[{section}]\n{key} = {literal_val}\n"


class SurgicalTomlPatcher:
    """Zero-dependency whitelist-only atomic TOML patcher with flock, etag, AST guard & rolling backups."""

    def __init__(self, config_path: Path | None = None) -> None:
        self.config_path = (config_path or default_config_path()).expanduser()

    def compute_etag(self) -> str:
        if not self.config_path.is_file():
            return "empty"
        return hashlib.sha256(self.config_path.read_bytes()).hexdigest()[:16]

    def read_redacted_text(self) -> str:
        if not self.config_path.is_file():
            return "# No config.toml yet (using zero-config defaults)\n"
        raw = self.config_path.read_text(encoding="utf-8")
        # Redact secret_uri values so even URI paths are masked in UI read-only preview
        redacted = re.sub(
            r'(secret_uri\s*=\s*)"[^"]*"',
            r'\1"[REDACTED_SECRET_URI]"',
            raw,
        )
        return sanitize_text(redacted)

    def list_backups(self) -> list[dict[str, Any]]:
        bdir = self.config_path.parent / "backups"
        if not bdir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for p in sorted(bdir.glob("config.*.toml"), reverse=True)[:MAX_ROLLING_BACKUPS]:
            items.append(
                {
                    "backup_id": p.name,
                    "size_bytes": p.stat().st_size,
                    "mtime_ms": int(p.stat().st_mtime * 1000),
                }
            )
        return items

    def apply_patch(self, *, expected_etag: str, patch: Mapping[str, Any]) -> dict[str, Any]:
        unknown = set(patch.keys()) - WHITELIST_PATCH_KEYS
        if unknown:
            return {
                "ok": False,
                "error": "non_whitelisted_patch_keys",
                "rejected_keys": sorted(unknown),
            }

        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.config_path.parent / ".config.lock"
        with lock_path.open("a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                current_etag = self.compute_etag()
                if expected_etag and expected_etag != current_etag:
                    return {
                        "ok": False,
                        "error": "etag_conflict",
                        "current_etag": current_etag,
                    }

                original_text = (
                    self.config_path.read_text(encoding="utf-8")
                    if self.config_path.is_file()
                    else "version = 1\n\n[routing]\nmode = \"auto\"\n"
                )
                before_parsed = tomllib.loads(original_text)
                patched_text = original_text

                if "prefer_subscription_over_metered" in patch:
                    val = patch["prefer_subscription_over_metered"]
                    if not isinstance(val, bool):
                        return {"ok": False, "error": "invalid_type:prefer_subscription_over_metered"}
                    patched_text = _patch_section_key(
                        patched_text, "routing", "prefer_subscription_over_metered", _toml_literal(val)
                    )

                if "enforce_cross_family_review" in patch:
                    val = patch["enforce_cross_family_review"]
                    if not isinstance(val, bool):
                        return {"ok": False, "error": "invalid_type:enforce_cross_family_review"}
                    patched_text = _patch_section_key(
                        patched_text, "routing", "enforce_cross_family_review", _toml_literal(val)
                    )

                if "preferred_families" in patch:
                    val = patch["preferred_families"]
                    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                        return {"ok": False, "error": "invalid_type:preferred_families"}
                    patched_text = _patch_section_key(
                        patched_text, "routing", "preferred_families", _toml_literal(val)
                    )

                if "council_roster_policy" in patch:
                    val = patch["council_roster_policy"]
                    if not isinstance(val, str) or val not in VALID_COUNCIL_ROSTER_POLICIES:
                        return {"ok": False, "error": "invalid_type:council_roster_policy"}
                    patched_text = _patch_section_key(
                        patched_text, "routing", "council_roster_policy", _toml_literal(val)
                    )

                if "council_offline_compare" in patch:
                    val = patch["council_offline_compare"]
                    if not isinstance(val, bool):
                        return {"ok": False, "error": "invalid_type:council_offline_compare"}
                    patched_text = _patch_section_key(
                        patched_text, "routing", "council_offline_compare", _toml_literal(val)
                    )

                if "account_enabled" in patch:
                    acc_map = patch["account_enabled"]
                    if not isinstance(acc_map, Mapping):
                        return {"ok": False, "error": "invalid_type:account_enabled"}
                    for acc_id, enabled in acc_map.items():
                        if not isinstance(enabled, bool) or not re.match(r"^[A-Za-z0-9_-]+$", str(acc_id)):
                            return {"ok": False, "error": f"invalid_account_patch:{acc_id}"}
                        patched_text = _patch_section_key(
                            patched_text, f"accounts.{acc_id}", "enabled", _toml_literal(enabled)
                        )

                if "account_models" in patch:
                    mod_map = patch["account_models"]
                    if not isinstance(mod_map, Mapping):
                        return {"ok": False, "error": "invalid_type:account_models"}
                    for acc_id, models in mod_map.items():
                        if (
                            not re.match(r"^[A-Za-z0-9_-]+$", str(acc_id))
                            or not isinstance(models, list)
                            or not all(isinstance(m, str) and m.strip() for m in models)
                        ):
                            return {"ok": False, "error": f"invalid_account_models:{acc_id}"}
                        deduped = list(dict.fromkeys(m.strip() for m in models))
                        patched_text = _patch_section_key(
                            patched_text, f"accounts.{acc_id}", "models", _toml_literal(deduped)
                        )

                if "account_quota_overrides" in patch:
                    q_map = patch["account_quota_overrides"]
                    if not isinstance(q_map, Mapping):
                        return {"ok": False, "error": "invalid_type:account_quota_overrides"}
                    for acc_id, mq_table in q_map.items():
                        if not re.match(r"^[A-Za-z0-9_-]+$", str(acc_id)) or not isinstance(mq_table, Mapping):
                            return {"ok": False, "error": f"invalid_account_quota_overrides:{acc_id}"}
                        for model_key, tier_val in mq_table.items():
                            tier_norm = str(tier_val).strip().lower()
                            if tier_norm not in VALID_QUOTA_TIERS:
                                return {"ok": False, "error": f"invalid_quota_tier:{acc_id}.{model_key}"}
                            safe_key = f'"{str(model_key)}"' if not re.match(r"^[A-Za-z0-9_-]+$", str(model_key)) else str(model_key)
                            patched_text = _patch_section_key(
                                patched_text,
                                f"accounts.{acc_id}.model_quotas",
                                safe_key,
                                _toml_literal(tier_norm),
                            )

                for chain_field in ("role_chains", "council_chains"):
                    if chain_field in patch:
                        cmap = patch[chain_field]
                        if not isinstance(cmap, Mapping):
                            return {"ok": False, "error": f"invalid_type:{chain_field}"}
                        for slot, models in cmap.items():
                            if (
                                not re.match(r"^[A-Za-z0-9_-]+$", str(slot))
                                or not isinstance(models, list)
                                or not all(isinstance(m, str) for m in models)
                            ):
                                return {"ok": False, "error": f"invalid_chain:{chain_field}.{slot}"}
                            patched_text = _patch_section_key(
                                patched_text, f"routing.{chain_field}", str(slot), _toml_literal(models)
                            )

                # Step 3: Syntax + semantic validation + non-whitelist AST guard
                try:
                    after_parsed = tomllib.loads(patched_text)
                    parse_config_mapping(after_parsed)
                except Exception as exc:
                    return {"ok": False, "error": f"validation_failed:{exc}"}

                # Verify no non-whitelisted top-level sections or protected account keys changed
                for top_k in set(before_parsed.keys()) | set(after_parsed.keys()):
                    if top_k not in {"routing", "accounts"} and before_parsed.get(top_k) != after_parsed.get(top_k):
                        return {"ok": False, "error": f"ast_guard_violation:{top_k}"}
                before_accs = before_parsed.get("accounts") or {}
                after_accs = after_parsed.get("accounts") or {}
                for acc_id, b_acc in before_accs.items():
                    a_acc = after_accs.get(acc_id, {})
                    for protected_key in ("kind", "family", "harness", "secret_uri", "daily_budget", "attempt_reserve"):
                        if b_acc.get(protected_key) != a_acc.get(protected_key):
                            return {"ok": False, "error": f"ast_guard_violation:{acc_id}.{protected_key}"}

                # Step 4: Rolling 0600 backup
                backup_id: str | None = None
                if self.config_path.is_file():
                    bdir = self.config_path.parent / "backups"
                    bdir.mkdir(parents=True, exist_ok=True)
                    os.chmod(bdir, 0o700)
                    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                    backup_id = f"config.{ts}.{current_etag[:8]}.toml"
                    bpath = bdir / backup_id
                    bpath.write_text(original_text, encoding="utf-8")
                    os.chmod(bpath, 0o600)
                    # Prune old backups beyond MAX_ROLLING_BACKUPS
                    old = sorted(bdir.glob("config.*.toml"), reverse=True)[MAX_ROLLING_BACKUPS:]
                    for stale in old:
                        stale.unlink(missing_ok=True)

                # Step 5: Private 0600 mkstemp write + fsync + os.replace
                fd, tmp_name = tempfile.mkstemp(prefix=".config.toml.tmp.", dir=str(self.config_path.parent))
                tmp_path = Path(tmp_name)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as tfh:
                        tfh.write(patched_text)
                        tfh.flush()
                        os.fsync(tfh.fileno())
                    os.replace(tmp_path, self.config_path)
                except Exception:
                    tmp_path.unlink(missing_ok=True)
                    raise

                return {
                    "ok": True,
                    "new_etag": self.compute_etag(),
                    "backup_id": backup_id,
                }
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _credential_type_for_account(kind: str, secret_uri: str | None) -> str:
    if kind == "subscription_oauth":
        return "cli_oauth"
    if not secret_uri:
        return "none"
    prefix = secret_uri.split("://", 1)[0]
    return {"op": "onepassword", "env": "env_var", "file": "file", "cmd": "command", "keychain": "keychain"}.get(
        prefix, "uri_ref"
    )


class ControlService:
    """Transport-agnostic control plane shared across MCP App (v0.2) and Studio GUI (v0.3)."""

    def __init__(
        self,
        config: GridConfig,
        state_db: StateDB,
        *,
        engine: WorkflowEngine | None = None,
        config_path: Path | None = None,
    ) -> None:
        self.config = config
        self.state_db = state_db
        self.engine = engine or WorkflowEngine(config, state_db)
        self.patcher = SurgicalTomlPatcher(config_path)
        self._idempotency_cache: dict[str, dict[str, Any]] = {}

    def _reload_config_if_present(self) -> None:
        if self.patcher.config_path.is_file():
            try:
                self.config = load_config(self.patcher.config_path)
                self.engine.config = self.config
                self.engine.selector = SmartSelector(self.config, self.state_db)
            except ConfigError:
                pass

    def _active_cooldowns(self) -> dict[str, dict[str, Any]]:
        now_iso = datetime.now(timezone.utc).isoformat()
        out: dict[str, dict[str, Any]] = {}
        with self.state_db.read_conn() as conn:
            rows = conn.execute(
                "SELECT scope_key, failure_class, reason, reset_at FROM cooldowns WHERE reset_at > ?",
                (now_iso,),
            ).fetchall()
        for r in rows:
            try:
                reset_ms = int(datetime.fromisoformat(str(r["reset_at"])).timestamp() * 1000)
            except ValueError:
                reset_ms = 0
            out[str(r["scope_key"])] = {
                "failure_class": str(r["failure_class"]),
                "reason": sanitize_text(str(r["reason"])),
                "reset_at": str(r["reset_at"]),
                "cooldown_until_ms": reset_ms,
            }
        return out

    def _list_recent_tasks(self, limit: int = 12) -> list[dict[str, Any]]:
        with self.state_db.read_conn() as conn:
            rows = conn.execute(
                "SELECT task_id, playbook_id, status, title, created_at, updated_at FROM tasks "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def recent_tasks(self) -> dict[str, Any]:
        """Recover a lost task ID without exposing other tasks' prompts or workspaces."""
        from .workflow.runtime import inspect_worker
        fields = ("task_id", "playbook_id", "status", "created_at", "updated_at")
        tasks = []
        for item in self._list_recent_tasks():
            if item["status"] == "running":
                item = inspect_worker(self.state_db, item["task_id"]) or item
            tasks.append({k: item[k] for k in fields})
        return {"ok": True, "tasks": tasks}

    @staticmethod
    def read_deliverables(task: Mapping[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        if not task.get("deliverables_path"):
            return None, []
        try:
            data = json.loads(Path(task["deliverables_path"]).read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data, []
        except (OSError, ValueError):
            pass
        return None, ["deliverables_unreadable"]

    def _route_preview(self) -> dict[str, list[dict[str, Any]]]:
        selector = SmartSelector(self.config, self.state_db)
        previews: dict[str, list[dict[str, Any]]] = {}
        impl_family: str | None = None
        for role in ("architect", "implementer", "verifier"):
            caps = ("reasoning", "architecture") if role == "architect" else (("backend_code",) if role == "implementer" else ("verification",))
            ex_fams = (impl_family,) if (role == "verifier" and impl_family) else ()
            stage = StageRequirement(
                stage_id=f"preview_{role}",
                role_type=role,
                required_capabilities=caps,
                preferred_tier=ModelTier.FLAGSHIP if role == "architect" else ModelTier.BALANCED,
                exclude_families=ex_fams,
            )
            ranked = selector.rank_routes(stage)
            if role == "implementer" and ranked:
                impl_family = ranked[0].route.family
            previews[role] = [
                {
                    "route_id": item.route.route_id,
                    "model": item.route.model,
                    "family": item.route.family,
                    "cost_mode": item.route.cost_mode.value,
                    "score": item.score,
                }
                for item in ranked[:6]
            ]
        return previews

    def subscription_usage(
        self, routes: Sequence[RouteSpec], pool_states: Mapping[str, Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """One entry per subscription and pool, including unavailable and exhausted pools."""
        states = shared_pool_states(routes, pool_states)
        accounts = {
            aid: {"account_id": aid, "channel_label": self._channel_label(acc.harness, aid),
                  "harness": acc.harness, "enabled": acc.enabled, "quota_pools": []}
            for aid, acc in sorted(self.config.accounts.items()) if acc.kind != "metered_api"
        }
        seen = set()
        for route in routes:
            if route.cost_mode != CostMode.SUBSCRIPTION_QUOTA:
                continue
            pid = route.effective_quota_pool_id
            key = (route.account_id, pid)
            if key in seen:
                continue
            seen.add(key)
            account = accounts.setdefault(route.account_id, {
                "account_id": route.account_id, "channel_label": self._channel_label(route.harness, route.account_id),
                "harness": route.harness, "enabled": True, "quota_pools": [],
            })
            pool = states.get(pid, {})
            exhausted = bool(pool.get("exhausted") or pool.get("remaining_fraction") == 0)
            left = pool.get("remaining_fraction", route.remaining_fraction)
            if route.quota_freshness == "unknown":
                left = None
            windows = []
            if route.quota_freshness != "unknown" or exhausted:
                try:
                    windows = normalize_quota_windows(json.loads(pool.get("windows_json") or "[]"))
                except (ValueError, TypeError):
                    pass
            account["quota_pools"].append({
                "pool": pid.rsplit(":", 1)[-1], "quota_pool_id": pid,
                "quota_tier": route.quota_tier.value,
                "remaining_fraction": 0 if exhausted else left,
                "exhausted": exhausted,
                "freshness": route.quota_freshness,
                "source": route.quota_source,
                "observed_at": pool.get("observed_at") or route.quota_observed_at,
                "reset_time": pool.get("reset_at") or route.quota_reset_at,
                **({"latest_reading": pool["latest_reading"]} if pool.get("latest_reading") else {}),
                "windows": windows,
            })
        return list(accounts.values())

    def get_usage(self, *, refresh: bool = False) -> dict[str, Any]:
        # Reading usage must not enable a newly discovered client in a running task.
        probed = probe_local_harnesses(versions=False)
        snapshot: dict[str, Any] = {}
        sync_discovered_routes(self.config, self.state_db, probe_report=probed,
                               force_quota_probe=refresh, persist=False, out_snapshot=snapshot)
        pending = []
        refresh_failed = []
        if refresh:
            deadline = time.monotonic() + 16
            for key in snapshot.get("probe_targets", []):
                if not GLOBAL_QUOTA_PROBE_MANAGER.wait_for_pool(key, max(0, deadline - time.monotonic())):
                    pending.append(key)
                elif GLOBAL_QUOTA_PROBE_MANAGER.failure_count(key):
                    refresh_failed.append(key)
            sync_discovered_routes(self.config, self.state_db, probe_report=probed,
                                   trigger_async_probe=False, persist=False, out_snapshot=snapshot)
        return {"ok": True, "subscription_usage": self.subscription_usage(snapshot["routes"], snapshot["pool_states"]),
                "pending": pending, "refresh_failed": refresh_failed}

    def get_console_snapshot(self, *, tab: str | None = None) -> dict[str, Any]:
        self._reload_config_if_present()
        probed = probe_local_harnesses(versions=False)
        snapshot: dict[str, Any] = {}
        synced = sync_discovered_routes(self.config, self.state_db, probe_report=probed,
                                        trigger_async_probe=True, out_snapshot=snapshot)
        quota_by_account = {a["account_id"]: a["quota_pools"]
                            for a in self.subscription_usage(synced, snapshot["pool_states"])}
        cooldowns = self._active_cooldowns()

        routes_view: list[dict[str, Any]] = []
        for r in synced:
            cd = cooldowns.get(f"route:{r.route_id}") or cooldowns.get(f"account:{r.account_id}")
            routes_view.append(
                {
                    "route_id": r.route_id,
                    "node": r.node,
                    "harness": r.harness,
                    "account_id": r.account_id,
                    "channel_label": self._channel_label(r.harness, r.account_id),
                    "family": r.family,
                    "model": r.model,
                    "tier": r.tier.value,
                    "cost_mode": r.cost_mode.value,
                    "usable": r.usable,
                    "supports_model_selection": harness_supports_model_selection(r.harness),
                    "cooldown": cd,
                }
            )

        accounts_view: list[dict[str, Any]] = []
        budgets_view: list[dict[str, Any]] = []
        for acc_id, acc in sorted(self.config.accounts.items()):
            probe_info = probed.get(acc.harness)
            supports_model_sel = harness_supports_model_selection(acc.harness)
            effective_models = (
                list(acc.models)
                if supports_model_sel
                else list(DEFAULT_HARNESS_MODELS.get(acc.harness, ("profile-default",)))
            )
            accounts_view.append(
                {
                    "account_id": acc_id,
                    "display_name": acc.display_name,
                    "channel_label": self._channel_label(acc.harness, acc_id),
                    "kind": acc.kind,
                    **({"quota_pools": quota_by_account.get(acc_id, [])}
                       if acc.kind != "metered_api" else {}),
                    "family": acc.family,
                    "harness": acc.harness,
                    "enabled": acc.enabled,
                    "harness_installed": bool(probe_info.get("installed", False)) if isinstance(probe_info, Mapping) else True,
                    "probe_issue": probe_info.get("issue") if isinstance(probe_info, Mapping) else None,
                    "broken_path": probe_info.get("broken_path") if isinstance(probe_info, Mapping) else None,
                    "credential_type": _credential_type_for_account(acc.kind, acc.secret_uri),
                    "is_configured": bool(acc.kind == "subscription_oauth" or acc.secret_uri),
                    "supports_model_selection": supports_model_sel,
                    "models": effective_models,
                }
            )
            if acc.kind == "metered_api":
                summary = self.state_db.get_daily_spend_summary(acc_id)
                budgets_view.append(
                    {
                        "account_id": acc_id,
                        "currency": acc.currency,
                        "settled": round(float(summary["settled"]), 4),
                        "reserved": round(float(summary["reserved"]), 4),
                        "daily_budget": acc.daily_budget,
                    }
                )

        return enforce_response_size_guard(
            {
                "ok": True,
                "schema": CONTROL_SCHEMA_VERSION,
                "view": "console",
                "active_tab": tab or "rosters",
                "version": __version__,
                "server_epoch_ms": int(time.time() * 1000),
                "config_etag": self.patcher.compute_etag(),
                "routing": {
                    "mode": self.config.routing.mode,
                    "strategy": self.config.routing.strategy,
                    "prefer_subscription_over_metered": self.config.routing.prefer_subscription_over_metered,
                    "enforce_cross_family_review": self.config.routing.enforce_cross_family_review,
                    "preferred_families": list(self.config.routing.preferred_families),
                    "role_chains": {k: list(v) for k, v in self.config.routing.role_chains.items()},
                    "council_chains": {k: list(v) for k, v in self.config.routing.council_chains.items()},
                },
                "playbooks": [{"id": p.playbook_id, "title": p.title} for p in list_playbooks()],
                "routes": routes_view,
                "accounts": accounts_view,
                "budgets": budgets_view,
                "route_preview": self._route_preview(),
                "recent_tasks": self._list_recent_tasks(10),
                "backups": self.patcher.list_backups(),
                "config_toml_redacted": self.patcher.read_redacted_text(),
            }
        )

    def get_monitor_snapshot(self, *, task_id: str | None = None) -> dict[str, Any]:
        self._reload_config_if_present()
        recent = self._list_recent_tasks(8)
        target_id = task_id or (recent[0]["task_id"] if recent else None)
        active_task = self.state_db.get_task(target_id) if target_id else None
        events = self.state_db.list_events(target_id)[-50:] if target_id else []
        artifacts_manifest = self._artifacts_manifest(target_id) if target_id else []
        cooldowns = self._active_cooldowns()

        return enforce_response_size_guard(
            {
                "ok": True,
                "schema": CONTROL_SCHEMA_VERSION,
                "view": "monitor",
                "server_epoch_ms": int(time.time() * 1000),
                "pool_mini_bar": {
                    "active_cooldowns": len(cooldowns),
                    "prefer_subscription_over_metered": self.config.routing.prefer_subscription_over_metered,
                },
                "active_task": active_task,
                "events": events,
                "last_seq": events[-1]["seq"] if events else 0,
                "artifacts_manifest": artifacts_manifest,
                "recent_tasks": recent,
            }
        )

    def _artifacts_manifest(self, task_id: str) -> list[dict[str, Any]]:
        run_dir = self.engine.runs_dir / task_id
        manifest: list[dict[str, Any]] = []
        candidates = [
            ("decision", run_dir / "council" / "decision.md"),
            ("analyst_a", run_dir / "council" / "analyst_a.md"),
            ("analyst_b", run_dir / "council" / "analyst_b.md"),
            ("analyst_c", run_dir / "council" / "analyst_c.md"),
            ("proof", run_dir / "proof.md"),
        ]
        candidates.extend(("stage_" + path.stem, path) for path in sorted((run_dir / "stages").glob("*.md"))
                          if re.fullmatch("[a-z0-9_]{1,32}", path.stem))
        for key, path in candidates:
            if path.is_file():
                raw = path.read_bytes()
                manifest.append(
                    {
                        "artifact": key,
                        "size_bytes": len(raw),
                        "sha256": sha256_bytes(raw),
                    }
                )
        return manifest

    def reconcile_chat_notification(
        self,
        *,
        task_id: str,
        plan_id: str | None = None,
        task_status: str | None = None,
        last_seq: int = 0,
        ack_keys: Sequence[str] | None = None,
        add_outbox: Sequence[Sequence[str]] | None = None,
        remove_outbox_keys: Sequence[str] | None = None,
        ack_terminal: str | None = None,
    ) -> dict[str, Any]:
        rec = self.state_db.get_chat_notification(task_id)
        expected_plan_id = rec["plan_id"] if rec and rec.get("plan_id") else None
        if expected_plan_id is None and re.fullmatch(r"tsk_[0-9a-f]{10}", task_id):
            candidate = "pln_" + task_id[4:]
            if (self.engine.runs_dir / "_plans" / f"{candidate}.launch.json").is_file():
                expected_plan_id = candidate

        clean_plan = str(plan_id).strip() if isinstance(plan_id, str) and plan_id.strip() else None
        authorized = bool(clean_plan and expected_plan_id and clean_plan == expected_plan_id)
        if not authorized:
            return {
                "authorized": False,
                "plan_id": None,
                "notify_pending": False,
                "acked_keys": [],
                "outbox": [],
                "terminal_acked_status": None,
            }

        if rec is None:
            rec = self.state_db.register_chat_notification(
                task_id, plan_id=expected_plan_id, notify_pending=True
            )
        if ack_keys or add_outbox or remove_outbox_keys or ack_terminal:
            rec = self.state_db.update_chat_notification(
                task_id,
                plan_id=expected_plan_id,
                ack_keys=list(ack_keys or ()),
                add_outbox=[list(x) for x in (add_outbox or ()) if isinstance(x, (list, tuple)) and len(x) == 3],
                remove_outbox_keys=list(remove_outbox_keys or ()),
                ack_terminal=ack_terminal,
            )

        terminal_statuses = {"ready_to_apply", "completed", "applied", "failed", "rolled_back"}
        current_terminal_token: str | None = None
        if task_status in terminal_statuses:
            current_terminal_token = f"failed:{last_seq}" if task_status == "failed" else str(task_status)

        if current_terminal_token and rec["terminal_acked_status"] == current_terminal_token:
            effective_pending = False
        elif rec["terminal_acked_status"] and not rec["terminal_acked_status"].startswith("failed:"):
            effective_pending = bool(rec["notify_pending"])
        else:
            effective_pending = True

        return {
            "authorized": True,
            "plan_id": expected_plan_id,
            "notify_pending": effective_pending,
            "acked_keys": rec["acked_keys"],
            "outbox": rec["outbox"],
            "terminal_acked_status": rec["terminal_acked_status"],
        }

    def poll_events(
        self,
        *,
        task_id: str,
        after_seq: int = 0,
        limit: int = 100,
        plan_id: str | None = None,
        ack_keys: Sequence[str] | None = None,
        add_outbox: Sequence[Sequence[str]] | None = None,
        remove_outbox_keys: Sequence[str] | None = None,
        ack_terminal: str | None = None,
    ) -> dict[str, Any]:
        from .workflow.runtime import inspect_worker, timings
        task = inspect_worker(self.state_db, task_id)
        if not task:
            return {"ok": False, "error": f"task_not_found:{task_id}"}
        limit = max(1, min(int(limit), 100))
        events = self.state_db.list_events(task_id)
        last_total_seq = int(events[-1]["seq"]) if events else 0
        all_events = [ev for ev in events if int(ev["seq"]) > int(after_seq)]
        sliced = all_events[:limit]
        next_seq = int(sliced[-1]["seq"]) if sliced else int(after_seq)
        timing_info = timings(task, events)
        progress = self.council_progress(task, events)
        execution_summary = self.build_execution_summary(task, events, progress, timing_info)
        chat_notify = self.reconcile_chat_notification(
            task_id=task_id,
            plan_id=plan_id,
            task_status=str(task["status"]),
            last_seq=last_total_seq,
            ack_keys=ack_keys,
            add_outbox=add_outbox,
            remove_outbox_keys=remove_outbox_keys,
            ack_terminal=ack_terminal,
        )
        return enforce_response_size_guard(
            {
                "ok": True,
                "schema": CONTROL_SCHEMA_VERSION,
                "task_id": task_id,
                "playbook_id": task["playbook_id"],
                "status": task["status"],
                "events": sliced,
                "timings": timing_info,
                "next_seq": next_seq,
                "has_more": len(all_events) > limit,
                "artifacts_manifest": self._artifacts_manifest(task_id),
                "council_progress": progress,
                "execution_summary": execution_summary,
                "blocker": self.build_blocker_summary(task_id, task["status"], events),
                "chat_notify": chat_notify,
            }
        )

    def council_progress(self, task: Mapping[str, Any], events: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
        roster = next(
            (ev["tech_detail"].get("roster", []) for ev in reversed(events)
             if ev["event_type"] == "execution_plan_announced"),
            [],
        )
        states = {}
        models = {}
        assignments = {}
        planned = {item["stage_id"]: item.get("route_id") for item in roster if not item["skipped"]}
        routes = {}
        for ev in events:
            seat = ev.get("stage_id")
            detail = ev.get("tech_detail") or {}
            if seat and ev["event_type"] == "stage_started" and detail.get("model"):
                models[seat] = detail["model"]
                routes[seat] = detail.get("route_id")
                assignments[seat] = {
                    "model": detail["model"], "observed": False,
                    "channel": detail.get("channel"), "cost_mode": detail.get("cost_mode"),
                    "priority": detail.get("priority"),
                }
            if seat and ev["event_type"] == "stage_completed" and detail.get("observed_model"):
                models[seat] = detail["observed_model"]
                if seat in assignments:
                    assignments[seat].update(model=detail["observed_model"], observed=True)
            state = {
                "stage_started": "running",
                "stage_completed": "complete",
                "stage_invalid_report": "invalid",
                "seat_skipped": "skipped",
                "stage_failed": "failed",
                "stage_timeout": "failed",
                "task_failed_closed": "failed",
                "route_failover": "switching" if ev["tech_detail"].get("next_route") else "waiting",
                "waiting_quota": "waiting",
            }.get(ev["event_type"])
            if state and ev.get("stage_id"):
                states[ev["stage_id"]] = state
        active = [seat for seat in planned if states.get(seat) != "skipped"]
        if task["status"] in {"failed", "cancelled"}:
            for seat in active:
                if states.get(seat) in {None, "pending", "running", "switching", "waiting"}:
                    states[seat] = "cancelled"
        reviews = [seat for seat in active if seat.startswith("analyst_")]
        summary = None
        terminal_details = {}
        files = []
        if task["status"] in ("ready_to_apply", "completed", "applied", "rolled_back"):
            decision = self.engine.runs_dir / str(task["task_id"]) / "council" / "decision.md"
            if task["playbook_id"] == "council_decision":
                snapshot = self.state_db.get_routing_snapshot(only_usable=False)
                terminal_details["subscription_usage"] = self.subscription_usage(
                    snapshot["routes"], snapshot["pool_states"]
                )
                proof, _ = self.read_deliverables({"deliverables_path": decision.parent.parent / "deliverables.json"})
                for assignment in (proof or {}).get("verification", {}).get("routes_used", []):
                    if assignment.get("stage") == "decision" and "same_family_analysts" in assignment:
                        terminal_details["same_family_analysts"] = assignment["same_family_analysts"]
            if task["playbook_id"] != "council_decision" and active:
                run = decision.parent.parent
                decision = run / "stages" / (active[-1] + ".md")
                proof, _ = self.read_deliverables({"deliverables_path": run / "deliverables.json"})
                preview = (proof or {}).get("preview")
                if isinstance(preview, dict) and isinstance(preview.get("files_changed"), list):
                    files = preview["files_changed"][:30]
            if decision.is_file():
                try:
                    with decision.open(encoding="utf-8") as stream:
                        content = stream.read(65537)
                    if task["playbook_id"] == "council_decision":
                        summary = decision_summary(content, 65536, formatted=True)
                    else:
                        lines = [line.strip() for line in content[:4096].splitlines() if line.strip()]
                        summary = "\n".join(lines[:14])[:1200]
                except (OSError, UnicodeError):
                    summary = None
        return {
            "completed_reviews": sum(states.get(seat) == "complete" for seat in reviews),
            "total_reviews": len(reviews),
            "seats": [{"stage_id": seat, "state": states.get(seat, "pending")} for seat in active],
            "models": models,
            "subscriptions": {ev["stage_id"]: ev["tech_detail"]["account_id"] for ev in events
                              if ev.get("event_type") == "stage_started" and ev.get("stage_id") in active
                              and (ev.get("tech_detail") or {}).get("account_id")},
            "files": files,
            "roster": roster,
            "assignments": {seat: assignments[seat] for seat in active if seat in assignments},
            "switched": [seat for seat in active if assignments.get(seat, {}).get("priority")
                         or (planned[seat] and routes.get(seat) and routes[seat] != planned[seat])],
            "next_wakeup_at": task.get("next_wakeup_at"),
            "summary": summary,
            **terminal_details,
        }

    def build_blocker_summary(
        self,
        task_id: str,
        status: str,
        all_events: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Extract concise failure/pause diagnostics so chat hosts can report why a task blocked."""
        if status not in {"failed", "waiting_quota"}:
            return None
        stage_id: str | None = None
        code: str | None = None
        user_message: str | None = None
        next_wakeup_at = None
        failed_stages: list[dict[str, str]] = []
        for ev in reversed(all_events):
            ev_type = ev.get("event_type")
            if ev_type == "worker_resumed":
                break
            if ev_type not in {
                "stage_failed", "stage_timeout", "task_failed_closed", "waiting_quota",
                "task_waiting_quota", "stage_invalid_report", "task_failed",
            }:
                continue
            detail = ev.get("tech_detail") or {}
            event_code = detail.get("code") or detail.get("error_code")
            if ev_type in {"waiting_quota", "task_waiting_quota"}:
                if status != "waiting_quota":
                    continue
                next_wakeup_at = detail.get("next_wakeup_at")
                event_code = "pool_busy" if detail.get("pool_busy") else (event_code or "waiting_quota")
            if ev_type == "task_failed" and detail.get("failed_stages"):
                # Quorum loss is a consequence. Keep the affected seat and its cause together.
                failed_stages = [
                    {"stage_id": str(item["stage_id"]), "code": str(item["error_code"])}
                    for item in detail["failed_stages"]
                    if isinstance(item, Mapping) and item.get("stage_id") and item.get("error_code")
                ]
                if failed_stages:
                    root = next((s for s in failed_stages if "permission" in s["code"]), failed_stages[0])
                    stage_id, event_code = root["stage_id"], root["code"]
                else:
                    event_code = event_code or "quorum_insufficient"
            if not user_message:
                user_message = str(ev.get("user_message") or "").strip() or None
            stage_id = stage_id or ev.get("stage_id")
            if code is None and event_code:
                code = str(event_code)
            if code:
                break
        if not user_message and all_events:
            last = all_events[-1]
            stage_id = stage_id or last.get("stage_id")
            user_message = str(last.get("user_message") or "").strip() or None
            tech = last.get("tech_detail")
            if not code and isinstance(tech, Mapping) and tech.get("code"):
                code = str(tech["code"])

        detail_excerpt: str | None = None
        run_dir = self.engine.runs_dir / task_id
        candidates: list[Path] = []
        if stage_id:
            candidates.append(run_dir / "stages" / f"{stage_id}.rejected.md")
        stages_dir = run_dir / "stages"
        if stages_dir.is_dir():
            candidates.extend(sorted(stages_dir.glob("*.rejected.md")))
        candidates.append(run_dir / "stage_errors.log")
        # A rejected verdict may contain model prose unrelated to the validation error.
        for path in ([] if code == "invalid_adjudication" else candidates):
            if path.is_file():
                try:
                    raw = path.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    continue
                if raw:
                    detail_excerpt = sanitize_text(raw)[-1500:]
                    break

        code = code or ("waiting_quota" if status == "waiting_quota" else "unknown_failure")
        code_lc = code.lower()
        reason_zh, reason_en = "执行受阻", "Execution blocked"
        if code_lc == "pool_busy":
            reason_zh, reason_en = "并发槽位已满", "Concurrency limit reached"
            suggested_actions = ["等待其他任务释放槽位，再从断点继续。已完成的报告会保留。"]
            suggested_actions_en = ["Wait for a slot to free up, then resume. Saved reports are retained."]
        elif code_lc in {"permission_denied", "permission_cancelled", "verifier_read_denied", "turn_cancelled"}:
            reason_zh, reason_en = {
                "permission_denied": ("工具权限被拒绝", "Tool permission denied"),
                "permission_cancelled": ("工具授权请求被取消", "Tool permission request cancelled"),
                "verifier_read_denied": ("验证席读取权限不足", "Verifier read access denied"),
                "turn_cancelled": ("模型执行被取消", "Model turn cancelled"),
            }[code_lc]
            suggested_actions = ["核对受阻席位的工具请求和工作目录，仅允许必要操作，确认后从断点恢复。"]
            suggested_actions_en = ["Check the seat's tool request and workspace. Allow only required operations, then resume."]
        elif code_lc in {"invalid_resume_plan", "invalid_resume_checkpoint", "invalid_stage_artifact"}:
            reason_zh, reason_en = "已保存的计划、断点或产物未通过校验", "Saved run data failed validation"
            suggested_actions = ["从可信备份还原对应文件和工作区，核对一致后再恢复，避免重复执行。"]
            suggested_actions_en = ["Restore the affected files and workspace from a trusted backup before resuming."]
        elif code_lc == "partial_write":
            reason_zh, reason_en = "中断前已产生部分改动", "Partial changes detected"
            suggested_actions = ["先核对工作区差异和已保存的修改，避免重复写入。"]
            suggested_actions_en = ["Review the workspace diff and saved changes before continuing."]
        elif status == "waiting_quota":
            reason_zh, reason_en = {
                "quota_exhausted": ("订阅窗口额度已耗尽", "Subscription window exhausted"),
                "quota_critical": ("订阅窗口余量仅剩 1% 或更少", "Subscription window at or below 1%"),
                "rate_limit_429": ("渠道短时限流", "Temporary rate limit"),
            }.get(code_lc, ("等待可用额度或独立席位", "Waiting for quota or an independent seat"))
            suggested_actions = [
                ("暂停时间结束后可检查渠道。" if next_wakeup_at else "额度重置时间未知，请先核实渠道余量。"),
                "如需立即执行，可重新配置并改选其他可用订阅渠道。",
            ]
            suggested_actions_en = [
                ("Check availability after the pause." if next_wakeup_at else "Reset time unknown. Check quota first."),
                "Reconfigure with another available subscription channel to start sooner.",
            ]
        elif any(k in code_lc for k in ("quota", "rate_limit", "429", "cooldown", "all_routes_exhausted")):
            reason_zh, reason_en = "额度或可用线路受限", "Quota or route unavailable"
            suggested_actions = [
                "检查订阅渠道的可用额度，恢复后从断点继续，或改选其他可用订阅渠道。",
            ]
            suggested_actions_en = [
                "Check subscription quota, then resume when quota is available or select another channel.",
            ]
        elif "timeout" in code_lc or "deadline" in code_lc:
            reason_zh, reason_en = "阶段执行超时", "Stage timed out"
            suggested_actions = [
                "查看超时环节日志，确认卡住的位置。可缩小任务范围或换用响应更快的模型后重试。",
            ]
            suggested_actions_en = [
                "Check the timed-out stage logs, then retry with a smaller scope or faster model.",
            ]
        elif any(k in code_lc for k in ("worker_lost", "worker_error", "interrupt")):
            reason_zh, reason_en = "执行进程中断", "Worker interrupted"
            suggested_actions = [
                "检查目标工作区与最后一次调用日志，确认无残留冲突后从断点恢复。",
            ]
            suggested_actions_en = ["Inspect the workspace and last run log, then resume from the checkpoint."]
        elif code_lc == "invalid_adjudication":
            from .server.humanizer import humanize_adjudication_resume, humanize_invalid_review
            from .workflow.adjudication import latest_adjudication_reasons

            reasons = latest_adjudication_reasons(all_events, stage_id)
            reason_zh = humanize_invalid_review(stage_id or "decision", code_lc, invalid_reasons=reasons, locale="zh")
            reason_en = humanize_invalid_review(stage_id or "decision", code_lc, invalid_reasons=reasons, locale="en")
            user_message = humanize_invalid_review(stage_id or "decision", code_lc, invalid_reasons=reasons)
            suggested_actions = [
                humanize_adjudication_resume(task_id, locale="zh"),
                "查看 stages/decision.invalid.md（如有）或 stage_errors.log。",
            ]
            suggested_actions_en = [
                humanize_adjudication_resume(task_id, locale="en"),
                "Check stages/decision.invalid.md if present, or stage_errors.log.",
            ]
        elif code_lc == "incomplete_review" or any(k in code_lc for k in ("quorum", "invalid", "empty", "preamble")):
            reason_zh, reason_en = "有效报告不足", "Insufficient valid reports"
            suggested_actions = [
                "查看缺席或无效席位的错误详情（stage_errors.log）。",
                "重新配置并更换异常席位模型，或调整并行评审人数后重试。",
            ]
            suggested_actions_en = [
                "Check stage_errors.log for missing or invalid reviews.",
                "Replace the affected model or adjust the review seats, then retry.",
            ]
        elif any(k in code_lc for k in ("gate", "check", "repair", "verify", "fail_closed")):
            reason_zh, reason_en = "验证未通过", "Verification failed"
            suggested_actions = [
                "查看 stage_errors.log 与失败的验证输出，确认具体报错原因。",
                "修正问题或调整验证命令后重新执行。",
            ]
            suggested_actions_en = [
                "Check stage_errors.log and the failed verification output.",
                "Fix the issue or adjust the verification command, then rerun.",
            ]
        else:
            suggested_actions = [
                "查看失败环节详情与 stage_errors.log 确认原因。",
                "重新配置模型或从断点恢复执行。",
            ]
            suggested_actions_en = [
                "Check the failed stage details and stage_errors.log.",
                "Reconfigure the model or resume from the checkpoint.",
            ]
        if status == "waiting_quota":
            suggested_actions.insert(0, f"任务不会自动重试。恢复后请手动运行 hgrid resume {task_id}。")
            suggested_actions_en.insert(0, f"No automatic retries. When available, run hgrid resume {task_id}.")
        return {
            "status": status,
            "stage_id": stage_id,
            "code": code,
            **({"auto_resume": False, "resume_command": f"hgrid resume {task_id}"} if status == "waiting_quota" else {}),
            "user_message": sanitize_text(user_message) if user_message else None,
            "detail_excerpt": detail_excerpt,
            "reason_zh": reason_zh,
            "reason_en": reason_en,
            "failed_stages": failed_stages,
            **({"invalid_reasons": reasons} if code_lc == "invalid_adjudication" else {}),
            "next_wakeup_at": next_wakeup_at,
            "suggested_actions": suggested_actions,
            "suggested_actions_en": suggested_actions_en,
        }

    @staticmethod
    def _workflow_mode_label(mode: str, parallel: bool = False) -> tuple[str, str]:
        if mode == "council":
            return ("并行决策", "Council")
        if mode == "relay":
            return ("接力实现", "Relay")
        if mode == "custom":
            return ("自定义并行", "Custom Parallel") if parallel else ("自定义串行", "Custom Sequential")
        return (mode, mode)

    def build_execution_summary(
        self,
        task: Mapping[str, Any],
        events: Sequence[Mapping[str, Any]],
        progress: Mapping[str, Any] | None,
        timing_info: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        """Build structured summary of final workflow, per-stage models/timings, and deviations from preset."""
        task_id = str(task.get("task_id") or "")
        playbook_id = str(task.get("playbook_id") or "")
        plan_id = "pln_" + task_id.removeprefix("tsk_") if task_id.startswith("tsk_") else ""
        plan_rec = self.load_plan(plan_id) if plan_id else None
        actual_wf = {}
        run_plan_path = self.engine.runs_dir / task_id / "plan.json"
        workflow_paths = [run_plan_path]
        if plan_rec:
            workflow_paths.append(self.engine.runs_dir / "_plans" / f"{plan_id}.launch.json")
        for path in workflow_paths:
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(record, Mapping) and isinstance(record.get("workflow"), Mapping):
                actual_wf = record["workflow"]
                break
        if not actual_wf and isinstance((plan_rec or {}).get("workflow"), Mapping):
            actual_wf = plan_rec["workflow"]
        actual_mode = str(
            actual_wf.get("workflow_mode")
            or (plan_rec or {}).get("workflow_mode")
            or ("council" if playbook_id == "council_decision" else "relay")
        )
        actual_parallel = bool(actual_wf.get("parallel", actual_mode == "council"))
        wf_label_zh, wf_label_en = self._workflow_mode_label(actual_mode, actual_parallel)
        wf_title = str(actual_wf.get("workflow_title") or "").strip() or None

        prog = progress or {}
        roster = prog.get("roster") or []
        roster_by_id = {str(r.get("stage_id")): r for r in roster if isinstance(r, Mapping) and r.get("stage_id")}
        assignments = prog.get("assignments") or {}
        subscriptions = prog.get("subscriptions") or {}
        seats = prog.get("seats") or []
        switched = set(prog.get("switched") or [])

        timings_map = timing_info or {}
        stages_ms = timings_map.get("stages_ms") if isinstance(timings_map.get("stages_ms"), Mapping) else {}
        stage_exec_ms = (
            timings_map.get("stage_execution_ms")
            if isinstance(timings_map.get("stage_execution_ms"), Mapping)
            else {}
        )

        # Match failover reasons to the route that actually started.
        failover_reasons: dict[str, str] = {}
        route_reasons: dict[tuple[str, str], str] = {}
        for ev in events:
            sid = ev.get("stage_id")
            if not sid:
                continue
            detail = ev.get("tech_detail") or {}
            if ev.get("event_type") == "route_failover" and detail.get("next_route") and detail.get("code"):
                route_reasons[sid, detail["next_route"]] = detail["code"]
            elif ev.get("event_type") == "stage_started":
                reason = detail.get("reason") or route_reasons.pop((sid, detail.get("route_id")), None)
                if reason:
                    failover_reasons[sid] = reason

        stages_out: list[dict[str, Any]] = []
        active_stage_ids: list[str] = []
        for seat in seats:
            sid = str(seat.get("stage_id") or "")
            if not sid:
                continue
            active_stage_ids.append(sid)
            r = roster_by_id.get(sid) or {}
            a = assignments.get(sid) if isinstance(assignments, Mapping) else None
            a = a if isinstance(a, Mapping) else {}
            dur = stage_exec_ms.get(sid)
            if dur is None:
                dur = stages_ms.get(sid)
            stages_out.append(
                {
                    "stage_id": sid,
                    "title": r.get("title") or sid,
                    "state": seat.get("state", "pending"),
                    "planned_route_id": r.get("route_id"),
                    "planned_model": r.get("model"),
                    "planned_channel": r.get("channel_label") or r.get("harness"),
                    "final_model": a.get("model") or r.get("model"),
                    "observed": bool(a.get("observed", False)),
                    "channel": a.get("channel") or r.get("channel_label") or r.get("harness"),
                    "subscription": subscriptions.get(sid) if isinstance(subscriptions, Mapping) else None,
                    "priority": a.get("priority"),
                    "cost_mode": a.get("cost_mode") or r.get("cost_mode"),
                    "switched": sid in switched,
                    "duration_ms": dur,
                }
            )

        changes: list[dict[str, Any]] = []
        preset = (plan_rec or {}).get("preset_snapshot")
        if isinstance(preset, Mapping):
            preset_mode = str(preset.get("workflow_mode") or "")
            preset_parallel = bool(preset.get("parallel", preset_mode == "council"))
            if preset_mode and (preset_mode != actual_mode or (actual_mode == "custom" and preset_parallel != actual_parallel)):
                p_zh, p_en = self._workflow_mode_label(preset_mode, preset_parallel)
                changes.append(
                    {
                        "kind": "workflow_mode",
                        "from": preset_mode,
                        "to": actual_mode,
                        "summary_zh": f"流程模式由「{p_zh}」调整为「{wf_label_zh}」",
                        "summary_en": f"Workflow changed from {p_en} to {wf_label_en}",
                    }
                )
            preset_stages = [s for s in (preset.get("stages") or []) if isinstance(s, Mapping)]
            preset_active = {str(s["stage_id"]): s for s in preset_stages if s.get("stage_id") and not s.get("skipped")}
            actual_active_set = set(active_stage_ids)
            if roster:
                for sid, ps in preset_active.items():
                    if sid not in actual_active_set:
                        changes.append(
                            {
                                "kind": "stage_removed",
                                "stage_id": sid,
                                "summary_zh": f"移除/跳过预设环节「{ps.get('title') or sid}」",
                                "summary_en": f"Removed/skipped preset stage {ps.get('title') or sid}",
                            }
                        )
                for st in stages_out:
                    sid = st["stage_id"]
                    if sid not in preset_active:
                        changes.append(
                            {
                                "kind": "stage_added",
                                "stage_id": sid,
                                "summary_zh": f"新增环节「{st['title']}」（{st['planned_model'] or st['final_model'] or '未指定'}）",
                                "summary_en": f"Added stage {st['title']} ({st['planned_model'] or st['final_model'] or 'unspecified'})",
                            }
                        )
                    else:
                        ps = preset_active[sid]
                        p_route = ps.get("route_id")
                        c_route = st.get("planned_route_id")
                        if p_route and c_route and p_route != c_route:
                            p_model = ps.get("model") or p_route
                            c_model = st.get("planned_model") or c_route
                            changes.append(
                                {
                                    "kind": "user_model_override",
                                    "stage_id": sid,
                                    "from_route": p_route,
                                    "to_route": c_route,
                                    "from_model": p_model,
                                    "to_model": c_model,
                                    "summary_zh": f"环节「{st['title']}」确认前由预设 {p_model} 改选为 {c_model}",
                                    "summary_en": f"Stage {st['title']} changed before launch from {p_model} to {c_model}",
                                }
                            )

        for st in stages_out:
            if st["switched"]:
                sid = st["stage_id"]
                prio = st.get("priority")
                reason = failover_reasons.get(sid)
                from_m = st.get("planned_model") or "原主选"
                to_m = st.get("final_model") or "替补模型"
                prio_zh = f"第 {int(prio)} 替补" if isinstance(prio, int) and prio > 0 else "替补"
                prio_en = f"backup #{int(prio)}" if isinstance(prio, int) and prio > 0 else "backup"
                reason_zh = f"（原因：{reason}）" if reason else ""
                reason_en = f" ({reason})" if reason else ""
                changes.append(
                    {
                        "kind": "runtime_failover",
                        "stage_id": sid,
                        "priority": prio,
                        "from_model": from_m,
                        "to_model": to_m,
                        "channel": st.get("channel"),
                        "subscription": st.get("subscription"),
                        "reason": reason,
                        "summary_zh": f"环节「{st['title']}」执行中由 {from_m} 切换至{prio_zh} {to_m}{reason_zh}",
                        "summary_en": f"Stage {st['title']} failed over from {from_m} to {prio_en} {to_m}{reason_en}",
                    }
                )

        return {
            "workflow_mode": actual_mode,
            "workflow_label_zh": wf_label_zh,
            "workflow_label_en": wf_label_en,
            "workflow_title": wf_title,
            "playbook_id": playbook_id,
            "parallel": actual_parallel,
            "total_ms": timings_map.get("total_ms"),
            "stages": stages_out,
            "preset_available": isinstance(preset, Mapping),
            "changes_from_preset": changes,
            "has_changes": bool(changes),
        }

    def read_artifact(
        self,
        *,
        task_id: str,
        artifact: str,
        offset_bytes: int = 0,
        max_bytes: int = DEFAULT_ARTIFACT_CHUNK_BYTES,
    ) -> dict[str, Any]:
        run_dir = self.engine.runs_dir / task_id
        mapping = {
            "analyst_a": run_dir / "council" / "analyst_a.md",
            "analyst_b": run_dir / "council" / "analyst_b.md",
            "analyst_c": run_dir / "council" / "analyst_c.md",
            "decision": run_dir / "council" / "decision.md",
            "proof": run_dir / "proof.md",
            "stage_errors": run_dir / "stage_errors.log",
        }
        if re.fullmatch("stage_[a-z0-9_]{1,32}", artifact):
            mapping[artifact] = run_dir / "stages" / (artifact[6:] + ".md")
        if artifact == "diff_summary":
            deliv_path = run_dir / "deliverables.json"
            if not deliv_path.is_file():
                return {"ok": False, "error": "artifact_not_found:diff_summary"}
            data, warnings = self.read_deliverables({"deliverables_path": deliv_path})
            if warnings or not data or not all(isinstance(data.get(k, {}), dict) for k in ("preview", "verification")):
                return {"ok": False, "error": "deliverables_unreadable"}
            summary_text = json.dumps(
                {
                    "files_changed": data.get("preview", {}).get("files_changed", []),
                    "verdict": data.get("verification", {}).get("verdict"),
                    "patch_sha256": data.get("verification", {}).get("patch_sha256"),
                },
                ensure_ascii=False,
                indent=2,
            )
            raw = summary_text.encode("utf-8")
        else:
            path = mapping.get(artifact)
            if path is None or not path.is_file():
                return {"ok": False, "error": f"artifact_not_found:{artifact}"}
            raw = sanitize_text(path.read_text(encoding="utf-8", errors="replace")).encode("utf-8")

        offset = max(0, int(offset_bytes))
        chunk_limit = max(1024, min(int(max_bytes), DEFAULT_ARTIFACT_CHUNK_BYTES))
        chunk = raw[offset : offset + chunk_limit]
        next_offset = offset + len(chunk)
        return enforce_response_size_guard(
            {
                "ok": True,
                "schema": CONTROL_SCHEMA_VERSION,
                "task_id": task_id,
                "artifact": artifact,
                "sha256": sha256_bytes(raw),
                "total_bytes": len(raw),
                "offset_bytes": offset,
                "next_offset": next_offset,
                "eof": next_offset >= len(raw),
                "chunk_utf8": chunk.decode("utf-8", errors="replace"),
            }
        )

    def patch_config(self, *, expected_etag: str, patch: Mapping[str, Any]) -> dict[str, Any]:
        res = self.patcher.apply_patch(expected_etag=expected_etag, patch=patch)
        if not res.get("ok"):
            return enforce_response_size_guard({"schema": CONTROL_SCHEMA_VERSION, **res})
        self._reload_config_if_present()
        return enforce_response_size_guard(
            {
                "ok": True,
                "schema": CONTROL_SCHEMA_VERSION,
                "new_etag": res["new_etag"],
                "backup_id": res["backup_id"],
                "route_preview": self._route_preview(),
                "config_toml_redacted": self.patcher.read_redacted_text(),
            }
        )

    def run_smoke(
        self,
        *,
        scope: str = "subscription_only",
        route_ids: Sequence[str] | None = None,
        allow_metered_cost: bool = False,
    ) -> dict[str, Any]:
        self._reload_config_if_present()
        probed = probe_local_harnesses()
        synced = sync_discovered_routes(self.config, self.state_db, probe_report=probed)
        to_probe: list[tuple[Any, Any]] = []
        skipped_results: list[dict[str, Any]] = []
        seen_harnesses: set[str] = set()
        seen_skipped_accounts: set[str] = set()
        for r in synced:
            if route_ids and r.route_id not in route_ids:
                continue
            if not r.usable:
                if not route_ids and r.account_id in seen_skipped_accounts:
                    continue
                seen_skipped_accounts.add(r.account_id)
                harness_info = probed.get(r.harness, {})
                reason = (
                    "broken_symlink"
                    if harness_info.get("issue") == "broken_symlink"
                    else "cli_not_installed"
                )
                entry: dict[str, Any] = {
                    "route_id": r.route_id,
                    "account_id": r.account_id,
                    "harness": r.harness,
                    "cost_mode": r.cost_mode.value,
                    "ok": False,
                    "skipped": True,
                    "reason": reason,
                }
                if harness_info.get("broken_path"):
                    entry["broken_path"] = harness_info["broken_path"]
                if harness_info.get("broken_target"):
                    entry["broken_target"] = harness_info["broken_target"]
                skipped_results.append(entry)
                continue
            if r.cost_mode == CostMode.METERED_API and (scope == "subscription_only" or allow_metered_cost is not True):
                if not route_ids and r.account_id in seen_skipped_accounts:
                    continue
                seen_skipped_accounts.add(r.account_id)
                skipped_results.append(
                    {
                        "route_id": r.route_id,
                        "account_id": r.account_id,
                        "harness": r.harness,
                        "cost_mode": r.cost_mode.value,
                        "ok": False,
                        "skipped": True,
                        "reason": (
                            "metered_api_skipped"
                            if scope == "subscription_only"
                            else "metered_cost_confirmation_required"
                        ),
                    }
                )
                continue
            if scope == "subscription_only" and r.cost_mode != CostMode.SUBSCRIPTION_QUOTA:
                continue
            if not route_ids and r.harness in seen_harnesses:
                continue
            adapter = self.engine.adapters.get(r.harness)
            if adapter is None:
                continue
            seen_harnesses.add(r.harness)
            to_probe.append((r, adapter))

        def _invoke_one(item: tuple[Any, Any]) -> dict[str, Any]:
            r, adapter = item
            req = HarnessRequest(
                task_id=f"smoke_{uuid.uuid4().hex[:6]}",
                stage_id="ui_smoke",
                route=r,
                prompt="Reply with exactly one word: OK",
                cwd=Path.cwd(),
                write_mode="read_only",
                timeout_seconds=30,
                extra_env=self.engine._build_env_for_account(r.account_id),
            )
            reservation = None
            if r.cost_mode == CostMode.METERED_API:
                account = self.config.accounts.get(r.account_id)
                if account and all(v and math.isfinite(v) and v > 0
                                   for v in (account.daily_budget, account.attempt_reserve)):
                    reservation = self.state_db.reserve_budget(
                        account_id=r.account_id, task_id=req.task_id, stage_id=req.stage_id,
                        reserve_amount=account.attempt_reserve, daily_budget=account.daily_budget,
                        currency=account.currency)
                if reservation is None:
                    return {"route_id": r.route_id, "account_id": r.account_id,
                            "harness": r.harness, "cost_mode": r.cost_mode.value,
                            "ok": False, "skipped": True, "reason": "budget_unavailable"}
            resp = None
            try:
                resp = adapter.invoke(req)
            finally:
                if reservation:
                    cost = resp.actual_cost if resp is not None else None
                    if cost is None or not math.isfinite(cost) or cost < 0:
                        cost = reservation.reserved_amount
                    self.state_db.settle_budget(reservation.reservation_id, cost)
            return {
                "route_id": r.route_id,
                "account_id": r.account_id,
                "harness": r.harness,
                "cost_mode": r.cost_mode.value,
                "ok": resp.exit_code == 0,
                "latency_ms": resp.duration_ms,
                "error_code": None if resp.exit_code == 0 else f"exit_{resp.exit_code}",
            }

        probed_results: list[dict[str, Any]] = []
        if len(to_probe) == 1:
            probed_results.append(_invoke_one(to_probe[0]))
        elif len(to_probe) > 1:
            with ThreadPoolExecutor(max_workers=min(len(to_probe), 4)) as pool:
                probed_results = list(pool.map(_invoke_one, to_probe))

        return enforce_response_size_guard(
            {
                "ok": True,
                "schema": CONTROL_SCHEMA_VERSION,
                "scope": scope,
                "results": probed_results + skipped_results,
            }
        )

    def task_action(
        self,
        *,
        action: str,
        task_id: str,
        expected_artifact_sha256: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if idempotency_key and idempotency_key in self._idempotency_cache:
            return self._idempotency_cache[idempotency_key]

        task = self.state_db.get_task(task_id)
        if not task:
            return {"ok": False, "error": f"task_not_found:{task_id}"}

        result: dict[str, Any]
        if action == "preview_apply":
            diff_res = self.read_artifact(task_id=task_id, artifact="diff_summary")
            result = {
                "ok": bool(diff_res.get("ok")),
                "schema": CONTROL_SCHEMA_VERSION,
                "action": "preview_apply",
                "task_id": task_id,
                "task_status": task["status"],
                "diff_preview": diff_res.get("chunk_utf8") if diff_res.get("ok") else None,
            }
        elif action == "apply":
            res = self.engine.apply_task(task_id)
            result = {"ok": True, "schema": CONTROL_SCHEMA_VERSION, "action": "apply", **res}
        elif action == "rollback":
            res = self.engine.rollback_task(task_id)
            result = {"ok": True, "schema": CONTROL_SCHEMA_VERSION, "action": "rollback", **res}
        elif action == "spawn_code_strict":
            decision_path = self.engine.runs_dir / task_id / "council" / "decision.md"
            if not decision_path.is_file():
                return {"ok": False, "error": "decision_artifact_missing"}
            raw_bytes = decision_path.read_bytes()
            actual_sha = sha256_bytes(raw_bytes)
            if expected_artifact_sha256 and actual_sha != expected_artifact_sha256:
                return {"ok": False, "error": "artifact_sha256_mismatch", "actual_sha256": actual_sha}
            child = self.engine.run_task(
                goal=f"Implement approved council decision from {task_id}: {task['title']}",
                workspace_path=str(task["source_path"]),
                playbook_id="code_strict",
                design_context=raw_bytes.decode("utf-8", errors="replace"),
            )
            result = {
                "ok": True,
                "schema": CONTROL_SCHEMA_VERSION,
                "action": "spawn_code_strict",
                "parent_task_id": task_id,
                "child_task_id": child["task_id"],
                "task_status": child["status"],
            }
        else:
            return {"ok": False, "error": f"unsupported_action:{action}"}

        guarded = enforce_response_size_guard(result)
        if idempotency_key:
            self._idempotency_cache[idempotency_key] = guarded
        return guarded

    def _channel_label(self, harness: str, account_id: str) -> str:
        acc = self.config.accounts.get(account_id)
        if acc and acc.display_name:
            return acc.display_name
        return f"{harness} / {account_id}"

    def validate_plan_pins(
        self,
        plan_record: Mapping[str, Any],
        pinned_routes: Mapping[str, str] | None,
    ) -> tuple[bool, str | None]:
        from .workflow.engine import OPTIONAL_SKIPPABLE_ANALYSTS, SKIP_ROUTE_SENTINEL

        if not pinned_routes:
            return True, None
        valid_stages = {str(r.get("stage_id")) for r in (plan_record.get("roster") or [])}
        usable_ids = {r.route_id for r in self.state_db.list_routes() if r.usable}
        for stage_id, route_id in pinned_routes.items():
            if valid_stages and stage_id not in valid_stages:
                return False, f"invalid_plan_stage:{stage_id}"
            if route_id == SKIP_ROUTE_SENTINEL:
                if stage_id not in OPTIONAL_SKIPPABLE_ANALYSTS:
                    return False, f"stage_not_skippable:{stage_id}"
                continue
            if route_id not in usable_ids:
                return False, f"route_unavailable:{route_id}"
        return True, None

    def _compute_config_digest(self) -> str:
        payload = {
            "etag": self.patcher.compute_etag(),
            "routing": {
                "mode": self.config.routing.mode,
                "strategy": self.config.routing.strategy,
                "prefer_subscription_over_metered": self.config.routing.prefer_subscription_over_metered,
                "enforce_cross_family_review": self.config.routing.enforce_cross_family_review,
                "preferred_families": list(self.config.routing.preferred_families),
                "council_roster_policy": self.config.routing.council_roster_policy,
                "council_offline_compare": self.config.routing.council_offline_compare,
            },
            "accounts": {
                acc_id: {
                    "enabled": acc.enabled,
                    "kind": acc.kind,
                    "harness": acc.harness,
                    "models": list(acc.models),
                    "model_quotas": dict(acc.model_quotas),
                    "daily_budget": acc.daily_budget,
                    "attempt_reserve": acc.attempt_reserve,
                }
                for acc_id, acc in sorted(self.config.accounts.items())
            },
        }
        return sha256_json(payload)[:16]

    @staticmethod
    def _compute_goal_digest(goal: str) -> str:
        return hashlib.sha256((goal or "").strip().encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _parse_iso_utc(raw: str | None) -> datetime | None:
        if not raw:
            return None
        s = raw.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            return None

    def _with_planning_session(method):
        @wraps(method)
        def wrapped(self, **kwargs):
            with self.state_db.planning_session():
                return method(self, **kwargs)
        return wrapped

    @_with_planning_session
    def plan_task(
        self,
        *,
        goal: str,
        workspace_path: str,
        playbook_id: str = "code_strict",
        design_context: str | None = None,
        strategy_override: str | None = None,
        pinned_routes: Mapping[str, str] | None = None,
        check_command: Sequence[str] | None = None,
        workflow: dict[str, Any] | None = None,
        fallback_routes: Mapping[str, list[str]] | None = None,
        existing_plan_id: str | None = None,
        plan_revision: int = 1,
        ttl_seconds: int | None = None,
        host_mode_hint: str | None = None,
        host_profile_hint: str | None = None,
        now_dt: datetime | None = None,
        persist_decision: bool = True,
        council_policy_override: str | None = None,
        provided_inputs: Mapping[str, Any] | None = None,
        preset_snapshot: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compute upfront collaboration roster & persist a pre-flight plan (0 tokens, 0 external CLI/HTTP calls)."""
        from .workflow.planner import (
            PLANNER_RULE_VERSION,
            build_council_recommendation,
            recommend_relay_stages,
            requires_read_only,
            safe_plan_workflow,
            task_complexity,
        )
        from .workflow.playbooks import build_effective_playbook

        self._reload_config_if_present()
        ref_dt = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
        routing_snap: dict[str, Any] = {}
        if self.config.routing.auto_discover_harnesses or self.config.accounts:
            # Zero external CLI/HTTP/LLM calls on card popup: local filesystem + cache only
            if set(self.engine.adapters) == {"mock"} and not self.config.accounts:
                probed: dict[str, dict[str, Any]] = {}
            elif not self.config.routing.auto_discover_harnesses:
                probed = {}
            else:
                probed = probe_local_harnesses(versions=False)
            sync_discovered_routes(
                self.config,
                self.state_db,
                probe_report=probed,
                allow_live_exec=False,
                trigger_async_probe=bool(probed),
                now_dt=ref_dt,
                out_snapshot=routing_snap,
            )
        if not routing_snap:
            routing_snap = self.state_db.get_routing_snapshot(now_dt=ref_dt, only_usable=True)
        all_usable_routes = routing_snap["routes"]
        pool_states = shared_pool_states(all_usable_routes, routing_snap["pool_states"])
        synced = [
            r
            for r in all_usable_routes
            if self.engine.selector._is_eligible(
                r,
                now_dt=ref_dt,
                pool_states=pool_states,
                cooldowns=routing_snap["cooldowns"],
                daily_spend=routing_snap["daily_spend"],
            )[0]
        ]
        synced.sort(key=lambda r: (0 if r.cost_mode == CostMode.SUBSCRIPTION_QUOTA else 1, r.route_id))

        effective_workflow = dict(workflow) if workflow else None
        recommendation: dict[str, Any] | None = None
        full_relay_playbook = None
        wf_mode = (effective_workflow or {}).get("workflow_mode")
        if requires_read_only(goal) and (wf_mode or ("council" if playbook_id == "council_decision" else "relay")) != "council":
            return {"ok": False, "error": "read_only_conflict",
                    "user_message": "目标要求只读，无法使用写入流程。请使用议会或先修订任务目标。",
                    "tech_detail": {"workflow_mode": wf_mode, "playbook_id": playbook_id}}
        planner_auto_applied = False

        if wf_mode == "relay" and not (effective_workflow or {}).get("custom_stages"):
            recommendation = recommend_relay_stages(
                goal,
                workspace_path=workspace_path,
                design_context=design_context,
                pinned_routes=pinned_routes,
                host_profile_hint=host_profile_hint,
            )
            full_relay_playbook = build_effective_playbook(playbook_id, workflow_mode="relay")
            if recommendation["auto_pruned"]:
                effective_workflow = {
                    **(effective_workflow or {}),
                    "workflow_mode": "relay",
                    "custom_stages": recommendation["custom_stages"],
                }
            planner_auto_applied = True
        elif wf_mode is None and playbook_id not in {"council_decision"}:
            # Still compute planner insight for explainability without changing explicit legacy playbooks
            recommendation = safe_plan_workflow(
                goal,
                workspace_path=workspace_path,
                design_context=design_context,
                check_command=check_command,
                pinned_routes=pinned_routes,
                host_mode_hint=host_mode_hint,
                host_profile_hint=host_profile_hint,
            )
        elif wf_mode == "council" or playbook_id == "council_decision":
            plan_insight = safe_plan_workflow(
                goal,
                workspace_path=workspace_path,
                design_context=design_context,
                check_command=check_command,
                pinned_routes=pinned_routes,
                host_mode_hint="council",
                host_profile_hint=host_profile_hint,
            )
            if plan_insight.get("mode") == "council":
                recommendation = plan_insight
                planner_auto_applied = True

        playbook = build_effective_playbook(playbook_id, **(effective_workflow or {}))
        if pinned_routes is None:
            pinned_routes = requested_council_pins(playbook_id, goal)
            for stage, clause in zip(playbook.stages, re.split("[，,；;、]", goal)):
                matches = [r for r in synced if r.model.casefold() in clause.casefold()]
                if len(matches) == 1 and stage.stage_id not in pinned_routes:
                    pinned_routes[stage.stage_id] = matches[0].route_id

        stage_decisions: dict[str, SelectionDecision] = {}
        council_meta: dict[str, Any] = {}
        roster = self.engine._build_execution_roster(
            playbook,
            pinned_routes=dict(pinned_routes or {}),
            strategy_override=strategy_override,
            has_frozen_design=bool(design_context),
            subscriptions_only=True,
            now_dt=ref_dt,
            decision_collector=stage_decisions,
            routing_snapshot=routing_snap,
            goal=goal,
            council_policy_override=council_policy_override,
            provided_inputs=provided_inputs,
            council_meta_out=council_meta,
        )
        full_relay_roster: list[dict[str, Any]] = []
        if full_relay_playbook is not None:
            same_inputs = full_relay_playbook == playbook and not design_context and not provided_inputs
            raw_full = roster if same_inputs else self.engine._build_execution_roster(
                full_relay_playbook,
                goal=goal,
                pinned_routes=dict(pinned_routes or {}),
                strategy_override=strategy_override,
                has_frozen_design=False,
                subscriptions_only=True,
                now_dt=ref_dt,
                routing_snapshot=routing_snap,
            )
            for f_item in raw_full:
                fc = dict(f_item)
                fc["fallback_route_ids"] = list(fc.get("fallback_route_ids", [])[:2])
                full_relay_roster.append(fc)

        if recommendation is None and (playbook_id == "council_decision" or wf_mode == "council"):
            c_skipped = any(r.get("stage_id") == "analyst_c" and r.get("skipped") for r in roster)
            recommendation = build_council_recommendation(skip_c=c_skipped)
        elif recommendation is not None and recommendation.get("mode") == "council":
            c_skipped = any(r.get("stage_id") == "analyst_c" and r.get("skipped") for r in roster)
            if c_skipped != ("analyst_c" in (recommendation.get("skipped_stages") or [])):
                recommendation = build_council_recommendation(
                    skip_c=c_skipped,
                    confidence_score=float(recommendation.get("confidence_score", 0.9)),
                    confidence_level=str(recommendation.get("confidence_level", "high")),
                    conflict_detected=bool(recommendation.get("conflict_detected", False)),
                    conflict_reason=recommendation.get("conflict_reason"),
                    fallback_to_manual=bool(recommendation.get("fallback_to_manual", False)),
                    read_only_enforced=bool(recommendation.get("read_only_enforced", False)),
                    matched_rule=str(recommendation.get("matched_rule", "council_default")),
                )

        route_by_id = {r.route_id: r for r in synced}
        available_models = [
            {
                "route_id": r.route_id,
                "node": r.node,
                "account_id": r.account_id,
                "channel_label": self._channel_label(r.harness, r.account_id),
                "model": r.model,
                "family": r.family,
                "harness": r.harness,
                "cost_mode": r.cost_mode.value,
                "tier": r.tier.value,
                "quota_tier": r.quota_tier.value,
                "quota_pool_id": r.effective_quota_pool_id,
                "quota_source": r.quota_source,
                "quota_freshness": r.quota_freshness,
                "remaining_fraction": r.remaining_fraction,
                "quota_observed_at": r.quota_observed_at,
                "quota_reset_at": r.quota_reset_at,
                "degrade_reason": (pool_states.get(r.effective_quota_pool_id) or {}).get("degrade_reason"),
                "supports_model_selection": harness_supports_model_selection(r.harness),
            }
            for r in synced
            if r.usable
        ]
        # An offline alternative must not impose its execution gates on the active roster.
        council_dossier = council_meta.get("dossier") if council_meta.get("policy") == "adjudicator_first" else None
        council_comparison = council_meta.get("comparison")
        if council_dossier and recommendation and recommendation.get("mode") == "council" and not recommendation.get("conflict_detected"):
            ta = council_dossier.get("task_analysis") or {}
            d_res = council_dossier.get("d_reservation") or {}
            c_gate = council_dossier.get("c_gate") or {}
            recommendation = {
                **recommendation,
                "summary_zh": (
                    f"智能推荐：并行决策 · {ta.get('primary_label_zh', '多视角评审')} "
                    f"（{ta.get('final_level', 'L1')}；"
                    f"先预留裁决席 D={d_res.get('model') or '待选'}，第三分析席 C={'开启' if c_gate.get('enabled') else '关闭'}）"
                ),
            }
            if ta.get("single_route_hint"):
                recommendation["single_route_hint"] = ta["single_route_hint"]

        explicit_pins = dict(pinned_routes or {})
        enriched_roster: list[dict[str, Any]] = []
        risk_notices: list[str] = list(council_meta.get("risk_notices") or [])
        if recommendation and recommendation.get("conflict_detected") and recommendation.get("conflict_reason"):
            risk_notices.append(str(recommendation["conflict_reason"]))
        elif recommendation and recommendation.get("fallback_to_manual"):
            risk_notices.append("规划置信度较低，已保守保留关键节点，请手动核对模式与模型。")

        for item in roster:
            copy_item = dict(item)
            sid = str(item["stage_id"])
            rid = str(item.get("route_id") or "")
            spec = route_by_id.get(rid)
            dec = stage_decisions.get(sid)
            acc_id = spec.account_id if spec else (rid.split(":")[2] if rid.count(":") >= 3 else "")
            harness_name = str(item.get("harness") or (spec.harness if spec else ""))
            copy_item["account_id"] = acc_id
            copy_item["channel_label"] = self._channel_label(harness_name, acc_id) if acc_id else harness_name
            copy_item["quota_tier"] = spec.quota_tier.value if spec else "standard"
            copy_item["quota_pool_id"] = spec.effective_quota_pool_id if spec else ""
            copy_item["quota_source"] = spec.quota_source if spec else "static_rule"
            copy_item["quota_freshness"] = spec.quota_freshness if spec else "unknown"
            copy_item["remaining_fraction"] = spec.remaining_fraction if spec else None
            copy_item["quota_observed_at"] = spec.quota_observed_at if spec else None
            copy_item["degrade_reason"] = (pool_states.get(spec.effective_quota_pool_id) or {}).get("degrade_reason") if spec else None
            copy_item["supports_model_selection"] = harness_supports_model_selection(harness_name) if harness_name else True
            copy_item["selection_mode"] = "pinned" if sid in explicit_pins else "auto"
            copy_item["fallback_route_ids"] = (fallback_routes or {}).get(sid, copy_item.get("fallback_route_ids", [])[:2])
            if dec is not None:
                copy_item["scarce_exemption"] = dec.scarce_exemption_applied
                copy_item["requires_confirmation"] = dec.requires_confirmation
                copy_item["confirmation_reason"] = dec.confirmation_reason
                copy_item["excluded_count"] = len(dec.excluded)
                if dec.requires_confirmation and dec.confirmation_reason == "only_scarce_impl_remaining":
                    risk_notices.append(f"环节「{copy_item.get('title', sid)}」当前仅剩稀缺配额模型可用，需在卡片手动确认后执行。")
                elif dec.requires_confirmation and dec.confirmation_reason == "only_metered_candidates_remaining":
                    risk_notices.append(f"环节「{copy_item.get('title', sid)}」无可用订阅线路，仅剩按量付费模型，需明确授权确认。")
            enriched_roster.append(copy_item)

        plan_id = existing_plan_id or f"pln_{uuid.uuid4().hex[:10]}"
        task_id = f"tsk_{plan_id.removeprefix('pln_')}"
        goal_digest = self._compute_goal_digest(goal)
        config_digest = self._compute_config_digest()
        effective_ttl = int(ttl_seconds) if ttl_seconds is not None else self.config.routing.plan_ttl_seconds
        created_at = ref_dt.isoformat(timespec="seconds")
        expires_at = (ref_dt + timedelta(seconds=max(1, effective_ttl))).isoformat(timespec="seconds")
        eff_mode = (effective_workflow or {}).get("workflow_mode") or (
            "council" if playbook_id == "council_decision" else "relay"
        )

        # Build minimal sanitized decision record for P0-5 audit & P1-6 offline replay (zero secrets!)
        decision_record_id = f"dec_{plan_id.removeprefix('pln_')}_r{plan_revision}"
        if persist_decision:
            cooldowns_snap = routing_snap["cooldowns"]
            replay_snapshot = {
                "evaluated_at": created_at,
                "goal_sanitized": sanitize_text(goal)[:500],
                "complexity": task_complexity(goal),
                "playbook_id": playbook_id,
                "workflow": effective_workflow,
                "pinned_routes": dict(pinned_routes or {}),
                "strategy_override": strategy_override,
                "subscriptions_only": True,
                "planner_auto_applied": planner_auto_applied,
                "planner_inputs": {
                    "has_design_context": bool(design_context),
                    "check_command": list(check_command) if check_command else None,
                    "pinned_routes": dict(pinned_routes or {}),
                    "host_mode_hint": (
                        (host_mode_hint or "council")
                        if (wf_mode == "council" or playbook_id == "council_decision")
                        else host_mode_hint
                    ),
                    "host_profile_hint": host_profile_hint,
                    "skip_c": any(r.get("stage_id") == "analyst_c" and r.get("skipped") for r in roster),
                },
                "config": {
                    "version": 1,
                    "routing": {
                        "mode": self.config.routing.mode,
                        "strategy": self.config.routing.strategy,
                        "prefer_subscription_over_metered": self.config.routing.prefer_subscription_over_metered,
                        "enforce_cross_family_review": self.config.routing.enforce_cross_family_review,
                        "auto_discover_harnesses": False,
                        "preferred_families": list(self.config.routing.preferred_families),
                        "council_roster_policy": council_policy_override or self.config.routing.council_roster_policy,
                        "council_offline_compare": self.config.routing.council_offline_compare,
                        "role_chains": {k: list(v) for k, v in self.config.routing.role_chains.items()},
                        "council_chains": {k: list(v) for k, v in self.config.routing.council_chains.items()},
                    },
                    "accounts": {
                        acc_id: {
                            "kind": acc.kind,
                            "family": acc.family,
                            "harness": acc.harness,
                            "enabled": acc.enabled,
                            "models": list(acc.models),
                            "model_quotas": dict(acc.model_quotas),
                            "daily_budget": acc.daily_budget,
                            "attempt_reserve": acc.attempt_reserve,
                        }
                        for acc_id, acc in sorted(self.config.accounts.items())
                    },
                },
                "candidates": [
                    {
                        "node": r.node,
                        "harness": r.harness,
                        "account_id": r.account_id,
                        "family": r.family,
                        "model": r.model,
                        "tier": r.tier.value,
                        "capabilities": list(r.capabilities),
                        "cost_mode": r.cost_mode.value,
                        "source": r.source,
                        "usable": r.usable,
                        "quota_tier": r.quota_tier.value,
                        "quota_pool_id": r.effective_quota_pool_id,
                        "quota_source": r.quota_source,
                        "quota_freshness": r.quota_freshness,
                        "remaining_fraction": r.remaining_fraction,
                        "quota_observed_at": r.quota_observed_at,
                        "quota_reset_at": r.quota_reset_at,
                    }
                    for r in all_usable_routes
                ],
                "pool_states": pool_states,
                "cooldowns": cooldowns_snap,
                "scoreboard": list((routing_snap.get("scoreboard_stats") or {}).items()),
                "seat_evaluations": list((routing_snap.get("seat_evaluations") or {}).values()),
                "provided_inputs": dict(provided_inputs or {}),
            }
            decision_record = {
                "record_id": decision_record_id,
                "rule_version": (
                    f"{PLANNER_RULE_VERSION}+{SELECTOR_RULE_VERSION}+{council_dossier['scheduler_version']}+{council_dossier['taxonomy_version']}"
                    if council_dossier
                    else f"{PLANNER_RULE_VERSION}+{SELECTOR_RULE_VERSION}"
                ),
                "plan_id": plan_id,
                "task_id": task_id,
                "plan_revision": plan_revision,
                "goal_digest": goal_digest,
                "config_digest": config_digest,
                "input_digest": sha256_json(
                    {
                        "goal_digest": goal_digest,
                        "playbook_id": playbook_id,
                        "workflow": effective_workflow,
                        "strategy": strategy_override,
                        "config_digest": config_digest,
                    }
                )[:16],
                "recommended_mode": (recommendation or {}).get("mode", eff_mode),
                "recommended_profile": (recommendation or {}).get("profile", eff_mode),
                "complexity": task_complexity(goal),
                "confidence_level": (recommendation or {}).get("confidence_level", "high"),
                "confidence_score": (recommendation or {}).get("confidence_score", 1.0),
                "fallback_to_manual": bool((recommendation or {}).get("fallback_to_manual", False)),
                "stage_decisions": {sid: d.to_audit_dict() for sid, d in stage_decisions.items()},
                **(
                    {
                        "council_task_analysis": council_dossier.get("task_analysis"),
                        "council_d_reservation": council_dossier.get("d_reservation"),
                        "council_ab_allocation": council_dossier.get("ab_allocation"),
                        "council_c_gate": council_dossier.get("c_gate"),
                        "council_pin_conflicts": council_dossier.get("pin_conflicts"),
                        "council_correlation_warnings": council_dossier.get("correlation_warnings"),
                        "council_comparison": council_comparison,
                    }
                    if council_dossier
                    else {}
                ),
                "user_overrides": {},
                "runtime_failovers": [],
                "replay_snapshot": replay_snapshot,
                "created_at": created_at,
            }
            self.state_db.save_decision_record(decision_record)

        plans_dir = self.engine.runs_dir / "_plans"
        if not plans_dir.is_dir():
            plans_dir.mkdir(parents=True, exist_ok=True)
        resolved_preset = (
            dict(preset_snapshot)
            if isinstance(preset_snapshot, Mapping)
            else {
                "workflow_mode": eff_mode,
                "playbook_id": playbook_id,
                "parallel": bool((effective_workflow or {}).get("parallel", eff_mode == "council")),
                "stages": [
                    {
                        "stage_id": r["stage_id"],
                        "title": r.get("title"),
                        "route_id": r.get("route_id"),
                        "model": r.get("model"),
                        "channel_label": r.get("channel_label"),
                        "skipped": bool(r.get("skipped")),
                    }
                    for r in enriched_roster
                ],
            }
        )
        plan_record = {
            "workflow": effective_workflow,
            "workflow_mode": eff_mode,
            "plan_id": plan_id,
            "task_id": task_id,
            "plan_revision": plan_revision,
            "goal": goal,
            "goal_digest": goal_digest,
            "config_digest": config_digest,
            "workspace_path": str(Path(workspace_path).resolve()),
            "playbook_id": playbook_id,
            "design_context": design_context,
            "strategy_override": strategy_override,
            "pinned_routes": dict(pinned_routes or {}),
            "check_command": list(check_command) if check_command else None,
            "roster": enriched_roster,
            "preset_snapshot": resolved_preset,
            "recommendation": recommendation,
            "council_dossier": council_dossier,
            "council_comparison": council_comparison,
            "risk_notices": list(dict.fromkeys(risk_notices)),
            "decision_record_id": decision_record_id,
            "available_route_ids": [m["route_id"] for m in available_models],
            "route_cost_modes": {m["route_id"]: m["cost_mode"] for m in available_models},
            "created_at": created_at,
            "expires_at": expires_at,
        }
        plan_file = plans_dir / f"{plan_id}.json"
        plan_tmp = plans_dir / f".{plan_id}.json.tmp"
        plan_tmp.write_text(json.dumps(plan_record, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(plan_tmp, plan_file)
        return enforce_response_size_guard(
            {
                "ok": True,
                "schema": CONTROL_SCHEMA_VERSION,
                "view": "plan",
                "plan_id": plan_id,
                "task_id": task_id,
                "plan_revision": plan_revision,
                "goal_digest": goal_digest,
                "config_digest": config_digest,
                "created_at": created_at,
                "expires_at": expires_at,
                "decision_record_id": decision_record_id,
                "playbook_id": playbook_id,
                "playbook_title": playbook.title,
                **(effective_workflow or {}),
                "goal": goal[:300],
                "workspace_path": plan_record["workspace_path"],
                "roster": enriched_roster,
                "full_relay_roster": full_relay_roster,
                "recommendation": recommendation,
                "council_dossier": council_dossier,
                "council_comparison": council_comparison,
                "risk_notices": list(dict.fromkeys(risk_notices)),
                "available_models": available_models,
                "subscription_usage": self.subscription_usage(all_usable_routes, pool_states),
                "complexity": task_complexity(goal),
                "config_etag": self.patcher.compute_etag(),
                "prefer_subscription_over_metered": self.config.routing.prefer_subscription_over_metered,
                "enforce_cross_family_review": self.config.routing.enforce_cross_family_review,
            }
        )

    def recompute_plan(self, plan_id: str, **options: Any) -> dict[str, Any]:
        plans = self.engine.runs_dir / "_plans"
        if not re.fullmatch(r"pln_[0-9a-f]{10}", plan_id) or not plans.is_dir():
            return {"ok": False, "error": "invalid_plan_id"}
        with (plans / f"{plan_id}.lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            return self._recompute_plan_locked(plan_id, **options)

    def _recompute_plan_locked(
        self,
        plan_id: str,
        *,
        workflow_mode: str | None = None,
        parallel: bool = False,
        custom_stages: Sequence[Mapping[str, Any]] | None = None,
        workflow_title: str | None = None,
        goal: str | None = None,
        strategy_override: str | None = None,
        pinned_routes: Mapping[str, str] | None = None,
        host_profile_hint: str | None = None,
        now_dt: datetime | None = None,
    ) -> dict[str, Any]:
        """Recompute seats & backups for an existing plan (e.g. on mode switch), incrementing plan_revision."""
        source = self.load_plan(plan_id)
        if source and source.get("cancelled"):
            return {"ok": False, "error": "plan_cancelled", "user_message": "排班已取消，请重新预览。"}
        if not source:
            return {
                "ok": False,
                "schema": CONTROL_SCHEMA_VERSION,
                "error": f"plan_not_found:{plan_id}",
                "user_message": "未找到对应的排班计划，请重新生成排班。",
                "tech_detail": {"plan_id": plan_id},
            }
        if self.state_db.get_plan_confirmation(plan_id) is not None or (
            self.engine.runs_dir / "_plans" / f"{plan_id}.launch.json"
        ).is_file():
            return {
                "ok": False,
                "schema": CONTROL_SCHEMA_VERSION,
                "error": "plan_already_confirmed",
                "user_message": "该排班已确认启动，无法切换模式或修改版本，请新建排班。",
                "tech_detail": {"plan_id": plan_id, "task_id": source.get("task_id")},
            }
        target_mode = workflow_mode or source.get("workflow_mode") or (
            "council" if source.get("playbook_id") == "council_decision" else "relay"
        )
        new_workflow: dict[str, Any] = {"workflow_mode": target_mode}
        if target_mode == "custom":
            new_workflow["parallel"] = bool(parallel)
            if custom_stages:
                new_workflow["custom_stages"] = [dict(s) for s in custom_stages]
        elif custom_stages:
            new_workflow["custom_stages"] = [dict(s) for s in custom_stages]
        if workflow_title:
            new_workflow["workflow_title"] = str(workflow_title)

        if target_mode == "council":
            target_playbook = "council_decision"
        else:
            target_playbook = "code_strict" if source.get("check_command") else "app_builder"

        next_rev = int(source.get("plan_revision", 1)) + 1
        preserved_preset = source.get("preset_snapshot")
        if not isinstance(preserved_preset, Mapping):
            src_mode = str(
                source.get("workflow_mode")
                or ("council" if source.get("playbook_id") == "council_decision" else "relay")
            )
            src_wf = source.get("workflow") if isinstance(source.get("workflow"), Mapping) else {}
            preserved_preset = {
                "workflow_mode": src_mode,
                "playbook_id": source.get("playbook_id"),
                "parallel": bool(src_wf.get("parallel", src_mode == "council")),
                "stages": [
                    {
                        "stage_id": r["stage_id"],
                        "title": r.get("title"),
                        "route_id": r.get("route_id"),
                        "model": r.get("model"),
                        "channel_label": r.get("channel_label"),
                        "skipped": bool(r.get("skipped")),
                    }
                    for r in (source.get("roster") or [])
                    if isinstance(r, Mapping) and r.get("stage_id")
                ],
            }
        return self.plan_task(
            goal=str(goal) if goal is not None else str(source["goal"]),
            workspace_path=str(source["workspace_path"]),
            playbook_id=target_playbook,
            design_context=source.get("design_context"),
            strategy_override=strategy_override if strategy_override is not None else source.get("strategy_override"),
            pinned_routes=pinned_routes if pinned_routes is not None else {},
            check_command=source.get("check_command"),
            workflow=new_workflow,
            existing_plan_id=plan_id,
            plan_revision=next_rev,
            host_profile_hint=host_profile_hint,
            now_dt=now_dt,
            preset_snapshot=preserved_preset,
        )

    def validate_plan_confirmation(
        self,
        plan: Mapping[str, Any],
        *,
        expected_task_id: str | None = None,
        expected_revision: int | None = None,
        expected_goal_digest: str | None = None,
        expected_config_digest: str | None = None,
        now_dt: datetime | None = None,
    ) -> tuple[bool, str | None, str | None, dict[str, Any]]:
        """Validate task identity, goal digest, plan revision, expiry, and config drift."""
        if plan.get("cancelled"):
            return False, "plan_cancelled", "排班已取消，请重新预览。", {}
        self._reload_config_if_present()
        ref = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
        plan_id = str(plan.get("plan_id") or "")
        plan_task_id = str(plan.get("task_id") or f"tsk_{plan_id.removeprefix('pln_')}")
        plan_rev = int(plan.get("plan_revision", 1))
        plan_goal_digest = str(plan.get("goal_digest") or self._compute_goal_digest(str(plan.get("goal") or "")))
        plan_config_digest = plan.get("config_digest")

        if expected_task_id is not None and str(expected_task_id).strip() != plan_task_id:
            return (
                False,
                "task_id_mismatch",
                "错卡或串单：确认请求绑定的任务编号与排班计划不一致，已拒绝启动。",
                {"plan_id": plan_id, "expected_task_id": expected_task_id, "actual_task_id": plan_task_id},
            )
        if expected_goal_digest is not None and str(expected_goal_digest).strip() != plan_goal_digest:
            return (
                False,
                "goal_mismatch",
                "任务目标已变化，与当前确认卡片不一致，请重新预览排班。",
                {"plan_id": plan_id, "expected_goal_digest": expected_goal_digest, "actual_goal_digest": plan_goal_digest},
            )
        if expected_revision is not None and int(expected_revision) != plan_rev:
            return (
                False,
                "stale_plan_revision",
                f"旧版卡片已过期（卡片版本 v{expected_revision}，当前最新 v{plan_rev}），请在新版卡片重新确认。",
                {"plan_id": plan_id, "expected_revision": expected_revision, "actual_revision": plan_rev},
            )
        exp_dt = self._parse_iso_utc(plan.get("expires_at"))
        if exp_dt is not None and ref > exp_dt:
            return (
                False,
                "plan_expired",
                "该排班预览已超时过期，请刷新重新生成排班后再确认。",
                {"plan_id": plan_id, "expires_at": plan.get("expires_at"), "now": ref.isoformat(timespec="seconds")},
            )
        current_digest = self._compute_config_digest()
        if expected_config_digest is not None and str(expected_config_digest).strip() != current_digest:
            return (
                False,
                "config_mismatch",
                "全局配置或渠道状态已变更，请刷新排班卡片后重新确认。",
                {"plan_id": plan_id, "expected_config_digest": expected_config_digest, "current_config_digest": current_digest},
            )
        if plan_config_digest and str(plan_config_digest) != current_digest:
            return (
                False,
                "config_mismatch",
                "配置在预览后已发生变更，请刷新排班卡片后重新确认。",
                {"plan_id": plan_id, "plan_config_digest": plan_config_digest, "current_config_digest": current_digest},
            )
        return True, None, None, {}

    def replay_decision(self, record_or_id: str | Mapping[str, Any]) -> dict[str, Any]:
        """Replay a decision record by ID or inline sanitized snapshot dictionary."""
        from .workflow.replay import replay_decision_snapshot

        if isinstance(record_or_id, str):
            rec = self.state_db.get_decision_record(record_or_id)
            if rec is None:
                rec = self.state_db.get_latest_decision_record_for_plan(record_or_id)
            if rec is None:
                rec = self.state_db.get_latest_decision_record_for_task(record_or_id)
            if rec is None:
                return {"ok": False, "error": f"decision_record_not_found:{record_or_id}"}
        elif isinstance(record_or_id, Mapping):
            rec = dict(record_or_id)
        else:
            return {"ok": False, "error": "invalid_decision_record_input"}
        return enforce_response_size_guard(replay_decision_snapshot(rec))

    def load_plan(self, plan_id: str) -> dict[str, Any] | None:
        if not re.fullmatch(r"pln_[0-9a-f]{10}", plan_id):
            return None
        p = self.engine.runs_dir / "_plans" / f"{plan_id}.json"
        if not p.is_file():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    def confirm_plan_routes(
        self,
        plan: Mapping[str, Any],
        pins: Mapping[str, str],
        backups: Mapping[str, Any],
    ) -> tuple[dict[str, str], dict[str, list[str]]]:
        from .workflow.engine import OPTIONAL_SKIPPABLE_ANALYSTS, SKIP_ROUTE_SENTINEL
        from .workflow.playbooks import build_effective_playbook

        stages = {item["stage_id"]: item for item in plan["roster"]}
        skippable = build_effective_playbook(plan["playbook_id"], **(plan.get("workflow") or {})).skippable_stages
        frozen_skips = skippable if plan.get("design_context") else frozenset()
        if (pins.keys() | backups.keys()) - stages.keys() or (pins.keys() | backups.keys()) & frozen_skips:
            raise ValueError("The plan contains changes to an unavailable seat.")
        routes = {route.route_id: route for route in self.state_db.list_routes()}
        visible = set(plan.get("available_route_ids", routes))
        primary_routes = {}
        confirmed = {}
        for stage_id, seat in stages.items():
            if stage_id in frozen_skips:
                continue
            primary = pins.get(stage_id, seat.get("route_id") or (SKIP_ROUTE_SENTINEL if seat["skipped"] else None))
            if (primary == SKIP_ROUTE_SENTINEL and stage_id in OPTIONAL_SKIPPABLE_ANALYSTS
                    and plan["playbook_id"] == "council_decision"):
                primary_routes[stage_id] = primary
                continue
            if not primary or primary == "unavailable":
                raise ValueError(f"Unmet capability or missing model for {stage_id}.")
            # Block launch if an unresolved hard pin conflict remains on this exact pinned route
            dossier = plan.get("council_dossier") or {}
            for conflict in dossier.get("pin_conflicts") or ():
                if conflict.get("stage_id") == stage_id and conflict.get("route_id") == primary:
                    raise ValueError(f"Conflicting pin on {stage_id} ({conflict.get('code')}): adjust model before starting.")
            chain = backups.get(stage_id, [
                route for route in seat.get("fallback_route_ids", []) if route != primary
            ])
            if not isinstance(chain, list) or len(chain) > MAX_SEAT_BACKUPS or any(
                not isinstance(route, str) for route in chain
            ):
                raise ValueError(f"Invalid backup order for {stage_id}.")
            ordered_ids = [primary, *chain]
            if len(set(ordered_ids)) != len(ordered_ids) or any(
                route_id not in visible or route_id not in routes for route_id in ordered_ids
            ):
                raise ValueError(f"Select an available model and distinct backups for {stage_id}.")
            costs = plan.get("route_cost_modes", {})
            if any(rid in costs and routes[rid].cost_mode.value != costs[rid] for rid in ordered_ids):
                raise ValueError(f"The billing mode for {stage_id} changed. Preview a new plan.")
            if any(not self.engine.selector._is_eligible(routes[rid])[0] for rid in ordered_ids):
                raise ValueError(f"Select currently available routes for {stage_id}.")
            primary_routes[stage_id] = primary
            confirmed[stage_id] = ordered_ids
        if plan.get("council_dossier"):
            owners: dict[str, list[str]] = {}
            for sid, rid in primary_routes.items():
                if sid in {"analyst_a", "analyst_b", "analyst_c", "decision"} and rid != SKIP_ROUTE_SENTINEL:
                    owners.setdefault(routes[rid].model, []).append(sid)
            for seats in owners.values():
                if len(seats) > 1 and any(pins.get(s) != primary_routes[s] for s in seats):
                    raise ValueError("Repeated council models require explicit pins for all shared seats.")
        return primary_routes, confirmed

    def sync_channel_models(self, *, account_id: str) -> dict[str, Any]:
        """Probe live models available for a configured channel account (zero LLM tokens)."""
        self._reload_config_if_present()
        acc = self.config.accounts.get(account_id)
        if not acc:
            return {"ok": False, "schema": CONTROL_SCHEMA_VERSION, "error": f"account_not_found:{account_id}"}
        supports_model_sel = harness_supports_model_selection(acc.harness)
        live = discover_live_models(acc.harness)
        if acc.harness == "antigravity":
            from .router.discovery import GLOBAL_QUOTA_PROBE_MANAGER
            GLOBAL_QUOTA_PROBE_MANAGER.schedule_probe("antigravity", self.state_db.state_dir)
        configured = list(acc.models)
        live_models = list(live.get("models") or [])
        if not supports_model_sel:
            discovered = list(dict.fromkeys(live_models or list(DEFAULT_HARNESS_MODELS.get(acc.harness, ("profile-default",)))))
            removed_models = [m for m in configured if m not in set(discovered)]
            new_models: list[str] = []
        else:
            authoritative_live = bool(live.get("supported")) and bool(live.get("ok"))
            if authoritative_live:
                discovered = list(dict.fromkeys(live_models))
                discovered_set = set(discovered)
                removed_models = [m for m in configured if m not in discovered_set]
            else:
                discovered = list(dict.fromkeys(live_models + configured))
                removed_models = []
            configured_set = set(configured)
            new_models = [m for m in discovered if m not in configured_set]
        return enforce_response_size_guard(
            {
                "ok": bool(live.get("ok", True)),
                "schema": CONTROL_SCHEMA_VERSION,
                "account_id": account_id,
                "harness": acc.harness,
                "channel_label": self._channel_label(acc.harness, account_id),
                "supported": bool(live.get("supported", False)),
                "supports_model_selection": supports_model_sel,
                "source": str(live.get("source", "builtin_fallback")),
                "configured_models": configured,
                "discovered_models": discovered,
                "new_models": new_models,
                "removed_models": removed_models,
                "error": live.get("error"),
            }
        )

