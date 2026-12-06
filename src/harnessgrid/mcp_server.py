"""Zero-dependency JSON-RPC 2.0 stdio MCP Server for Antigravity, Cursor, Orca, Codex, and Claude Code."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Mapping, TextIO

from . import __version__
from .config import GridConfig
from .router.discovery import probe_local_harnesses, sync_discovered_routes
from .router.state_db import StateDB
from .workflow.engine import WorkflowEngine
from .workflow.playbooks import list_playbooks

TOOLS_MANIFEST: list[dict[str, Any]] = [
    {
        "name": "hgrid_capabilities",
        "description": "Inspect available AI harness batteries, discovered routes, and playbooks.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "hgrid_run",
        "description": "Run a quota-aware, contract-gated multi-harness workflow (code_strict, app_builder, research_ops, or parallel A/B/C->D council_decision).",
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
                "pinned_routes": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "Optional stage_id -> route_id overrides (e.g. analyst_a/analyst_b/analyst_c/decision or design/implement/verify).",
                },
                "check_command": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "hgrid_status",
        "description": "Get status, deliverables, and dual-tone events for a HarnessGrid task.",
        "inputSchema": {
            "type": "object",
            "required": ["task_id"],
            "properties": {"task_id": {"type": "string"}},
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


class HarnessGridMCPServer:
    def __init__(
        self,
        config: GridConfig,
        state_db: StateDB,
        *,
        engine: WorkflowEngine | None = None,
    ) -> None:
        self.config = config
        self.state_db = state_db
        self.engine = engine or WorkflowEngine(config, state_db)

    def _call_tool(self, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        if name == "hgrid_capabilities":
            probed = probe_local_harnesses()
            synced = sync_discovered_routes(self.config, self.state_db, probe_report=probed)
            return {
                "version": __version__,
                "routing_mode": self.config.routing.mode,
                "strategy": self.config.routing.strategy,
                "playbooks": [p.playbook_id for p in list_playbooks()],
                "usable_routes": [r.route_id for r in synced if r.usable],
            }

        if name == "hgrid_run":
            return self.engine.run_task(
                goal=str(arguments["goal"]),
                workspace_path=str(arguments["workspace_path"]),
                playbook_id=str(arguments.get("playbook", "code_strict")),
                design_context=arguments.get("design_context"),
                strategy_override=arguments.get("strategy"),
                pinned_routes=arguments.get("pinned_routes"),
                check_command=arguments.get("check_command"),
            )

        if name == "hgrid_status":
            task_id = str(arguments["task_id"])
            task = self.state_db.get_task(task_id)
            if not task:
                return {"error": f"task not found: {task_id}"}
            deliverables = None
            council_decision_md = None
            if task.get("deliverables_path") and Path(task["deliverables_path"]).is_file():
                deliv_path = Path(task["deliverables_path"])
                deliverables = json.loads(deliv_path.read_text(encoding="utf-8"))
                decision_file = deliv_path.parent / "council" / "decision.md"
                if decision_file.is_file():
                    council_decision_md = decision_file.read_text(encoding="utf-8")
            return {
                "task": task,
                "deliverables": deliverables,
                "council_decision_markdown": council_decision_md,
                "events": self.state_db.list_events(task_id),
            }

        if name == "hgrid_apply":
            return self.engine.apply_task(str(arguments["task_id"]))

        if name == "hgrid_rollback":
            return self.engine.rollback_task(str(arguments["task_id"]))

        raise ValueError(f"Unknown MCP tool: {name}")

    def handle_message(self, msg: Mapping[str, Any]) -> dict[str, Any] | None:
        req_id = msg.get("id")
        method = str(msg.get("method", ""))

        if method == "notifications/initialized":
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "harnessgrid", "version": __version__},
                    "capabilities": {"tools": {}},
                },
            }

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_MANIFEST}}

        if method == "tools/call":
            params = msg.get("params") or {}
            tool_name = str(params.get("name", ""))
            args = params.get("arguments") or {}
            try:
                data = self._call_tool(tool_name, args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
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
