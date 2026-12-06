"""OpenAI Codex CLI adapter with optional isolated CODEX_HOME and honest model receipt."""

from __future__ import annotations

import json
import shutil
from typing import Any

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
            "models": ["gpt-6.2-sol", "gpt-6.2-astra", "gpt-5.6-luna"] if located else [],
        }

    def invoke(self, request: HarnessRequest) -> HarnessResponse:
        sandbox_flag = "workspace-write" if request.write_mode == "sandbox_write" else "read-only"
        argv = [
            self.binary,
            "exec",
            "--model",
            request.route.model,
            "--sandbox",
            sandbox_flag,
            "--json",
            request.prompt,
        ]
        env = build_clean_subprocess_env(request.extra_env)
        rc, stdout, stderr, duration_ms, _ = run_subprocess_isolated(
            argv,
            cwd=request.cwd,
            env=env,
            timeout_seconds=request.timeout_seconds,
        )

        observed_model: str | None = None
        evidence = "cli_accepted"
        for line in stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
                if isinstance(ev, dict) and ev.get("model"):
                    observed_model = str(ev["model"])
                    evidence = "observed_metadata"
            except json.JSONDecodeError:
                continue

        return HarnessResponse(
            exit_code=rc,
            stdout=stdout,
            stderr=stderr,
            requested_model=request.route.model,
            observed_model=observed_model,
            evidence_level=evidence,
            duration_ms=duration_ms,
        )
