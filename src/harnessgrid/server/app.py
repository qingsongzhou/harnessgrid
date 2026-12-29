"""Local HTTP + SSE Daemon API with Bearer token authentication and Origin CSRF protection."""

from __future__ import annotations

import json
import secrets
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .. import __version__
from ..config import GridConfig
from ..control import ControlService
from ..mcp_server import HarnessGridMCPServer, workflow_options, workflow_template
from ..router.state_db import StateDB
from ..security import atomic_write_text, ensure_secure_file
from ..workflow.engine import WorkflowEngine
from ..workflow.playbooks import list_playbooks


def ensure_daemon_token(state_dir: Path) -> str:
    token_path = state_dir / "daemon.token"
    if token_path.is_file():
        token = token_path.read_text(encoding="utf-8").strip()
        if len(token) >= 24:
            ensure_secure_file(token_path, mode=0o600)
            return token
    token = secrets.token_urlsafe(32)
    atomic_write_text(token_path, token + "\n", mode=0o600, check_secrets=False)
    return token


def _is_allowed_origin(origin: str | None) -> bool:
    if not origin:
        return True
    parsed = urlparse(origin)
    return parsed.scheme in {"http", "https"} and parsed.hostname in {"127.0.0.1", "localhost"}


class HarnessGridHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        config: GridConfig,
        state_db: StateDB,
        engine: WorkflowEngine,
        bearer_token: str,
    ) -> None:
        self.grid_config = config
        self.state_db = state_db
        self.engine = engine
        self.control = ControlService(config, state_db, engine=engine)
        self.mcp_bridge = HarnessGridMCPServer(config, state_db, engine=engine, ui_enabled=True)
        self.bearer_token = bearer_token
        super().__init__(server_address, HarnessGridRequestHandler)


