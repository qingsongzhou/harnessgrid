"""Serve the real council card against a local, mock-only MCP session. No credentials."""
import json
import tempfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import runpy
import sys

if sys.version_info < (3, 11):
    runpy.run_path(str(Path(__file__).with_name("require_python.py")), {"entry_script": __file__})

from harnessgrid.config import GridConfig, RoutingConfig
from harnessgrid.contracts import CostMode, HarnessResponse, ModelTier, RouteSpec
from harnessgrid.harnesses.mock import MockHarnessAdapter
from harnessgrid.mcp_server import HarnessGridMCPServer
from harnessgrid.router.state_db import StateDB
from harnessgrid.ui_assets import load_app_html
from harnessgrid.workflow.engine import WorkflowEngine

PAGE = """<!doctype html><html lang="en"><meta charset="utf-8">
<title>HarnessGrid · Offline preview</title>
<style>body{margin:2rem auto;max-width:850px;font:16px system-ui;padding:0 15px;color:#172739}
iframe{width:100%;border:none;height:960px}small{color:#456}</style>
<h2>HarnessGrid · Offline preview</h2>
<p>Simulated models · No API calls · No changes to your projects</p>
<small>Seat A starts with Primary. Standby and Rescue are already selected in order.
Seat C returns an empty review. Restart this script for another run.</small>
<iframe title="HarnessGrid" src="/card"></iframe>
<script>
const frame=document.querySelector("iframe");
window.onmessage=async e=>{
  if(e.source!==frame.contentWindow || e.origin!==location.origin)return;
  const {id,method,params}=e.data;
  const send=msg=>e.source.postMessage({jsonrpc:"2.0",...msg},location.origin);
  if(method==="ui/initialize")send({id,result:{hostContext:{theme:"light"}}});
  if(method==="ui/notifications/size-changed")frame.style.height=Math.max(640,params.height+30)+"px";
  if(method==="tools/call"){
    const response=await fetch("/tool",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify(params)});
    const data=await response.json();
    if(params.name==="hgrid_ui_open_console"){
      send({method:"ui/notifications/tool-result",params:{structuredContent:data}});
    }
    send({id,result:{structuredContent:data,isError:data.ok===false}});
  }
};
</script></html>"""


def invoke(req, _attempt):
    model = req.route.model
    print(req.stage_id, model, flush=True)
    limited = model in ("Primary", "Standby")
    output = {
        "analyst_a": "Early adopters want an offline trial.",
        "analyst_b": "Verify the installed wheel and audit release history.",
        "analyst_c": " ",
        "decision": ("OUTCOME: SYNTHESIZE\n关键依据：Seat A 建议离线试用，Seat B 要求验证安装包和发布历史。"
                     "\n未采纳理由：安装尚未验证，暂缓公开发布。\n残余风险：缺少体验反馈。"
                     "\n改变结论的条件：安装和历史核验通过。\n下一步：先试用离线版本并核验安装包。"),
    }[req.stage_id]
    return HarnessResponse(exit_code=int(limited), requested_model=model,
                           stdout="" if limited else output, stderr="429 rate limit" if limited else "")


def serve(root):
    db = StateDB(root / "state")
    cfg = GridConfig(routing=RoutingConfig(auto_discover_harnesses=False))
    routes = {}
    for name in ("Primary", "Standby", "Rescue", "Engineering", "Experience", "Decision"):
        route = RouteSpec(node="local", harness="mock", account_id=name.lower(), family=name.lower(), model=name,
                          tier=ModelTier.FLAGSHIP, capabilities=("reasoning", "architecture"),
                          cost_mode=CostMode.SUBSCRIPTION_QUOTA)
        db.upsert_route(route)
        routes[name] = route.route_id
    engine = WorkflowEngine(cfg, db, adapters={"mock": MockHarnessAdapter(invoke)})
    server = HarnessGridMCPServer(cfg, db, engine=engine, ui_enabled=True, config_path=root / "config.toml")
    workspace = root / "sample"
    workspace.mkdir()
    plan = server._call_tool("hgrid_plan", {
        "goal": "Review open source release readiness", "workspace_path": str(workspace),
        "fallback_routes": {"analyst_a": [routes["Standby"], routes["Rescue"]],
                            "analyst_b": [], "analyst_c": [], "decision": []},
        "playbook": "council_decision", "pinned_routes": {
            "analyst_a": routes["Primary"], "analyst_b": routes["Engineering"],
            "analyst_c": routes["Experience"], "decision": routes["Decision"]}})
    receipt = {}

    class Preview(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, body, mime):
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'self'")
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self):
            if self.headers.get("Host") != address or self.path not in ("/", "/card"):
                return self.send_error(404)
            self.reply(PAGE if self.path == "/" else load_app_html(), "text/html")

        def do_POST(self):
            if (self.headers.get("Host") != address or self.headers.get("Origin") != "http://" + address
                    or self.path != "/tool" or self.headers.get("Content-Type") != "application/json"):
                return self.send_error(403)
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size < 65536:
                return self.send_error(400)
            msg = json.loads(self.rfile.read(size))
            name, args = msg["name"], msg["arguments"]
            result = {"ok": False, "error": "Preview only"}
            if name == "hgrid_ui_open_console":
                result = plan
            elif name == "hgrid_ui_execute_plan" and args.get("plan_id") == plan["plan_id"]:
                result = server._call_tool(name, {k: args[k] for k in
                                           ("plan_id", "pinned_routes", "fallback_routes") if k in args})
                if result.get("task_id"):
                    receipt.update(result)
            elif (name in ("hgrid_ui_poll_events", "hgrid_ui_read_artifact")
                  and receipt and args.get("task_id") == receipt["task_id"]):
                result = server._call_tool(name, args)
            self.reply(json.dumps(result), "application/json")

    with HTTPServer(("127.0.0.1", 0), Preview) as http:
        address = "127.0.0.1:%d" % http.server_port
        print("http://" + address + "/", flush=True)
        try:
            http.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        serve(Path(tmp))
