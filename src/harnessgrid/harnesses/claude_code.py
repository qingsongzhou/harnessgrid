"""Claude Code CLI adapter with explicit ANTHROPIC_* environment isolation."""

from __future__ import annotations

import json
import shutil
from typing import Any

from .base import HarnessAdapter, HarnessRequest, HarnessResponse, build_clean_subprocess_env, run_subprocess_isolated


class ClaudeCodeAdapter(HarnessAdapter):
    harness_name = "claude-code"

    def __init__(self, binary: str = "claude") -> None:
        self.binary = binary

    def probe_local(self) -> dict[str, Any]:
        located = shutil.which(self.binary)
        return {
            "harness": self.harness_name,
            "installed": bool(located),
            "binary": located,
            "models": ["claude-sonnet-4-6"] if located else [],
        }

    def invoke(self, request: HarnessRequest) -> HarnessResponse:
        argv = [
            self.binary,
            "-p",
            request.prompt,
            "--model",
            request.route.model,
            "--output-format",
            "json",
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
        try:
            parsed = json.loads(stdout)
            if isinstance(parsed, dict) and parsed.get("model"):
                observed_model = str(parsed["model"])
                evidence = "observed_metadata"
        except json.JSONDecodeError:
            pass

        return HarnessResponse(
            exit_code=rc,
            stdout=stdout,
            stderr=stderr,
            requested_model=request.route.model,
            observed_model=observed_model,
            evidence_level=evidence,
            duration_ms=duration_ms,
        )
