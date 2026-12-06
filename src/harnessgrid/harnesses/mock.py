"""Deterministic fault-injection MockHarnessAdapter for `hgrid demo` and regression tests."""

from __future__ import annotations

from typing import Any, Callable

from .base import HarnessAdapter, HarnessRequest, HarnessResponse


class MockHarnessAdapter(HarnessAdapter):
    """Scriptable adapter that simulates 429 failovers, buggy-then-repaired edits, and violations."""

    harness_name = "mock"

    def __init__(
        self,
        handler: Callable[[HarnessRequest, int], HarnessResponse] | None = None,
        *,
        models: tuple[str, ...] = ("mock-flagship", "mock-fast"),
    ) -> None:
        self._handler = handler
        self._models = models
        self.calls: list[HarnessRequest] = []

    def probe_local(self) -> dict[str, Any]:
        return {
            "harness": self.harness_name,
            "installed": True,
            "binary": "builtin://mock",
            "models": list(self._models),
        }

    def invoke(self, request: HarnessRequest) -> HarnessResponse:
        attempt_idx = len(self.calls) + 1
        self.calls.append(request)
        if self._handler is not None:
            return self._handler(request, attempt_idx)
        return HarnessResponse(
            exit_code=0,
            stdout=f"MOCK_OK stage={request.stage_id} model={request.route.model}",
            stderr="",
            requested_model=request.route.model,
            observed_model=request.route.model,
            evidence_level="observed_metadata",
            input_tokens=100,
            output_tokens=50,
            actual_cost=0.01,
            duration_ms=5,
        )
