"""Loopback-only browser transport for the settings UI."""

import json
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from ..control import ControlService
from ..ui_assets import load_app_html


def create_console_server(control: ControlService, port: int, *, token: str | None = None) -> tuple[ThreadingHTTPServer, str, str]:
    auth_token = token or secrets.token_urlsafe(24)

    class ConsoleHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return None

        def respond(self, content_type: str, body: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'; connect-src 'self'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            if self.headers.get("Host") != authority or parsed.path != "/":
                self.send_error(404)
                return
            supplied = (parse_qs(parsed.query).get("token") or [""])[0]
            if not secrets.compare_digest(supplied, auth_token):
                self.send_error(403)
                return
            html = load_app_html().replace(
                "<html ",
                f'<html data-standalone="true" data-console-token="{auth_token}" ',
                1,
            )
            self.respond("text/html", html.encode())

        def do_POST(self) -> None:
            supplied = self.headers.get("X-HGrid-Token") or ""
            if (
                self.headers.get("Host") != authority
                or self.headers.get("Origin") != origin
                or self.headers.get_content_type() != "application/json"
                or not secrets.compare_digest(supplied, auth_token)
            ):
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

    server = ThreadingHTTPServer(("127.0.0.1", port), ConsoleHandler)
    authority = f"127.0.0.1:{server.server_port}"
    origin = f"http://{authority}"
    return server, origin, auth_token


def serve_console(control: ControlService, port: int) -> None:
    server, origin, auth_token = create_console_server(control, port)
    with server:
        print(f"HarnessGrid Console {origin}/?token={auth_token}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
