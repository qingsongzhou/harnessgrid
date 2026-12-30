"""OpenAI Codex CLI adapter with optional isolated CODEX_HOME and honest model receipt."""

from __future__ import annotations

import json
import shutil
from typing import Any

from ..router.discovery import discover_live_models
from .base import HarnessAdapter, HarnessRequest, HarnessResponse, build_clean_subprocess_env, run_subprocess_isolated


class CodexAdapter(HarnessAdapter):
    harness_name = "codex"

    def __init__(self, binary: str = "codex") -> None:
        self.binary = binary

    def probe_local(self) -> dict[str, Any]:
        located = shutil.which(self.binary)
        return {
            "harness": self.harness_name,
            "installed": bool(located),
            "binary": located,
            "models": discover_live_models(self.harness_name)["models"] if located else [],
        }

    def invoke(self, request: HarnessRequest) -> HarnessResponse:
        sandbox_flag = "workspace-write" if request.write_mode == "sandbox_write" else "read-only"
        from ..workflow.council_taxonomy import brief_comparison
        use_brief = brief_comparison(request.council_goal) if request.brief_council is None else request.brief_council

        argv = [
            self.binary,
            "exec",
            # Council invocations must not persist a reusable conversation for a later seat.
            *(["--ephemeral"] if request.stage_id in {"analyst_a", "analyst_b", "analyst_c", "decision"} else []),
            "-c",
            "mcp_servers={}",
            "-c",
            'approval_policy="never"',
            *(["-c", 'web_search="disabled"'] if use_brief else []),
            "--skip-git-repo-check",
            "--model",
            request.route.model,
            "--sandbox",
            sandbox_flag,
            "--json",
            "-",  # Full council reports can exceed the operating system's argv limit.
        ]
        env = build_clean_subprocess_env(request.extra_env)
        rc, stdout, stderr, duration_ms, _ = run_subprocess_isolated(
            argv,
            cwd=request.cwd,
            env=env,
            timeout_seconds=request.timeout_seconds,
            stdin_text=request.prompt,
        )

        observed_model: str | None = None
        evidence = "cli_accepted"
        final_messages: list[str] = []
        failed = False
        for line in stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
                if not isinstance(ev, dict):
                    continue
                if ev.get("type") == "turn.failed":
                    failed = True
                    stderr = stderr or str(ev.get("error") or "turn_failed")
                if ev.get("model"):
                    observed_model = str(ev["model"])
                    evidence = "observed_metadata"
                item = ev.get("item")
                if (
                    ev.get("type") == "item.completed"
                    and isinstance(item, dict)
                    and item.get("type") == "agent_message"
                    and isinstance(item.get("text"), str)
                    and item["text"].strip()
                    and str(item.get("phase") or "").strip().lower() in {"", "final_answer"}
                ):
                    final_messages.append(item["text"].strip())
            except json.JSONDecodeError:
                continue

        clean_stdout = final_messages[-1] if final_messages else ""
        if failed and not rc:
            rc, clean_stdout = 1, ""
        if not rc and not clean_stdout:
            rc, stderr = 65, "missing_final_message"
        if not clean_stdout and rc:
            stderr = stderr or stdout

        return HarnessResponse(
            exit_code=rc,
            stdout=clean_stdout,
            stderr=stderr,
            requested_model=request.route.model,
            observed_model=observed_model,
            evidence_level=evidence,
            duration_ms=duration_ms,
        )
