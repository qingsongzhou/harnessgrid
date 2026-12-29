"""M4 integration tests: Local Daemon HTTP+SSE CSRF/Bearer auth (AC-08), stdio MCP server (AC-09),
hgrid connect install/backup/uninstall, and 60-second zero-key hgrid demo.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest

try:
    from _env import IsolatedEnvTestCase
except ImportError:
    from tests._env import IsolatedEnvTestCase
import urllib.error
import urllib.request
from pathlib import Path

from harnessgrid.config import GridConfig, RoutingConfig
from harnessgrid.connect import connect_local_hosts
from harnessgrid.contracts import CostMode, HarnessRequest, HarnessResponse, ModelTier, RouteSpec
from harnessgrid.demo import run_zero_key_demo
from harnessgrid.harnesses.mock import MockHarnessAdapter
from harnessgrid.mcp_server import HarnessGridMCPServer
from harnessgrid.router.state_db import StateDB
from harnessgrid.server.app import create_daemon_server
from harnessgrid.workflow.engine import WorkflowEngine


class TestM4DaemonMCPConnectDemo(IsolatedEnvTestCase):
    def test_daemon_http_sse_enforces_bearer_token_and_origin_csrf(self) -> None:
        """AC-08: Reject missing token (401) and cross-origin browser requests (403); stream SSE events."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            notes = root / "notes"
            notes.mkdir()
            db = StateDB(root / "state")
            db.upsert_route(
                RouteSpec(
                    node="local",
                    harness="mock",
                    account_id="gemini_sub",
                    family="gemini",
                    model="gemini-4-neon",
                    tier=ModelTier.BALANCED,
                    capabilities=("reasoning", "fast_edit", "verification"),
                    cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                )
            )
            cfg = GridConfig(routing=RoutingConfig(mode="auto"))

            def handler(req: HarnessRequest, _attempt: int) -> HarnessResponse:
                if req.stage_id == "draft":
                    (req.cwd / "summary.md").write_text("# Weekly Summary\n", encoding="utf-8")
                return HarnessResponse(exit_code=0, stdout="VERDICT:PASS", stderr="", requested_model=req.route.model)

            engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(handler)})
            srv, token = create_daemon_server(cfg, db, engine=engine, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()

            try:
                base = f"http://127.0.0.1:{port}"

                # 1. Missing Bearer token -> 401
                with self.assertRaises(urllib.error.HTTPError) as ctx_401:
                    urllib.request.urlopen(f"{base}/v1/health", timeout=3)
                self.assertEqual(ctx_401.exception.code, 401)
                ctx_401.exception.close()

                # 2. Malicious Origin header -> 403 even with valid Bearer token
                req_evil = urllib.request.Request(
                    f"{base}/v1/health",
                    headers={"Authorization": f"Bearer {token}", "Origin": "https://evil.example"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_403:
                    urllib.request.urlopen(req_evil, timeout=3)
                self.assertEqual(ctx_403.exception.code, 403)
                ctx_403.exception.close()

                inventory = db.list_routes()
                req = urllib.request.Request(f"{base}/v1/usage", headers={"Authorization": f"Bearer {token}"})
                with urllib.request.urlopen(req, timeout=3) as resp:
                    self.assertIsInstance(json.load(resp)["subscription_usage"], list)
                self.assertEqual(inventory, db.list_routes())

                # 3. Valid authorized POST /v1/tasks -> ready_to_apply
                post_req = urllib.request.Request(
                    f"{base}/v1/tasks",
                    data=json.dumps(
                        {
                            "goal": "Write weekly summary",
                            "workspace_path": str(notes),
                            "playbook_id": "research_ops",
                        }
                    ).encode("utf-8"),
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(post_req, timeout=5) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["ok"])
                task_id = body["result"]["task_id"]
                self.assertEqual(body["result"]["status"], "ready_to_apply")

                for suffix in ("", "/" + task_id):
                    req = urllib.request.Request(f"{base}/v1/tasks{suffix}", headers={"Authorization": f"Bearer {token}"})
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        current = json.load(resp)
                    if suffix:
                        self.assertIsNone(current["blocker"])
                        self.assertEqual(current["warnings"], [])
                    else:
                        self.assertEqual(current["tasks"][0]["task_id"], task_id)
                        self.assertNotIn("goal", current["tasks"][0])

                # 4. SSE event stream emits valid event.v1 frames
                sse_req = urllib.request.Request(
                    f"{base}/v1/tasks/{task_id}/events",
                    headers={"Authorization": f"Bearer {token}"},
                )
                with urllib.request.urlopen(sse_req, timeout=5) as resp:
                    self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
                    sse_text = resp.read().decode("utf-8")
                self.assertIn("event: task_ready_to_apply", sse_text)
                self.assertIn("user_message", sse_text)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_mcp_server_run_with_frozen_design_apply_and_rollback(self) -> None:
        """AC-09: MCP initialize, tools/list, hgrid_run with frozen design_context, apply & rollback."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "doc_work"
            folder.mkdir()
            db = StateDB(root / "state")
            db.upsert_route(
                RouteSpec(
                    node="local",
                    harness="mock",
                    account_id="gemini_sub",
                    family="gemini",
                    model="gemini-4-neon",
                    tier=ModelTier.BALANCED,
                    capabilities=("reasoning", "fast_edit", "verification"),
                    cost_mode=CostMode.SUBSCRIPTION_QUOTA,
                )
            )
            cfg = GridConfig(routing=RoutingConfig(mode="auto"))

            def handler(req: HarnessRequest, _attempt: int) -> HarnessResponse:
                if req.stage_id == "draft":
                    (req.cwd / "result.md").write_text("MCP drafted content\n", encoding="utf-8")
                return HarnessResponse(exit_code=0, stdout="VERDICT:PASS", stderr="", requested_model=req.route.model)

            engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(handler)})
            mcp = HarnessGridMCPServer(cfg, db, engine=engine)

            init_resp = mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "harnessgrid")

            list_resp = mcp.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tool_names = [t["name"] for t in list_resp["result"]["tools"]]
            self.assertIn("hgrid_run", tool_names)
            self.assertIn("hgrid_rollback", tool_names)

            run_resp = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "hgrid_run",
                        "arguments": {
                            "goal": "Draft MCP memo",
                            "workspace_path": str(folder),
                            "playbook": "research_ops",
                            "design_context": "Approved outline from host Antigravity chat",
                        },
                    },
                }
            )
            self.assertFalse(run_resp["result"]["isError"])
            run_data = json.loads(run_resp["result"]["content"][0]["text"])
            self.assertEqual(run_data["status"], "ready_to_apply")
            task_id = run_data["task_id"]

            # Apply & Rollback via MCP
            mcp.handle_message(
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "hgrid_apply", "arguments": {"task_id": task_id}}}
            )
            self.assertTrue((folder / "result.md").exists())
            mcp.handle_message(
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "hgrid_rollback", "arguments": {"task_id": task_id}}}
            )
            self.assertFalse((folder / "result.md").exists())

    def test_connect_dry_run_install_backup_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_home:
            home = Path(tmp_home)
            (home / ".claude").mkdir()
            existing_skill_dir = home / ".agents" / "skills" / "harnessgrid"
            existing_skill_dir.mkdir(parents=True)
            (existing_skill_dir / "SKILL.md").write_text("user custom skill", encoding="utf-8")

            dry = connect_local_hosts(home_dir=home, dry_run=True)
            self.assertTrue(dry["ok"])
            self.assertEqual((existing_skill_dir / "SKILL.md").read_text(encoding="utf-8"), "user custom skill")

            installed = connect_local_hosts(home_dir=home, dry_run=False)
            self.assertTrue(installed["ok"])
            guides = existing_skill_dir / "references"
            for name in ("routing.md", "execution.md", "monitoring.md"):
                self.assertTrue((guides / name).is_file())
            self.assertTrue(connect_local_hosts(home_dir=home)["ok"])
            routing = guides / "routing.md"
            original = routing.read_bytes()
            routing.write_text("local edits")
            with self.assertRaises(FileExistsError):
                connect_local_hosts(home_dir=home, uninstall=True)
            self.assertEqual(routing.read_text(), "local edits")
            routing.write_bytes(original)
            self.assertIn("HarnessGrid Skill", (existing_skill_dir / "SKILL.md").read_text(encoding="utf-8"))
            self.assertTrue((home / ".claude" / "skills" / "harnessgrid" / "SKILL.md").is_file())
            # Existing custom SKILL.md was backed up before overwrite
            self.assertTrue(any(existing_skill_dir.glob("SKILL.md.bak-*")))

            removed = connect_local_hosts(home_dir=home, uninstall=True)
            self.assertTrue(removed["ok"])
            self.assertEqual((existing_skill_dir / "SKILL.md").read_text(), "user custom skill")
            self.assertFalse((home / ".claude" / "skills" / "harnessgrid").exists())

    def test_zero_key_demo_direct_and_cli(self) -> None:
        res = run_zero_key_demo()
        self.assertTrue(res["ok"])
        self.assertEqual(res["deliverables"]["verification"]["verdict"], "PASS")
        verification = res["deliverables"]["verification"]
        self.assertEqual(len(verification["failovers"]), 2)
        self.assertNotEqual(verification["routes_used"][-1]["family"], verification["routes_used"][-2]["family"])
        self.assertTrue(res["rollback_verified"])
        self.assertEqual(run_zero_key_demo(council=True)["valid_reviews"], 2)

        repo_root = Path(__file__).resolve().parents[1]
        proc = subprocess.run(
            [sys.executable, "-m", "harnessgrid", "demo", "--json"],
            env={"PYTHONPATH": str(repo_root / "src")},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])


if __name__ == "__main__":
    unittest.main()
