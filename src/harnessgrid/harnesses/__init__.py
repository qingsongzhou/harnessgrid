"""Coding and assistant harness adapters (Codex, Claude Code, Generic CLI, ACP, Mock)."""

from .base import HarnessAdapter, HarnessRequest, HarnessResponse, build_clean_subprocess_env, run_subprocess_isolated
from .claude_code import ClaudeCodeAdapter
from .codex import CodexAdapter
from .generic_cli import GenericCLIAdapter
from .mock import MockHarnessAdapter


def default_adapter_registry() -> dict[str, HarnessAdapter]:
    return {
        "codex": CodexAdapter(),
        "claude-code": ClaudeCodeAdapter(),
        "antigravity": GenericCLIAdapter(
            "antigravity",
            ["agy", "--model", "{model}", "--disable-slash-commands", "-p", "{prompt}"],
            default_models=("gemini-4-carbon", "gemini-4-neon"),
        ),
        "dsh": GenericCLIAdapter(
            "dsh",
            ["dsh", "--profile", "headless", "--approval-policy", "never", "{prompt}"],
            default_models=("profile-default",),
            supports_model_selection=False,
        ),
        "grok": GenericCLIAdapter(
            "grok",
            ["grok", "--model", "{model}", "--no-subagents", "-p", "{prompt}"],
            default_models=("grok-4.7",),
        ),
        "mock": MockHarnessAdapter(),
    }


__all__ = [
    "ClaudeCodeAdapter",
    "CodexAdapter",
    "GenericCLIAdapter",
    "HarnessAdapter",
    "HarnessRequest",
    "HarnessResponse",
    "MockHarnessAdapter",
    "build_clean_subprocess_env",
    "default_adapter_registry",
    "run_subprocess_isolated",
]
