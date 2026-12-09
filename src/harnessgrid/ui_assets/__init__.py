"""Packaged single-file MCP App UI assets (zero Node.js runtime dependency)."""

from __future__ import annotations

from pathlib import Path

APP_HTML_URI = "ui://harnessgrid/app.html"
APP_HTML_MIME = "text/html;profile=mcp-app"


def load_app_html() -> str:
    path = Path(__file__).resolve().parent / "app.html"
    return path.read_text(encoding="utf-8")