class HarnessGridRequestHandler(BaseHTTPRequestHandler):
    server: HarnessGridHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # pragma: no cover - quiet daemon
        return

    def _send_json(self, status: int, payload: Any) -> None:
        body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authenticate(self) -> bool:
        origin = self.headers.get("Origin")
        if not _is_allowed_origin(origin):
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "cross_origin_forbidden"})
            return False
        auth = self.headers.get("Authorization", "")
        expected = f"Bearer {self.server.bearer_token}"
        if not secrets.compare_digest(auth, expected):
            self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})
            return False
        return True

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}

    def do_GET(self) -> None:
        if not self._authenticate():
            return
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.strip("/").split("/") if p]

        if parts == ["v1", "health"]:
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "version": __version__,
                    "state_db": str(self.server.state_db.db_path),
                },
            )
            return

        if parts == ["v1", "usage"]:
            self._send_json(HTTPStatus.OK, self.server.control.get_usage())
            return

        if parts == ["v1", "battery"]:
            routes = self.server.state_db.list_routes(only_usable=False)
            accounts_info: dict[str, Any] = {}
            for acc_id, acc in self.server.grid_config.accounts.items():
                accounts_info[acc_id] = {
                    "kind": acc.kind,
                    "family": acc.family,
                    "enabled": acc.enabled,
                    "cooldown": self.server.state_db.get_active_cooldown(f"account:{acc_id}"),
                    "daily_spend": self.server.state_db.get_daily_spend_summary(acc_id),
                    "daily_budget": acc.daily_budget,
                }
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "accounts": accounts_info,
                    "routes": [
                        {
                            "route_id": r.route_id,
                            "family": r.family,
                            "tier": r.tier.value,
                            "usable": r.usable,
                            "cooldown": self.server.state_db.get_active_cooldown(f"route:{r.route_id}"),
                        }
                        for r in routes
                    ],
                },
            )
            return

        if parts == ["v1", "decisions"]:
            records = self.server.state_db.list_decision_records(limit=50)
            self._send_json(HTTPStatus.OK, {"ok": True, "decisions": records})
            return

        if len(parts) == 3 and parts[0] == "v1" and parts[1] == "plans":
            plan = self.server.control.load_plan(parts[2])
            if not plan:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"plan_not_found:{parts[2]}"})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "plan": plan})
            return

        if parts == ["v1", "playbooks"]:
            pbs = list_playbooks()
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "playbooks": [
                        {
                            "id": p.playbook_id,
                            "title": p.title,
                            "description": p.description,
                            "default_workspace_driver": p.default_workspace_driver,
                        }
                        for p in pbs
                    ],
                },
            )
            return

        if parts == ["v1", "tasks"]:
            self._send_json(HTTPStatus.OK, self.server.control.recent_tasks())
            return

        if len(parts) == 3 and parts[0] == "v1" and parts[1] == "tasks":
            from ..workflow.runtime import inspect_worker, timings
            task = inspect_worker(self.server.state_db, parts[2])
            if task:
                events = self.server.state_db.list_events(parts[2])
                task["timings"] = timings(task, events)
            if not task:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "task_not_found"})
                return
            deliverables, warnings = self.server.control.read_deliverables(task)
            blocker = self.server.control.build_blocker_summary(parts[2], task["status"], events)
            self._send_json(HTTPStatus.OK, {"ok": True, "task": task, "deliverables": deliverables,
                                           "warnings": warnings, "blocker": blocker})
            return

        if len(parts) == 4 and parts[0] == "v1" and parts[1] == "tasks" and parts[3] == "events":
            task_id = parts[2]
            events = self.server.state_db.list_events(task_id)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            for ev in events:
                frame = f"id: {ev['seq']}\nevent: {ev['event_type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                self.wfile.write(frame.encode("utf-8"))
            self.wfile.flush()
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        if not self._authenticate():
            return
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.strip("/").split("/") if p]

        try:
            body = self._read_json_body()
        except json.JSONDecodeError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_json"})
            return

        if parts == ["v1", "plans"]:
            goal = str(body.get("goal", "")).strip()
            workspace_path = str(body.get("workspace_path", "")).strip()
            if not goal or not workspace_path:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "goal and workspace_path required"})
                return
            opts = workflow_options(body)
            res = self.server.control.plan_task(
                goal=goal,
                workspace_path=workspace_path,
                playbook_id=workflow_template(opts, body),
                design_context=body.get("design_context"),
                strategy_override=body.get("strategy"),
                pinned_routes=body.get("pinned_routes"),
                check_command=body.get("check_command"),
                workflow=opts,
                host_mode_hint=body.get("host_mode_hint"),
                host_profile_hint=body.get("host_profile_hint"),
                council_policy_override=body.get("council_policy"),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if len(parts) == 4 and parts[0] == "v1" and parts[1] == "plans" and parts[3] == "recompute":
            res = self.server.control.recompute_plan(
                parts[2],
                workflow_mode=body.get("workflow_mode"),
                parallel=bool(body.get("parallel", False)),
                custom_stages=body.get("custom_stages"),
                workflow_title=body.get("workflow_title"),
                goal=body.get("goal"),
                strategy_override=body.get("strategy"),
                pinned_routes=body.get("pinned_routes"),
                host_profile_hint=body.get("host_profile_hint"),
            )
            status_code = HTTPStatus.OK if res.get("ok") else HTTPStatus.CONFLICT
            self._send_json(status_code, res)
            return

        if len(parts) == 4 and parts[0] == "v1" and parts[1] == "plans" and parts[3] == "execute":
            exec_args = {**body, "plan_id": parts[2]}
            try:
                res = self.server.mcp_bridge._call_tool("hgrid_ui_execute_plan", exec_args)
            except ValueError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
                return
            status_code = HTTPStatus.OK if res.get("ok", True) and "error" not in res else HTTPStatus.CONFLICT
            self._send_json(status_code, res)
            return

        if parts == ["v1", "decisions", "replay"]:
            target = body.get("record_id") or body.get("record")
            if not target:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "record_id or record required"})
                return
            res = self.server.control.replay_decision(target)
            self._send_json(HTTPStatus.OK if res.get("ok") else HTTPStatus.NOT_FOUND, res)
            return

        if parts == ["v1", "tasks"]:
            goal = str(body.get("goal", "")).strip()
            workspace_path = str(body.get("workspace_path", "")).strip()
            if not goal or not workspace_path:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "goal and workspace_path required"})
                return
            result = self.server.engine.run_task(
                goal=goal,
                workspace_path=workspace_path,
                playbook_id=str(body.get("playbook_id", "code_strict")),
                design_context=body.get("design_context"),
                task_tags=tuple(body.get("task_tags", ())),
                strategy_override=body.get("strategy"),
                check_command=body.get("check_command"),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "result": result})
            return

        if len(parts) == 4 and parts[0] == "v1" and parts[1] == "tasks" and parts[3] == "apply":
            res = self.server.engine.apply_task(parts[2])
            self._send_json(HTTPStatus.OK, {"ok": True, "result": res})
            return

        if len(parts) == 4 and parts[0] == "v1" and parts[1] == "tasks" and parts[3] == "rollback":
            res = self.server.engine.rollback_task(parts[2])
            self._send_json(HTTPStatus.OK, {"ok": True, "result": res})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})


def create_daemon_server(
    config: GridConfig,
    state_db: StateDB,
    *,
    engine: WorkflowEngine | None = None,
    host: str | None = None,
    port: int | None = None,
) -> tuple[HarnessGridHTTPServer, str]:
    token = ensure_daemon_token(state_db.state_dir)
    eng = engine or WorkflowEngine(config, state_db)
    bind_host = host if host is not None else config.server.host
    bind_port = port if port is not None else config.server.port
    srv = HarnessGridHTTPServer((bind_host, bind_port), config, state_db, eng, token)
    return srv, token
