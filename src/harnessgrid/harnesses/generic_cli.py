"""Generic command-template adapter for Antigravity (agy), Grok, DSH, OpenCode, or ACP CLIs."""

from __future__ import annotations

import shutil
from typing import Any, Sequence

from .base import HarnessAdapter, HarnessRequest, HarnessResponse, build_clean_subprocess_env, run_subprocess_isolated


class GenericCLIAdapter(HarnessAdapter):
    def __init__(
        self,
        harness_name: str,
        command_template: Sequence[str],
        *,
        default_models: Sequence[str] = ("default",),
        supports_model_selection: bool | None = None,
    ) -> None:
        self.harness_name = harness_name
        self.command_template = tuple(command_template)
        self.default_models = tuple(default_models)
        self.supports_model_selection = (
            any("{model}" in part for part in self.command_template)
            if supports_model_selection is None
            else bool(supports_model_selection)
        )

    def probe_local(self) -> dict[str, Any]:
        exe = self.command_template[0] if self.command_template else ""
        located = shutil.which(exe) if exe else None
        return {
            "harness": self.harness_name,
            "installed": bool(located),
            "binary": located,
            "models": list(self.default_models) if located else [],
            "supports_model_selection": self.supports_model_selection,
        }

    def invoke(self, request: HarnessRequest) -> HarnessResponse:
        mapping = {
            "model": request.route.model,
            "prompt": request.prompt,
            "cwd": str(request.cwd),
            "write_mode": request.write_mode,
        }
        argv = [part.format(**mapping) for part in self.command_template]
        # Grant non-interactive write permission in isolated sandbox_write stages for agy
        if self.harness_name == "antigravity" and request.write_mode == "sandbox_write":
            if "--dangerously-skip-permissions" not in argv:
                argv.insert(1, "--dangerously-skip-permissions")
        env = build_clean_subprocess_env(request.extra_env)
        rc, stdout, stderr, duration_ms, _ = run_subprocess_isolated(
            argv,
            cwd=request.cwd,
            env=env,
            timeout_seconds=request.timeout_seconds,
        )
        return HarnessResponse(
            exit_code=rc,
            stdout=stdout,
            stderr=stderr,
            requested_model=request.route.model,
            observed_model=None,
            evidence_level="cli_accepted" if self.supports_model_selection else "profile_default",
            duration_ms=duration_ms,
        )
