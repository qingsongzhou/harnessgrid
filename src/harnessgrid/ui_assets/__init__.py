"""Packaged single-file MCP App UI assets (zero Node.js runtime dependency)."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

LEGACY_APP_HTML_URI = "ui://harnessgrid/app.html"
_digest = sha256(Path(__file__).with_name("app.html").read_bytes()).hexdigest()[:16]
APP_HTML_URI = f"ui://harnessgrid/{_digest}/app.html"
APP_HTML_MIME = "text/html;profile=mcp-app"


def load_app_html() -> str:
    path = Path(__file__).resolve().parent / "app.html"
    return path.read_text(encoding="utf-8")
