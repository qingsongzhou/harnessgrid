"""Loopback-only browser transport for the settings UI."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ..control import ControlService
from ..ui_assets import load_app_html


def serve_console(control: ControlService, port: int) -> None:
    class ConsoleHandler(BaseHTTPRequestHandler):
        def respond(self, content_type: str, body: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'; connect-src 'self'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.headers.get("Host") != authority or self.path != "/":
                self.send_error(404)
                return
            html = load_app_html().replace("<html ", '<html data-standalone="true" ', 1)
            self.respond("text/html", html.encode())

        def do_POST(self) -> None:
            if (self.headers.get("Host") != authority or self.headers.get("Origin") != origin
                    or self.headers.get_content_type() != "application/json"):
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 1048576:
                    raise ValueError
                args = json.loads(self.rfile.read(size))
                if not isinstance(args, dict):
                    raise ValueError
                match self.path:
                    case "/hgrid_ui_open_console":
                        result = control.get_console_snapshot(tab=args.get("tab"))
                    case "/hgrid_ui_sync_models":
                        result = control.sync_channel_models(account_id=args["account_id"])
                    case "/hgrid_ui_patch_config":
                        result = control.patch_config(expected_etag=args["expected_etag"], patch=args["patch"])
                    case "/hgrid_ui_run_smoke":
                        result = control.run_smoke(scope="subscription_only", route_ids=None, allow_metered_cost=False)
                    case _:
                        self.send_error(404)
                        return
            except (KeyError, TypeError, ValueError):
                self.send_error(400)
                return
            self.respond("application/json", json.dumps(result).encode())

    with ThreadingHTTPServer(("127.0.0.1", port), ConsoleHandler) as server:
        authority = f"127.0.0.1:{server.server_port}"
        origin = f"http://{authority}"
        print(f"HarnessGrid Console {origin}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
