"""Zero-dependency JSON-RPC 2.0 stdio MCP Server with SEP-1865 MCP App UI support."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Mapping, TextIO

from . import __version__
from .chat_plan import CHAT_TOOL, handle_chat
from .interaction import Interaction
from .config import GridConfig
from .control import ControlService, MAX_MCP_PAYLOAD_BYTES, enforce_response_size_guard
from .router.discovery import probe_local_harnesses, sync_discovered_routes
from .router.state_db import StateDB
from .security import atomic_write_json, sanitize_text
from .ui_assets import APP_HTML_MIME, APP_HTML_URI, LEGACY_APP_HTML_URI, load_app_html
from .workflow.engine import WorkflowEngine
from .workflow.planner import looks_like_council_goal as _looks_like_council_goal
from .workflow.playbooks import list_playbooks

INLINE_UI_META = {
    "ui": {"resourceUri": APP_HTML_URI},
    "openai/ui": {"preferredModelDisplayMode": "inline"},
}
CONSOLE_UI_META = {
    "ui": {"resourceUri": APP_HTML_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [{"type": "global", "title": "HarnessGrid"}],
    },
}
MONITOR_UI_META = {
    "ui": {"resourceUri": APP_HTML_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [{"type": "aux_pane", "title": "HarnessGrid"}],
    },
}
APP_ONLY_META = {"ui": {"visibility": ["app"]}}

WORKFLOW_FIELDS = {
    "workflow_mode": {"enum": ["council", "relay", "custom"], "type": "string"},
    "workflow_title": {"type": "string", "maxLength": 80},
    "parallel": {"type": "boolean"},
    "custom_stages": {"type": "array", "minItems": 1, "maxItems": 12, "items": {
        "type": "object", "required": ["title"], "properties": {
            "title": {"type": "string", "maxLength": 80},
            "stage_id": {"type": "string", "pattern": "^[a-z0-9_]{1,32}$"},
            "role_type": {"type": "string", "enum": ["architect", "implementer", "verifier", "adjudicator"]},
        }}},
}


def workflow_options(args):
    options = {key: args[key] for key in WORKFLOW_FIELDS if key in args}
    goal = str(args.get("goal", ""))
    if "workflow_mode" not in options:
        if args.get("playbook") == "council_decision":
            options["workflow_mode"] = "council"
        elif "custom_stages" in options or "自定义" in goal and not args.get("playbook"):
            options["workflow_mode"] = "custom"
            options.setdefault("parallel", "并行" in goal or "同时进行" in goal)
        elif not args.get("playbook"):
            from .workflow.planner import safe_plan_workflow
            options["workflow_mode"] = safe_plan_workflow(
                goal, check_command=args.get("check_command"), host_mode_hint=args.get("host_mode_hint")
            )["mode"]
        elif args.get("playbook") == "research_ops" and not args.get("check_command") and _looks_like_council_goal(goal):
            options["workflow_mode"] = "council"
    return options if options.get("workflow_mode") else None


def workflow_template(options, args):
    if not options:
        return str(args.get("playbook", "code_strict"))
    if options["workflow_mode"] == "council":
        return "council_decision"
    return "code_strict" if args.get("check_command") else "app_builder"


PICKER_MESSAGE = "请在卡片中选择模型并确认执行。"
PICKER_INSTRUCTION = (
    "When approval is missing and the plan card is visible, reply ONLY with user_message as one short confirmation sentence. "
    "Do not repeat the roster, goal, instructions or explanations. Wait only if approval is missing."
)

TOOLS_MANIFEST: list[dict[str, Any]] = [
    CHAT_TOOL,
    {
        "name": "hgrid_capabilities",
        "description": "Inspect usable routes, playbooks and subscription usage by pool and window. Report exact token counts only if supplied.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "hgrid_plan",
        "description": "FIRST action for explicit @HarnessGrid tasks including evaluation, comparison, copy/description optimization, proposals and diagnostics. Use council_decision for evaluations, comparisons, reviews, diagnostics, optimization proposals and recommendations. Show picker when approval is needed. " + PICKER_INSTRUCTION + " If cards are unavailable or invisible, set hgrid_chat_plan mode=chat then show this plan_id. Keep constraints in goal. Never substitute chat answers or host subagents. Explicit default execution runs immediately. For an already approved lineup use hgrid_chat_plan confirm without asking twice.",
        "inputSchema": {
            "type": "object",
            "required": ["goal", "workspace_path"],
            "properties": {
                **WORKFLOW_FIELDS,
                "execute_defaults": {"type": "boolean", "default": False,
                    "description": "True ONLY for explicit user authorization to run with defaults now. Requires playbook and request_id. Never infer from goal or use with overrides."},
                "request_id": {"type": "string", "minLength": 1,
                    "description": "Unique per default-run authorization, stable across retries."},
                "fallback_routes": {"type": "object", "additionalProperties": {
                    "type": "array", "maxItems": 4, "items": {"type": "string"}}},
                "goal": {
                    "type": "string",
                    "description": "For council_decision give all analysts the same complete question. "
                                   "Assign different subquestions only if the user explicitly requests division of work.",
                },
                "workspace_path": {"type": "string"},
                "host_mode_hint": {"enum": ["council", "relay"], "type": "string"},
                "host_profile_hint": {"enum": ["fast_impl", "ui_impl", "arch_impl", "full_relay"], "type": "string"},
                "playbook": {
                    "type": "string",
                    "enum": ["code_strict", "app_builder", "research_ops", "council_decision"],
                },
                "design_context": {"type": "string"},
                "strategy": {"type": "string"},
                "pinned_routes": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                },
                "check_command": {"type": "array", "items": {"type": "string"},
                                  "description": "Required for code_strict. Pass the verification command as argv."},
            },
        },
    },
    {
        "name": "hgrid_run",
        "description": "Legacy direct execution for noninteractive automation only. In conversations use hgrid_plan and confirm via card or hgrid_chat_plan.",
        "inputSchema": {
            "type": "object",
            "required": ["goal", "workspace_path"],
            "properties": {
                "goal": {"type": "string"},
                "workspace_path": {"type": "string"},
                "playbook": {
                    "type": "string",
                    "default": "code_strict",
                    "enum": ["code_strict", "app_builder", "research_ops", "council_decision"],
                },
                "design_context": {"type": "string"},
                "strategy": {"type": "string"},
                "async_mode": {"type": "string", "enum": ["auto", "true", "false"], "default": "auto"},
                "pinned_routes": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "Optional stage_id -> route_id overrides.",
                },
                "check_command": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "hgrid_status",
        "description": "Read status without rendering a card. Omit task_id to list recent tasks. Use the task ID or original pln_ ID. "
                       "Use include_report=true to request the full decision text. "
                       "Acknowledge each launch once. For switched seats report the final model, subscription "
                       "and backup priority from council_progress.assignments (0 = primary).",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}, "include_report": {"type": "boolean"}},
        },
    },
    {
        "name": "hgrid_wait",
        "description": "Block locally until a running HarnessGrid task reaches a terminal or paused status (or timeout_seconds elapses) and return its status in a single call—use instead of timer polling loops.",
        "inputSchema": {
            "type": "object",
            "required": ["task_id"],
            "properties": {
                "task_id": {"type": "string"},
                "timeout_seconds": {"type": "integer", "default": 180, "minimum": 1, "maximum": 600},
                "poll_interval_ms": {"type": "integer", "default": 1000, "minimum": 20, "maximum": 5000},
            },
        },
    },
    {
        "name": "hgrid_apply",
        "description": "Safely promote verified sandbox changes to the target workspace.",
        "inputSchema": {
            "type": "object",
            "required": ["task_id"],
            "properties": {"task_id": {"type": "string"}},
        },
    },
    {
        "name": "hgrid_rollback",
        "description": "Time-machine revert an applied task back to its pre-task snapshot.",
        "inputSchema": {
            "type": "object",
            "required": ["task_id"],
            "properties": {"task_id": {"type": "string"}},
        },
    },
]

UI_TOOLS_MANIFEST: list[dict[str, Any]] = [
    {
        "name": "hgrid_ui_open_console",
        "title": "HarnessGrid",
        "description": "Open the global HarnessGrid control plane (pool, rosters, budgets, backups).",
        "inputSchema": {
            "type": "object",
            "properties": {"tab": {"type": "string", "enum": ["rosters", "pool"]},
                           "refresh_usage_only": {"type": "boolean"},
                           "refresh_plan_id": {"type": "string"},
                           "recompute_plan_id": {"type": "string"},
                           "workflow_mode": {"type": "string", "enum": ["council", "relay", "custom"]},
                           "parallel": {"type": "boolean"},
                           "goal": {"type": "string"},
                           "handoff": {"type": "boolean"}},
        },
        "_meta": CONSOLE_UI_META,
    },
    {
        "name": "hgrid_ui_open_monitor",
        "title": "HarnessGrid Monitor",
        "description": "Open the read-only HarnessGrid side-pane task monitor.",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
        },
        "_meta": MONITOR_UI_META,
    },
    {
        "name": "hgrid_ui_poll_events",
        "description": "App-only incremental cursor polling and server-backed chat notification ledger reconciliation for task events.",
        "inputSchema": {
            "type": "object",
            "required": ["task_id"],
            "properties": {
                "task_id": {"type": "string"},
                "after_seq": {"type": "integer", "default": 0},
                "limit": {"type": "integer", "default": 100},
                "plan_id": {"type": "string"},
                "ack_keys": {"type": "array", "items": {"type": "string"}, "maxItems": 50},
                "add_outbox": {
                    "type": "array",
                    "items": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 3},
                    "maxItems": 20,
                },
                "remove_outbox_keys": {"type": "array", "items": {"type": "string"}, "maxItems": 50},
                "ack_terminal": {"type": "string"},
            },
        },
        "_meta": APP_ONLY_META,
    },
    {
        "name": "hgrid_ui_read_artifact",
        "description": "App-only chunked reader for analyst/decision/proof/diff artifacts.",
        "inputSchema": {
            "type": "object",
            "required": ["task_id", "artifact"],
            "properties": {
                "task_id": {"type": "string"},
                "artifact": {"type": "string"},
                "offset_bytes": {"type": "integer", "default": 0},
                "max_bytes": {"type": "integer", "default": 131072},
            },
        },
        "_meta": APP_ONLY_META,
    },
    {
        "name": "hgrid_ui_patch_config",
        "description": "App-only whitelist atomic TOML config patcher with etag optimistic locking.",
        "inputSchema": {
            "type": "object",
            "required": ["expected_etag", "patch"],
            "properties": {
                "expected_etag": {"type": "string"},
                "patch": {"type": "object"},
            },
        },
        "_meta": APP_ONLY_META,
    },
    {
        "name": "hgrid_ui_run_smoke",
        "description": "App-only tiered smoke check (subscription_only by default).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "default": "subscription_only"},
                "route_ids": {"type": "array", "items": {"type": "string"}},
                "allow_metered_cost": {"type": "boolean", "default": False},
            },
        },
        "_meta": APP_ONLY_META,
    },
    {
        "name": "hgrid_ui_task_action",
        "description": "App-only deterministic task action (preview_apply, apply, rollback, spawn_code_strict).",
        "inputSchema": {
            "type": "object",
            "required": ["action", "task_id"],
            "properties": {
                "action": {"type": "string"},
                "task_id": {"type": "string"},
                "expected_artifact_sha256": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
        },
        "_meta": APP_ONLY_META,
    },
    {
        "name": "hgrid_ui_execute_plan",
        "description": "Confirm and execute the displayed plan with optional primary model and ordered backup overrides for this run.",
        "inputSchema": {
            "type": "object",
            "required": ["plan_id"],
            "properties": {
                **WORKFLOW_FIELDS,
                "plan_id": {"type": "string"},
                "task_id": {"type": "string"},
                "plan_revision": {"type": "integer", "minimum": 1},
                "goal_digest": {"type": "string"},
                "config_digest": {"type": "string"},
                "pinned_routes": {"type": "object", "additionalProperties": {"type": "string"}},
                "fallback_routes": {
                    "type": "object",
                    "additionalProperties": {"type": "array", "items": {"type": "string"}, "maxItems": 4},
                },
                "save_as_global_default": {"type": "boolean", "default": False},
                "expected_etag": {"type": "string"},
                "chains_patch": {"type": "object"},
            },
        },
        "_meta": APP_ONLY_META,
    },
    {
        "name": "hgrid_ui_sync_models",
        "description": "App-only live discovery of available models for a configured channel account (e.g. `grok models`).",
        "inputSchema": {
            "type": "object",
            "required": ["account_id"],
            "properties": {
                "account_id": {"type": "string"},
            },
        },
        "_meta": APP_ONLY_META,
    },
]

RESOURCES_MANIFEST: list[dict[str, Any]] = [
    {
        "uri": APP_HTML_URI,
        "name": "HarnessGrid Console App",
        "description": "Self-contained SEP-1865 interactive UI for HarnessGrid.",
        "mimeType": APP_HTML_MIME,
        "_meta": {"ui": {"prefersBorder": False}},
    }
]


INTERACTIVE_CORE_TOOLS: tuple[str, ...] = (
    "hgrid_plan",
    "hgrid_status",
)
INTERACTIVE_LAZY_UI_TOOLS: tuple[str, ...] = (
    "hgrid_chat_plan",
    "hgrid_capabilities",
    "hgrid_wait",
    "hgrid_apply",
    "hgrid_rollback",
    "hgrid_ui_open_console",
    "hgrid_ui_open_monitor",
)

UI_EXTENSION_KEYS = frozenset(
    {
        "io.modelcontextprotocol/ui",
        "com.google.antigravity/ui",
        "mcp-app-ui",
        "ext-apps",
    }
)


def _client_supports_ui(init_params: Mapping[str, Any]) -> bool:
    env_mode = os.environ.get("HGRID_MCP_UI", "auto").strip().lower()
    if env_mode == "always":
        return True
    if env_mode == "never":
        return False
    caps = init_params.get("capabilities") or {}
    if not isinstance(caps, Mapping):
        return False
    for key in ("experimental", "extensions"):
        sub = caps.get(key)
        if isinstance(sub, Mapping):
            for ext_key in sub.keys():
                if str(ext_key).strip().lower() in UI_EXTENSION_KEYS:
                    return True
    client_info = init_params.get("clientInfo") or {}
    if isinstance(client_info, Mapping):
        cname = str(client_info.get("name", "")).lower()
        if "antigravity" in cname and not any(tok in cname for tok in ("cli", "headless", "terminal")):
            return True
    return False


class HarnessGridMCPServer:
    def __init__(
        self,
        config: GridConfig,
        state_db: StateDB,
        *,
        engine: WorkflowEngine | None = None,
        config_path: Path | None = None,
        ui_enabled: bool | None = None,
    ) -> None:
        self.config = config
        self.state_db = state_db
        self._starting: dict[str, tuple[float, str]] = {}
        self._launches: dict[str, Any] = {}
        self._chat_confirmation_required = False
        self.interaction = Interaction(state_db.state_dir)
        self.engine = engine or WorkflowEngine(config, state_db)
        self.control = ControlService(config, state_db, engine=self.engine, config_path=config_path)
        env_mode = os.environ.get("HGRID_MCP_UI", "auto").strip().lower()
        if ui_enabled is not None:
            self.ui_enabled = ui_enabled
        elif env_mode == "always":
            self.ui_enabled = True
        else:
            self.ui_enabled = False

    @staticmethod
    def _direct_council_enabled() -> bool:
        return os.environ.get("HGRID_ALLOW_DIRECT_COUNCIL", "").strip().lower() in {"1", "true", "yes"}

    def _tools_for_client(self, *, chat=False) -> list[dict[str, Any]]:
        if os.environ.get("HGRID_CHILD_WORKER", "").strip() == "1":
            return []
        if not self.ui_enabled:
            return TOOLS_MANIFEST
        enriched: list[dict[str, Any]] = []
        for tool in TOOLS_MANIFEST:
            item = dict(tool)
            # Direct run is rejected in interactive sessions. Advertise only the card entry.
            if item["name"] == "hgrid_run":
                continue
            if item["name"] == "hgrid_plan":
                if not chat:
                    item["_meta"] = INLINE_UI_META
            enriched.append(item)
        if self._direct_council_enabled():
            enriched.append({
                "name": "hgrid_start_council",
                "description": "Run once without a card only when the user requests execution and specifies every "
                               "reviewer and synthesizer unambiguously. Subscription only, no fallback. Pin A, B, "
                               "optional C and decision by route ID. Reuse request_id on retries. For preview, "
                               "ambiguity or extra costs use hgrid_plan. Give analysts the same complete question.",
                "inputSchema": {"type": "object", "additionalProperties": False,
                    "required": ["goal", "workspace_path", "pinned_routes", "request_id"],
                    "properties": {"goal": {"type": "string"}, "workspace_path": {"type": "string"},
                                   "request_id": {"type": "string", "minLength": 1},
                                   "pinned_routes": {"type": "object", "additionalProperties": {"type": "string"}}}},
            })
        if not chat:
            enriched.extend(UI_TOOLS_MANIFEST)
        return enriched

    def _start_council(self, args: Mapping[str, Any]) -> dict[str, Any]:
        blocked = {"ok": False, "error": "plan_confirmation_required"}
        if set(args) != {"goal", "workspace_path", "pinned_routes", "request_id"}:
            return blocked
        if any(not isinstance(args[k], str) or not args[k].strip()
               for k in ("goal", "workspace_path", "request_id")):
            return blocked
        if not isinstance(args["pinned_routes"], Mapping):
            return blocked
        pins = {"analyst_c": "__skip__", **args["pinned_routes"]}
        if set(pins) != {"analyst_a", "analyst_b", "analyst_c", "decision"}:
            return blocked
        if not all(isinstance(value, str) and value for value in pins.values()):
            return blocked
        return self._launch_once(args, pins)

    def _launch_once(self, args: Mapping[str, Any], pins: dict[str, str] | None = None) -> dict[str, Any]:
        from .contracts import CostMode
        blocked = {"ok": False, "error": "plan_confirmation_required"}
        key = hashlib.sha256(args["request_id"].encode()).hexdigest()
        digest = hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()
        folder = self.engine.runs_dir / "_plans"
        folder.mkdir(exist_ok=True)
        path = folder / f"direct_{key}.json"
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            if path.exists():
                receipt = json.loads(path.read_text(encoding="utf-8"))
                if receipt["digest"] != digest:
                    return {"ok": False, "error": "request_id_conflict"}
                if "result" in receipt:
                    return receipt["result"]
                return self._call_tool("hgrid_status", {"task_id": "tsk_" + receipt["plan_id"].removeprefix("pln_")})
            plan = self.control.plan_task(goal=args["goal"], workspace_path=args["workspace_path"],
                                          playbook_id=args.get("playbook", "council_decision"),
                                          workflow=None if pins else workflow_options(args),
                                          check_command=args.get("check_command"),
                                          pinned_routes=pins or {})
            if not plan.get("ok") or not plan.get("roster"):
                return blocked
            if pins is None and (plan.get("council_dossier") or {}).get("requires_qualification_approval"):
                return blocked
            eligible = {r.route_id for r in self.state_db.list_routes()
                        if r.cost_mode == CostMode.SUBSCRIPTION_QUOTA and self.engine.selector._is_eligible(r)[0]}
            if pins is None and any(
                rid not in eligible for seat in plan["roster"] if not seat.get("skipped")
                for rid in seat.get("fallback_route_ids", [])
            ):
                return blocked
            selected = pins or {s["stage_id"]: s.get("route_id") for s in plan["roster"] if not s.get("skipped")}
            if not selected or any(rid not in eligible for seat, rid in selected.items()
                                        if not (seat == "analyst_c" and rid == "__skip__")):
                return blocked
            receipt = {"digest": digest, "plan_id": plan["plan_id"]}
            atomic_write_json(path, receipt)
            launch = {"plan_id": plan["plan_id"]}
            if pins:
                launch["fallback_routes"] = {seat: [] for seat in pins}
            result = self._call_tool("hgrid_ui_execute_plan", launch)
            if pins is None and result.get("task_id"):
                tid = str(result["task_id"])
                chat_notify = self.control.reconcile_chat_notification(
                    task_id=tid,
                    plan_id=plan["plan_id"],
                    task_status=str(result.get("status") or "running"),
                    ack_keys=[f"{tid}/start"],
                )
                result = {**result, "defaults_started": True, "plan_id": plan["plan_id"], "chat_notify": chat_notify}
            atomic_write_json(path, {**receipt, "result": result})
            return result

    def _call_tool(
        self, name: str, arguments: Mapping[str, Any], *,
        confirmed_routes: dict[str, list[str]] | None = None,
        confirmed_task_id: str | None = None,
        chat_snapshot: Mapping[str, Any] | None = None,
        request_params: Mapping[str, Any] | None = None,
        text_only: bool = False,
    ) -> dict[str, Any]:
        if name == "hgrid_chat_plan":
            if arguments.get("action") == "mode":
                return self.interaction.resolve(request_params or {}, self.ui_enabled, arguments)
            self._chat_confirmation_required = True
            result = handle_chat(self, arguments)
            if result.get("ok") and arguments.get("action") == "create":
                self.interaction.resolve(request_params or {}, self.ui_enabled, {"mode": "chat"})
            return result
        if name == "hgrid_capabilities":
            from .router.selector import shared_pool_states
            probed = probe_local_harnesses(versions=False)
            snapshot = {}
            sync_discovered_routes(self.config, self.state_db, probe_report=probed, out_snapshot=snapshot, persist=False)
            synced = snapshot["routes"]
            states = shared_pool_states(synced, snapshot["pool_states"])
            return enforce_response_size_guard(
                {
                    "version": __version__,
                    "routing_mode": self.config.routing.mode,
                    "strategy": self.config.routing.strategy,
                    "prefer_subscription_over_metered": self.config.routing.prefer_subscription_over_metered,
                    "playbooks": [p.playbook_id for p in list_playbooks()],
                    "subscription_usage": self.control.subscription_usage(synced, states),
                    "usable_routes": [r.route_id for r in synced if r.usable and not
                                      self.engine.selector._effective_quota_tier(r, states)[1]],
                }
            )

        if name == "hgrid_start_council" and self.ui_enabled:
            if not self._direct_council_enabled():
                return {"ok": False, "error": "plan_confirmation_required"}
            return self._start_council(arguments)
        if name == "hgrid_plan":
            check = arguments.get("check_command")
            if arguments.get("playbook") == "code_strict" and (
                not isinstance(check, list) or not check
                or not all(isinstance(arg, str) for arg in check) or not check[0].strip()
            ):
                return {"ok": False, "error": "check_command_required",
                        "user_message": "严格代码任务需要验证命令。请用 check_command 传入可执行文件和参数后重新预览。",
                        "tech_detail": {"code": "check_command_required"}}
            if arguments.get("execute_defaults", False) is not False:
                required = {"request_id", "playbook", "goal", "workspace_path"}
                if (arguments["execute_defaults"] is not True
                        or set(arguments) - required - {"execute_defaults", "check_command"}
                        or any(not isinstance(arguments.get(k), str) or not arguments[k].strip() for k in required)
                        or arguments["playbook"] not in {"code_strict", "app_builder", "research_ops", "council_decision"}
                        or ("check_command" in arguments and arguments["playbook"] != "code_strict")):
                    return {"ok": False, "error": "plan_confirmation_required"}
                return self._launch_once(arguments)
            options = workflow_options(arguments)
            plan = self.control.plan_task(
                goal=str(arguments["goal"]),
                workspace_path=str(arguments["workspace_path"]),
                playbook_id=workflow_template(options, arguments),
                workflow=options,
                host_mode_hint=arguments.get("host_mode_hint"),
                host_profile_hint=arguments.get("host_profile_hint"),
                fallback_routes=arguments.get("fallback_routes"),
                design_context=arguments.get("design_context"),
                strategy_override=arguments.get("strategy"),
                pinned_routes=arguments.get("pinned_routes"),
                check_command=arguments.get("check_command"),
            )
            if plan.get("ok") and (not self.ui_enabled or text_only):
                self._chat_confirmation_required = True
                chat = handle_chat(self, {"action": "show", "plan_id": plan["plan_id"]})
                if not chat.get("ok"):
                    return chat
                return {**plan, **chat}
            if plan.get("ok"):
                return {**plan, "user_message": PICKER_MESSAGE, "host_instruction": PICKER_INSTRUCTION}
            return plan

        if name == "hgrid_ui_execute_plan":
            from .security import sha256_json

            plan_id = str(arguments["plan_id"])
            plan_rec = self.control.load_plan(plan_id)
            if not plan_rec:
                return {
                    "ok": False,
                    "error": f"plan_not_found:{plan_id}",
                    "user_message": "未找到对应的排班计划，请重新预览排班。",
                    "tech_detail": {"plan_id": plan_id},
                }
            if plan_rec.get("cancelled"):
                return {"ok": False, "error": "plan_cancelled", "user_message": "排班已取消，请重新预览。"}
            if chat_snapshot is not None and chat_snapshot != plan_rec:
                return {"ok": False, "error": "stale_chat_preview", "user_message": "排班已变更，请重新确认。"}
            task_id = str(plan_rec.get("task_id") or f"tsk_{plan_id.removeprefix('pln_')}")
            plan_rev = int(plan_rec.get("plan_revision", 1))
            plan_goal_digest = str(plan_rec.get("goal_digest") or self.control._compute_goal_digest(str(plan_rec.get("goal") or "")))
            plan_config_digest = str(plan_rec.get("config_digest") or "")

            # Check identity mismatches that must ALWAYS be rejected (even against prior receipts)
            req_task_id = arguments.get("task_id")
            if req_task_id is not None and str(req_task_id).strip() != task_id:
                return {
                    "ok": False,
                    "error": "task_id_mismatch",
                    "user_message": "错卡或串单：确认请求的任务编号与排班计划不一致，已拒绝启动。",
                    "tech_detail": {"plan_id": plan_id, "expected_task_id": req_task_id, "actual_task_id": task_id},
                }
            req_goal_digest = arguments.get("goal_digest")
            if req_goal_digest is not None and str(req_goal_digest).strip() != plan_goal_digest:
                return {
                    "ok": False,
                    "error": "goal_mismatch",
                    "user_message": "任务目标已变化，与确认卡片不一致，请重新预览排班。",
                    "tech_detail": {"plan_id": plan_id, "expected_goal_digest": req_goal_digest, "actual_goal_digest": plan_goal_digest},
                }

            identity = ("task_id", "goal_digest", "config_digest", "plan_revision")
            if "plan_revision" in arguments and str(arguments["plan_revision"]) != str(plan_rev):
                return {"ok": False, "error": "stale_plan_revision", "user_message": "排班版本已变化，请重新预览。"}
            if plan_rev > 1 or any(k in arguments for k in identity):
                if not all(arguments.get(k) for k in identity):
                    return {"ok": False, "error": "incomplete_identity", "user_message": "卡片信息不完整，请重新预览。"}
            mode = plan_rec.get("workflow_mode")
            parallel = bool((plan_rec.get("workflow") or {}).get("parallel"))
            if arguments.get("workflow_mode", mode) != mode or (
                mode == "custom" and bool(arguments.get("parallel", parallel)) != parallel
            ):
                return {"ok": False, "error": "workflow_mode_mismatch", "user_message": "执行模式已变化，请重新计算排班。",
                        "tech_detail": {"plan_id": plan_id, "expected_mode": mode}}
            if self.control._compute_goal_digest(str(plan_rec.get("goal") or "")) != plan_goal_digest:
                return {"ok": False, "error": "goal_mismatch", "user_message": "任务目标已变化，请重新预览。"}
            effective_plan = dict(plan_rec)
            if "workflow_mode" in arguments:
                from .workflow.playbooks import build_effective_playbook
                options = workflow_options(arguments)
                template = workflow_template(options, effective_plan)
                effective = build_effective_playbook(template, **options)
                ids = {s.stage_id for s in effective.stages}
                pins = arguments.get("pinned_routes") or {}
                backups_in = arguments.get("fallback_routes") or {}
                if set(pins) != ids or any(not pins[k] or (pins[k] != "__skip__" and k not in backups_in)
                                           for k in ids):
                    return {
                        "ok": False,
                        "error": "incomplete_confirmation",
                        "user_message": "排班席位或替补信息不完整，请核对后重新确认。",
                        "tech_detail": {"plan_id": plan_id, "expected_stages": sorted(ids)},
                    }
                effective_plan.update(
                    playbook_id=template,
                    workflow=options,
                    pinned_routes={},
                    roster=[{"stage_id": s.stage_id, "skipped": False} for s in effective.stages],
                )
            merged_pins = dict(effective_plan.get("pinned_routes") or {})
            if isinstance(arguments.get("pinned_routes"), Mapping):
                merged_pins.update({str(k): str(v) for k, v in arguments["pinned_routes"].items() if v})
            pins_ok, pins_err = self.control.validate_plan_pins(effective_plan, merged_pins)
            if not pins_ok:
                return {
                    "ok": False,
                    "error": pins_err or "invalid_pinned_routes",
                    "user_message": "选定的节点模型不可用或席位不合法，请重新选择。",
                    "tech_detail": {"plan_id": plan_id, "code": pins_err},
                }
            backups = arguments.get("fallback_routes", {})
            if not isinstance(backups, Mapping):
                return {"ok": False, "error": "invalid_fallback_routes"}
            plans_dir = self.engine.runs_dir / "_plans"
            receipt_path = plans_dir / f"{plan_id}.launch.json"
            selection = {"pins": merged_pins, "backups": backups, "workflow": effective_plan.get("workflow")}
            selection_sha = sha256_json(selection)
            req_rev = arguments.get("plan_revision")
            req_cfg_digest = arguments.get("config_digest")

            with (plans_dir / f"{plan_id}.lock").open("a") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                if self.control.load_plan(plan_id) != plan_rec:
                    return {"ok": False, "error": "stale_plan_revision", "user_message": "排班已更新，请重新预览。"}
                previous = None
                if receipt_path.is_file():
                    previous = json.loads(receipt_path.read_text(encoding="utf-8"))
                    prev_rev = int(previous.get("plan_revision", plan_rev))
                    if req_rev is not None and int(req_rev) != prev_rev:
                        return {
                            "ok": False,
                            "error": "stale_plan_revision",
                            "user_message": f"旧版卡片（v{req_rev}）与已确认版本（v{prev_rev}）不一致，已拒绝。",
                            "tech_detail": {"plan_id": plan_id, "expected_revision": req_rev, "confirmed_revision": prev_rev},
                        }
                    # Idempotent replay FIRST: the first worker may already have put a confirmed route on cooldown.
                    if previous.get("selection") == selection and "result" in previous:
                        prev_res = previous["result"]
                        chat_notify = self.control.reconcile_chat_notification(
                            task_id=str(prev_res.get("task_id") or task_id),
                            plan_id=plan_id,
                        )
                        return {
                            **prev_res,
                            "plan_id": plan_id,
                            "task_id": str(prev_res.get("task_id") or task_id),
                            "plan_revision": prev_rev,
                            "chat_notify": chat_notify,
                            "replayed": True,
                        }

                # Check durable SQLite confirmation table as well
                db_conf = self.state_db.get_plan_confirmation(plan_id)
                if db_conf is not None:
                    if req_rev is not None and int(req_rev) != int(db_conf["plan_revision"]):
                        return {
                            "ok": False,
                            "error": "stale_plan_revision",
                            "user_message": "旧版排班卡片与已确认版本不一致，已拒绝启动。",
                            "tech_detail": {"plan_id": plan_id, "expected_revision": req_rev, "confirmed_revision": db_conf["plan_revision"]},
                        }
                    if db_conf["selection_sha256"] == selection_sha and db_conf.get("result"):
                        prev_res = db_conf["result"]
                        chat_notify = self.control.reconcile_chat_notification(
                            task_id=str(prev_res.get("task_id") or task_id),
                            plan_id=plan_id,
                        )
                        return {
                            **prev_res,
                            "plan_id": plan_id,
                            "task_id": str(prev_res.get("task_id") or task_id),
                            "plan_revision": int(db_conf["plan_revision"]),
                            "chat_notify": chat_notify,
                            "replayed": True,
                        }
                    if db_conf["selection_sha256"] != selection_sha:
                        return {
                            "ok": False,
                            "error": "plan_already_confirmed",
                            "user_message": "该排班已使用其他配置确认启动，拒绝重复修改或串单。",
                            "tech_detail": {"plan_id": plan_id, "task_id": task_id},
                        }

                # Validate revision, expiry, and config drift for new confirmation
                valid_ok, valid_err, valid_msg, valid_detail = self.control.validate_plan_confirmation(
                    plan_rec,
                    expected_task_id=req_task_id,
                    expected_revision=int(req_rev) if req_rev is not None else None,
                    expected_goal_digest=req_goal_digest,
                    expected_config_digest=req_cfg_digest,
                )
                if not valid_ok:
                    return {
                        "ok": False,
                        "error": valid_err,
                        "user_message": valid_msg,
                        "tech_detail": valid_detail,
                    }

                try:
                    primaries, confirmed = self.control.confirm_plan_routes(effective_plan, merged_pins, backups)
                except ValueError as exc:
                    if req_rev is None:
                        raise
                    return {"ok": False, "error": "invalid_model_selection",
                            "user_message": "主选或替补不可用、重复或计费方式已变化，请重新预览并核对模型。",
                            "tech_detail": {"plan_id": plan_id, "reason": str(exc)}}
                receipt = {
                    "confirmed_routes": confirmed,
                    "pinned_routes": primaries,
                    "workflow": effective_plan.get("workflow"),
                    "plan_revision": plan_rev,
                    "goal_digest": plan_goal_digest,
                    "config_digest": plan_config_digest,
                }
                if previous is not None:
                    if any(previous.get(key) != value for key, value in receipt.items() if key in previous):
                        return {
                            "ok": False,
                            "error": "plan_already_confirmed",
                            "user_message": "该排班已确认启动，禁止覆盖已有配置。",
                            "tech_detail": {"plan_id": plan_id, "task_id": task_id},
                        }
                    if "result" in previous:
                        prev_res = previous["result"]
                        chat_notify = self.control.reconcile_chat_notification(
                            task_id=str(prev_res.get("task_id") or task_id),
                            plan_id=plan_id,
                        )
                        return {**prev_res, "plan_id": plan_id, "chat_notify": chat_notify, "replayed": True}
                    if self.state_db.get_task(task_id):
                        chat_notify = self.control.reconcile_chat_notification(task_id=task_id, plan_id=plan_id)
                        return {
                            **self._call_tool("hgrid_status", {"task_id": task_id}),
                            "plan_id": plan_id,
                            "chat_notify": chat_notify,
                            "replayed": True,
                        }
                elif arguments.get("save_as_global_default") and arguments.get("chains_patch"):
                    patch = self.control.patch_config(
                        expected_etag=str(arguments.get("expected_etag") or self.control.patcher.compute_etag()),
                        patch=arguments["chains_patch"],
                    )
                    if not patch.get("ok"):
                        return patch

                conf_state, _ = self.state_db.reserve_plan_confirmation(
                    plan_id=plan_id,
                    task_id=task_id,
                    plan_revision=plan_rev,
                    goal_digest=plan_goal_digest,
                    config_digest=plan_config_digest,
                    selection_sha256=selection_sha,
                )
                if conf_state == "conflict":
                    return {
                        "ok": False,
                        "error": "plan_already_confirmed",
                        "user_message": "检测到并发重复确认且配置不同，已拒绝启动。",
                        "tech_detail": {"plan_id": plan_id, "task_id": task_id},
                    }
                self.state_db.update_decision_record_execution(
                    plan_id=plan_id,
                    task_id=task_id,
                    user_overrides={
                        "pinned_routes": primaries,
                        "fallback_routes": {k: list(v) for k, v in backups.items()},
                        "workflow": effective_plan.get("workflow"),
                    },
                )
                atomic_write_json(receipt_path, receipt)
                self.state_db.register_chat_notification(task_id, plan_id=plan_id, notify_pending=True)
                result = self._call_tool(
                    "hgrid_run",
                    {
                        "goal": effective_plan["goal"],
                        "workspace_path": effective_plan["workspace_path"],
                        "playbook": effective_plan["playbook_id"],
                        "design_context": effective_plan.get("design_context"),
                        "strategy": effective_plan.get("strategy_override"),
                        "pinned_routes": primaries,
                        "check_command": effective_plan.get("check_command"),
                        "workflow": effective_plan.get("workflow"),
                        "async_mode": "true",
                    },
                    confirmed_routes=confirmed,
                    confirmed_task_id=task_id,
                )
                if result.get("task_id"):
                    chat_notify = self.control.reconcile_chat_notification(
                        task_id=str(result["task_id"]),
                        plan_id=plan_id,
                        task_status=str(result.get("status") or "running"),
                    )
                    result = {
                        **result,
                        "plan_id": plan_id,
                        "plan_revision": plan_rev,
                        "goal_digest": plan_goal_digest,
                        "chat_notify": chat_notify,
                    }
                    atomic_write_json(receipt_path, {**receipt, "selection": selection, "result": result})
                    self.state_db.finalize_plan_confirmation(plan_id, result)
                return result

        if name == "hgrid_run":
            if (self.ui_enabled or self._chat_confirmation_required) and confirmed_routes is None:
                return {"ok": False, "error": "plan_confirmation_required"}
            async_mode = str(arguments.get("async_mode", "auto"))
            run_async = async_mode == "true" or (async_mode == "auto" and self.ui_enabled)
            run_kwargs = dict(
                goal=str(arguments["goal"]),
                workspace_path=str(arguments["workspace_path"]),
                playbook_id=str(arguments.get("playbook", "code_strict")),
                design_context=arguments.get("design_context"),
                strategy_override=arguments.get("strategy"),
                pinned_routes=arguments.get("pinned_routes"),
                workflow=arguments.get("workflow") if confirmed_routes is not None else None,
                confirmed_routes=confirmed_routes,
                check_command=arguments.get("check_command"),
            )
            if run_async:
                task_id = confirmed_task_id or f"tsk_{uuid.uuid4().hex[:10]}"
                run_dir = self.engine.runs_dir / task_id
                run_dir.mkdir(parents=True, exist_ok=True)
                # A detached worker creates its task row after the launch response.
                now = time.monotonic()
                self._starting = {k: v for k, v in self._starting.items() if v[0] > now}
                self._starting[task_id] = (now + 5, run_kwargs["playbook_id"])
                # Use a detached OS subprocess in production so MCP restarts never orphan running tasks
                has_only_mock = set(self.engine.adapters.keys()) == {"mock"}
                if not has_only_mock:
                    spec_path = run_dir / "worker_spec.json"
                    spec_payload = {"task_id": task_id, **run_kwargs}
                    spec_path.write_text(json.dumps(spec_payload, ensure_ascii=False, indent=2), encoding="utf-8")
                    log_path = run_dir / "worker.log"
                    cmd = [
                        sys.executable,
                        "-m",
                        "harnessgrid.cli",
                        "--state-dir",
                        str(self.state_db.state_dir),
                        "worker",
                        str(spec_path),
                    ]
                    if self.control.patcher.config_path.is_file():
                        cmd[3:3] = ["--config", str(self.control.patcher.config_path)]
                    try:
                        log_fh = log_path.open("ab")
                    except OSError:
                        return {"ok": False, "error": "worker_log_unavailable"}
                    with log_fh:
                        try:
                            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log_fh,
                                                    stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
                        except OSError:
                            self._starting.pop(task_id, None)
                            return {"ok": False, "error": "worker_launch_failed"}
                    self._launches[task_id] = proc
                    return enforce_response_size_guard(
                        {
                            "view": "run",
                            "task_id": task_id,
                            "playbook_id": run_kwargs["playbook_id"],
                            "status": "running",
                            "worker_pid": proc.pid,
                            "detached": True,
                            "last_seq": 0,
                        }
                    )

                def _bg() -> None:
                    self.engine.run_task(task_id=task_id, **run_kwargs)

                th = threading.Thread(target=_bg, daemon=True)
                th.start()
                self._launches[task_id] = th
                return enforce_response_size_guard(
                    {
                        "view": "run",
                        "task_id": task_id,
                        "playbook_id": run_kwargs["playbook_id"],
                        "status": "running",
                        "detached": False,
                        "last_seq": 0,
                    }
                )
            res = self.engine.run_task(**run_kwargs)
            return enforce_response_size_guard({"view": "run", **res})

        if name == "hgrid_status":
            if "task_id" not in arguments:
                return self.control.recent_tasks()
            task_id = str(arguments["task_id"])
            if task_id.startswith("pln_"):
                task_id = "tsk_" + task_id.removeprefix("pln_")
            from .workflow.runtime import inspect_worker, timings
            task = inspect_worker(self.state_db, task_id)
            if not task:
                pending = self._starting.get(task_id)
                if pending and time.monotonic() < pending[0]:
                    return {"view": "run", "task_id": task_id, "playbook_id": pending[1],
                            "status": "running", "last_seq": 0, "events": []}
                return {"error": f"task not found: {task_id}"}
            deliverables, warnings = self.control.read_deliverables(task)
            council_decision_md = None
            if task.get("deliverables_path"):
                deliv_path = Path(task["deliverables_path"])
                decision_file = deliv_path.parent / "council" / "decision.md"
                try:
                    with decision_file.open(encoding="utf-8") as stream:
                        council_decision_md = stream.read(65537)
                except (OSError, UnicodeError):
                    if task["playbook_id"] == "council_decision":
                        warnings.append("decision_unreadable")
            all_events = self.state_db.list_events(task_id)
            events = all_events[-20:] if self.ui_enabled else all_events[-100:]
            timing_info = timings(task, all_events)
            progress = self.control.council_progress(task, all_events) or {}
            
            payload: dict[str, Any] = {
                "view": "decision" if council_decision_md else "run",
                "task_id": task_id,
                "status": task["status"],
                "playbook_id": task["playbook_id"],
                "task": {
                    "task_id": task["task_id"],
                    "playbook_id": task["playbook_id"],
                    "status": task["status"],
                    "title": task["title"],
                    "created_at": task["created_at"],
                    "updated_at": task["updated_at"],
                } if self.ui_enabled else task,
                "deliverables": deliverables,
                "council_decision_summary": (progress.get("summary") if council_decision_md else None),
                "events": events,
                "timings": timing_info,
                "last_seq": events[-1]["seq"] if events else 0,
                "council_progress": progress,
                "execution_summary": self.control.build_execution_summary(task, all_events, progress, timing_info),
            }
            if warnings:
                payload["warnings"] = warnings
            if self.ui_enabled:
                payload["artifacts_manifest"] = self.control._artifacts_manifest(task_id)
            # Status is data-only, including in interactive hosts.
            payload["council_decision_markdown"] = council_decision_md[:65536] if council_decision_md else None
            if council_decision_md:
                payload["decision_truncated"] = len(council_decision_md) > 65536
            if task["status"] in {"failed", "waiting_quota"}:
                blocker = self.control.build_blocker_summary(task_id, task["status"], all_events)
                if blocker:
                    payload["blocker"] = blocker
            return enforce_response_size_guard(payload)

        if name == "hgrid_wait":
            task_id = str(arguments["task_id"])
            if task_id.startswith("pln_"):
                task_id = "tsk_" + task_id.removeprefix("pln_")
            timeout_seconds = max(0.05, min(float(arguments.get("timeout_seconds", 180)), 600.0))
            poll_interval_ms = max(20, min(int(arguments.get("poll_interval_ms", 1000)), 5000))
            deadline = time.monotonic() + timeout_seconds
            terminal = {"ready_to_apply", "completed", "applied", "failed", "rolled_back", "waiting_quota"}
            while True:
                from .workflow.runtime import inspect_worker
                task = inspect_worker(self.state_db, task_id)
                if task is None and time.monotonic() >= self._starting.get(task_id, (0, ""))[0]:
                    return {"error": f"task not found: {task_id}"}
                if task and task["status"] in terminal:
                    return {**self._call_tool("hgrid_status", {"task_id": task_id}), "timed_out": False}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {**self._call_tool("hgrid_status", {"task_id": task_id}), "timed_out": True}
                time.sleep(min(poll_interval_ms / 1000.0, remaining))

        if name == "hgrid_apply":
            return enforce_response_size_guard(self.engine.apply_task(str(arguments["task_id"])))

        if name == "hgrid_rollback":
            return enforce_response_size_guard(self.engine.rollback_task(str(arguments["task_id"])))

        # --- UI / App-only tools (guarded by ui_enabled or explicit call) ---
        if name == "hgrid_ui_open_console":
            if arguments.get("refresh_usage_only") is True:
                return self.control.get_usage(refresh=True)
            if arguments.get("recompute_plan_id"):
                return self.control.recompute_plan(
                    str(arguments["recompute_plan_id"]),
                    workflow_mode=arguments.get("workflow_mode"),
                    parallel=bool(arguments.get("parallel", False)),
                    goal=arguments.get("goal"),
                )
            if arguments.get("refresh_plan_id"):
                source = self.control.load_plan(arguments["refresh_plan_id"])
                if not source:
                    return {"ok": False, "error": "plan_not_found"}
                workflow = source.get("workflow")
                context = source.get("design_context")
                template = source["playbook_id"]
                if arguments.get("handoff"):
                    task_id = "tsk_" + source["plan_id"][4:]
                    decision = self.engine.runs_dir / task_id / "council" / "decision.md"
                    if not decision.is_file():
                        return {"ok": False, "error": "decision_not_found"}
                    context = decision.read_text(encoding="utf-8")[:65536]
                    workflow = {"workflow_mode": "relay"}
                    template = workflow_template(workflow, source)
                return self.control.plan_task(
                    goal=source["goal"], workspace_path=source["workspace_path"],
                    design_context=context, playbook_id=template, workflow=workflow,
                    strategy_override=source.get("strategy_override"), check_command=source.get("check_command"))
            return {**self.control.get_console_snapshot(tab=arguments.get("tab")),
                    "direct_council_enabled": self._direct_council_enabled()}

        if name == "hgrid_ui_open_monitor":
            return self.control.get_monitor_snapshot(task_id=arguments.get("task_id"))

        if name == "hgrid_ui_poll_events":
            key = str(arguments["task_id"])
            plan_id = str(arguments["plan_id"]) if isinstance(arguments.get("plan_id"), str) else None
            ack_keys = arguments.get("ack_keys") if isinstance(arguments.get("ack_keys"), list) else None
            add_outbox = arguments.get("add_outbox") if isinstance(arguments.get("add_outbox"), list) else None
            remove_outbox_keys = (
                arguments.get("remove_outbox_keys") if isinstance(arguments.get("remove_outbox_keys"), list) else None
            )
            ack_terminal = str(arguments["ack_terminal"]) if isinstance(arguments.get("ack_terminal"), str) else None
            result = self.control.poll_events(
                task_id=key,
                after_seq=int(arguments.get("after_seq", 0)),
                limit=int(arguments.get("limit", 100)),
                plan_id=plan_id,
                ack_keys=ack_keys,
                add_outbox=add_outbox,
                remove_outbox_keys=remove_outbox_keys,
                ack_terminal=ack_terminal,
            )
            worker = self._launches.get(key)
            if result.get("ok"):
                self._launches.pop(key, None)
            elif worker is not None:
                exited = not worker.is_alive() if isinstance(worker, threading.Thread) else worker.poll() is not None
                if not self.state_db.get_task(key):
                    st = "failed" if exited else "starting"
                    chat_notify = self.control.reconcile_chat_notification(
                        task_id=key,
                        plan_id=plan_id,
                        task_status=st,
                        ack_keys=ack_keys,
                        add_outbox=add_outbox,
                        remove_outbox_keys=remove_outbox_keys,
                        ack_terminal=ack_terminal,
                    )
                    return {
                        "ok": True,
                        "task_id": key,
                        "status": st,
                        "events": [],
                        "error_code": "worker_launch_failed" if exited else None,
                        "chat_notify": chat_notify,
                    }
            elif not result.get("ok") and plan_id and (ack_keys or add_outbox or remove_outbox_keys or ack_terminal):
                # Persist early `/start` outbox/ack even before detached worker inserts its `tasks` row.
                self.control.reconcile_chat_notification(
                    task_id=key,
                    plan_id=plan_id,
                    task_status="starting",
                    ack_keys=ack_keys,
                    add_outbox=add_outbox,
                    remove_outbox_keys=remove_outbox_keys,
                    ack_terminal=ack_terminal,
                )
            return result

        if name == "hgrid_ui_read_artifact":
            return self.control.read_artifact(
                task_id=str(arguments["task_id"]),
                artifact=str(arguments["artifact"]),
                offset_bytes=int(arguments.get("offset_bytes", 0)),
                max_bytes=int(arguments.get("max_bytes", 131072)),
            )

        if name == "hgrid_ui_patch_config":
            return self.control.patch_config(
                expected_etag=str(arguments["expected_etag"]),
                patch=arguments["patch"],
            )

        if name == "hgrid_ui_run_smoke":
            return self.control.run_smoke(
                scope=str(arguments.get("scope", "subscription_only")),
                route_ids=arguments.get("route_ids"),
                allow_metered_cost=arguments.get("allow_metered_cost") is True,
            )

        if name == "hgrid_ui_task_action":
            return self.control.task_action(
                action=str(arguments["action"]),
                task_id=str(arguments["task_id"]),
                expected_artifact_sha256=arguments.get("expected_artifact_sha256"),
                idempotency_key=arguments.get("idempotency_key"),
            )

        if name == "hgrid_ui_sync_models":
            return self.control.sync_channel_models(account_id=str(arguments["account_id"]))

        raise ValueError(f"Unknown MCP tool: {name}")

    def _project_llm_text_payload(self, tool_name: str, data: Mapping[str, Any], *, include_report: bool = False) -> Mapping[str, Any]:
        if data.get("interaction") == "chat" and "preview_id" in data:
            return {k: data[k] for k in ("ok", "interaction", "plan_id", "preview_id", "plan_revision",
                                        "user_message", "requires_metered_approval", "routes", "seat_routes") if k in data}
        if not data.get("ok", True) or "error" in data:
            return data
        if self.ui_enabled and tool_name == "hgrid_plan":
            if data.get("view") == "run" and data.get("task_id"):
                return {k: data.get(k) for k in ("view", "task_id", "playbook_id", "status", "defaults_started")}
            return {
                "ok": True,
                "view": "plan",
                "plan_id": data.get("plan_id"),
                "task_id": data.get("task_id"),
                "plan_revision": data.get("plan_revision"),
                "playbook_id": data.get("playbook_id"),
                "user_message": PICKER_MESSAGE,
                "host_instruction": PICKER_INSTRUCTION,
                "risk_notices": data.get("risk_notices") or [],
            }
        if tool_name in {"hgrid_status", "hgrid_wait"}:
            # Text-only hosts also pay for every repeated event. Leave the full log
            # in structuredContent and project the latest human-readable update.
            events = data.get("events") or []
            latest = next((e for e in reversed(events)
                           if isinstance(e, Mapping) and e.get("user_message")), None)
            last_event = ({key: latest.get(key) for key in ("stage_id", "event_type")}
                          if latest else {})
            if latest:
                last_event["user_message"] = str(latest["user_message"])[:320]
            if data.get("status") == "running":
                cp = data.get("council_progress") or {}
                assignments = cp.get("assignments")
                active_models: list[str] = []
                running = {s["stage_id"] for s in cp.get("seats", ()) if s.get("state") == "running"}
                rows = (a for sid, a in assignments.items() if "seats" not in cp or sid in running) if isinstance(
                    assignments, Mapping
                ) else assignments or ()
                for a in rows:
                    if isinstance(a, Mapping) and not a.get("skipped"):
                        m = a.get("final_model") or a.get("model") or a.get("primary_model")
                        if m:
                            active_models.append(str(m))
                if not active_models and isinstance(cp.get("models"), Mapping):
                    active_models = [str(m) for sid, m in cp["models"].items()
                                     if m and ("seats" not in cp or sid in running)]
                progress = {key: cp[key] for key in ("completed_reviews", "total_reviews", "switched")
                            if key in cp}
                if cp.get("switched") and isinstance(assignments, Mapping):
                    progress["assignments"] = {sid: assignments[sid] for sid in cp["switched"]
                                               if sid in assignments}
                timings = data.get("timings") or {}
                return {
                    "task_id": data.get("task_id"),
                    "playbook_id": data.get("playbook_id"),
                    "status": "running",
                    "last_seq": data.get("last_seq", 0),
                    "timed_out": data.get("timed_out", False),
                    "active_models": active_models,
                    **({"last_event": last_event} if latest else {}),
                    **({"council_progress": progress} if progress else {}),
                    **{k: timings[k] for k in ("total_ms", "heartbeat_stale") if k in timings},
                }
            slim = dict(data)
            if data.get("status") == "waiting_quota":
                slim["auto_resume"] = False
                slim["host_instruction"] = (
                    "Worker paused. Never promise an automatic retry. Report the blocker, known reset time "
                    "or unknown, and the manual hgrid resume command."
                )
            slim.pop("events", None)
            slim.pop("artifacts_manifest", None)
            if latest and data.get("status") in {"failed", "waiting_quota"} and not data.get("blocker"):
                slim["last_event"] = last_event
            report = slim.get("council_decision_markdown") or ""
            if not include_report and len(report) > 2400 and slim.get("council_decision_summary"):
                # Full report remains in structuredContent and the decision artifact.
                slim.pop("council_decision_markdown")
                slim["decision_truncated"] = True
                slim["full_report"] = "hgrid_status(task_id=..., include_report=true)"
                if match := re.search(r"(?im)^OUTCOME:\s*([A-Z_]+)", report):
                    slim["outcome"] = match.group(1)
                slim["task"] = {k: v for k, v in (slim.get("task") or {}).items()
                                if k in {"title", "created_at", "updated_at"}}
                if isinstance(slim.get("deliverables"), Mapping):
                    delivery = slim["deliverables"]
                    verification = delivery.get("verification") or {}
                    slim["deliverables"] = {"actions": delivery.get("actions"),
                                            "verdict": verification.get("verdict"),
                                            "checks_run": verification.get("checks_run")}
                if isinstance(slim.get("council_progress"), Mapping):
                    slim["council_progress"] = {k: v for k, v in slim["council_progress"].items()
                                                if k in {"completed_reviews", "total_reviews", "assignments", "switched"}}
            if slim.get("council_decision_markdown"):
                slim.pop("council_decision_summary", None)
                if isinstance(slim.get("council_progress"), Mapping):
                    slim["council_progress"] = {k: v for k, v in slim["council_progress"].items()
                                                if k not in {"summary", "subscription_usage"}}
            return slim
        return data

    def handle_message(self, msg: Mapping[str, Any]) -> dict[str, Any] | None:
        req_id = msg.get("id")
        method = str(msg.get("method", ""))

        if method == "notifications/initialized":
            return None

        if method == "initialize":
            params = msg.get("params") or {}
            if isinstance(params, Mapping) and not self.ui_enabled:
                self.ui_enabled = _client_supports_ui(params)
            if isinstance(params, Mapping):
                self.interaction.initialize(params, self.ui_enabled)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "harnessgrid", "version": __version__},
                    "capabilities": {"tools": {}, **({"resources": {}} if self.ui_enabled else {})},
                },
            }

        if method == "resources/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": RESOURCES_MANIFEST if self.ui_enabled else []}}

        if method == "resources/read":
            params = msg.get("params") or {}
            uri = str(params.get("uri", ""))
            if not self.ui_enabled or uri not in (APP_HTML_URI, LEGACY_APP_HTML_URI):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown resource URI: {uri}"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": APP_HTML_MIME,
                            "text": load_app_html(),
                        }
                    ]
                },
            }

        if method == "tools/list":
            chat = self.interaction.resolve(msg.get("params") or {}, self.ui_enabled)["interaction"] == "chat"
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self._tools_for_client(chat=chat)}}

        if method == "tools/call":
            if os.environ.get("HGRID_CHILD_WORKER", "").strip() == "1":
                return {"jsonrpc": "2.0", "id": req_id,
                        "error": {"code": -32601, "message": "Tools disabled for child workers"}}
            params = msg.get("params") or {}
            tool_name = str(params.get("name", ""))
            args = params.get("arguments") or {}
            chat = self.interaction.resolve(params, self.ui_enabled)["interaction"] == "chat"
            if tool_name.startswith("hgrid_ui_") and chat:
                return {"jsonrpc": "2.0", "id": req_id,
                        "error": {"code": -32601, "message": "Use hgrid_chat_plan for text confirmation"}}
            try:
                data = enforce_response_size_guard(self._call_tool(tool_name, args, request_params=params, text_only=chat))
                # Keep wire envelope strictly <= MAX_MCP_PAYLOAD_BYTES (512 KiB)
                llm_view = self._project_llm_text_payload(
                    tool_name, data, include_report=tool_name == "hgrid_status" and args.get("include_report") is True
                )
                compact_text = json.dumps(llm_view, ensure_ascii=False, separators=(",", ":"))
                envelope: dict[str, Any] = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": compact_text}],
                        "structuredContent": data,
                        "isError": False,
                    },
                }
                wire_len = len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                if wire_len > MAX_MCP_PAYLOAD_BYTES:
                    # Keep structuredContent intact (already <= 512 KiB) and summarize text content
                    summary_obj = {
                        "ok": data.get("ok", True),
                        "view": data.get("view"),
                        "task_id": data.get("task_id"),
                        "status": data.get("status"),
                        "truncated_text_summary": True,
                    }
                    envelope["result"]["content"] = [
                        {"type": "text", "text": json.dumps(summary_obj, ensure_ascii=False)}
                    ]
                    if len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_MCP_PAYLOAD_BYTES:
                        fallback = {
                            "ok": False,
                            "error": "response_payload_too_large",
                            "max_bytes": MAX_MCP_PAYLOAD_BYTES,
                        }
                        envelope["result"]["content"] = [{"type": "text", "text": json.dumps(fallback)}]
                        envelope["result"]["structuredContent"] = fallback
                return envelope
            except Exception as exc:
                safe_err = sanitize_text(str(exc))
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"error": safe_err}, ensure_ascii=False)}],
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve_stdio(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            response = self.handle_message(msg)
            if response is not None:
                out_stream.write(json.dumps(response, ensure_ascii=False) + "\n")
                out_stream.flush()
