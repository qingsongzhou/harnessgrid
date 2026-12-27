"""Conversation preferences are presentation hints, never execution consent."""

import json
import os
import re
from collections.abc import Mapping

from .security import atomic_write_json, sha256_json


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _thread(meta):
    for key in ("threadId", "thread_id", "conversationId", "conversation_id",
                "openai/threadId", "openai/conversationId"):
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _mobile(info):
    return info.get("isMobile") is True or any(
        re.search(r"(?:^|[^a-z])(mobile|android|ios|iphone|ipad)(?:[^a-z]|$)", str(info.get(k, "")), re.I)
        for k in ("name", "platform", "deviceType", "os")
    )


class Interaction:
    def __init__(self, state_dir):
        self.directory = state_dir / "interaction"
        self.thread = os.getenv("HGRID_CONVERSATION_ID") or os.getenv("CODEX_THREAD_ID")
        self.mobile = False
        self.supported = True
        self.connection_mode = None

    def initialize(self, params, ui):
        info = _mapping(params.get("clientInfo"))
        meta = _mapping(params.get("_meta"))
        self.thread = _thread(meta) or _thread(info) or self.thread
        self.mobile = _mobile(info) or _mobile(meta) or info.get("cardVisible") is False
        self.supported = info.get("uiSupported") is not False and meta.get("uiSupported") is not False
        self.resolve(params, ui)

    def resolve(self, params, ui, change=None):
        meta = _mapping(params.get("_meta"))
        thread = _thread(meta) or self.thread
        path = self.directory / (sha256_json(thread) + ".json") if thread else None
        available = ui and self.supported and meta.get("uiSupported") is not False
        error = None
        if change is not None:
            if set(change) - {"action", "mode"} or ("mode" in change and change["mode"] not in ("chat", "plugin")):
                return {"ok": False, "error": "invalid_mode", "user_message": "模式切换只能指定 chat 或 plugin。"}
            if change.get("mode") == "plugin" and not available:
                error = "ui_unavailable"
        try:
            saved = json.loads(path.read_text())["mode"] if path else self.connection_mode
            if saved not in (None, "chat", "plugin"):
                raise ValueError("unknown interaction")
        except FileNotFoundError:
            saved = None
        except (OSError, ValueError, TypeError, KeyError):
            saved = None
            error = "preference_unreadable"
        mode = "chat" if error else saved or "plugin"
        if not available:
            mode = "chat"
        elif change and "mode" in change:
            mode = change["mode"]
        elif meta.get("cardVisible") is False or (not saved and (self.mobile or _mobile(meta))):
            mode = "chat"
        if mode != saved and (mode == "chat" or (change and "mode" in change)):
            if path:
                try:
                    atomic_write_json(path, {"mode": mode})
                    error = error if error == "ui_unavailable" else None
                except OSError:
                    error = "preference_write_failed"
                    mode = "chat"
            else:
                self.connection_mode = mode
        scope = "当前会话" if thread else "当前连接"
        message = scope + ("使用文字交互，可说「切回插件模式」。" if mode == "chat" else "使用插件卡片，可说「改用文字」。")
        if error == "ui_unavailable":
            message = "客户端未提供卡片能力，继续使用文字。请在支持卡片的客户端切回插件模式。"
        elif error:
            message = "无法读写会话偏好，本次使用文字，请检查状态目录权限。"
        return {"ok": not error, "interaction": mode, "scope": "conversation" if thread else "connection",
                "user_message": message, **({"error": error} if error else {})}
