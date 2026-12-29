"""Three-bucket failure classifier: FAILOVER_ROUTE vs REPAIR_STAGE vs FAIL_CLOSED."""

from __future__ import annotations

import re

from ..contracts import ClassifiedFailure, FailureBucket

_RESET_AT_PATTERN = re.compile(
    r"(?:resets?_at|retry_after_iso|reset_time)[\"']?\s*[=:]\s*[\"']?(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))[\"']?",
    re.IGNORECASE,
)


def extract_reset_at(text: str) -> str | None:
    match = _RESET_AT_PATTERN.search(text)
    return match.group(1) if match else None


def classify_failure(
    *,
    exit_code: int,
    stdout: str = "",
    stderr: str = "",
    check_failed: bool = False,
    security_violation: str | None = None,
    deliverable_missing: bool = False,
    reviewer_rejected: bool = False,
    timed_out: bool = False,
) -> ClassifiedFailure:
    """Strictly separate route availability failures from quality/repair and safety halts."""
    if security_violation:
        return ClassifiedFailure(
            bucket=FailureBucket.FAIL_CLOSED,
            code=security_violation,
            reason=f"Security/invariant violation: {security_violation}",
            scope="route",
        )

    # Quality / verification failures NEVER trigger silent route failover!
    if check_failed:
        return ClassifiedFailure(
            bucket=FailureBucket.REPAIR_STAGE,
            code="acceptance_test_failed",
            reason="Deterministic workspace check/tests returned non-zero exit code",
            scope="route",
        )
    if deliverable_missing:
        return ClassifiedFailure(
            bucket=FailureBucket.REPAIR_STAGE,
            code="deliverable_missing",
            reason="Expected deliverable artifact was not produced",
            scope="route",
        )
    if reviewer_rejected:
        return ClassifiedFailure(
            bucket=FailureBucket.REPAIR_STAGE,
            code="reviewer_rejected",
            reason="Independent reviewer returned FAIL verdict",
            scope="route",
        )

    if exit_code == 65 and stderr in ("verifier_read_denied", "missing_verdict"):
        return ClassifiedFailure(bucket=FailureBucket.FAILOVER_ROUTE, code=stderr,
                                 reason="Verifier could not read files in headless mode"
                                 if stderr == "verifier_read_denied" else "Verifier returned no verdict",
                                 scope="route")
    if exit_code == 65 and stderr in ("empty_cli_output", "missing_final_message"):
        return ClassifiedFailure(bucket=FailureBucket.REPAIR_STAGE, code=stderr,
                                 reason="CLI returned no final answer", scope="route")
    combined = f"{stderr}\n{stdout}"
    lower = combined.lower()
    reset_at = extract_reset_at(combined)

    if timed_out:
        return ClassifiedFailure(
            bucket=FailureBucket.FAILOVER_ROUTE,
            code="network_timeout",
            reason="Harness execution timed out",
            scope="route",
            reset_at=reset_at,
        )

    # Account-level subscription / billing / auth exhaustion
    if any(k in lower for k in ("invalidsubscription", "subscription expired", "plan expired", "credits_required", "insufficient_quota", "insufficient balance")):
        return ClassifiedFailure(
            bucket=FailureBucket.FAILOVER_ROUTE,
            code="subscription_expired",
            reason="Account subscription expired or credits exhausted",
            scope="account",
            reset_at=reset_at,
        )

    if any(k in lower for k in ("401 unauthorized", "invalid_api_key", "authentication failed", "not logged in", "not authenticated", "auth_failed", "token expired")):
        return ClassifiedFailure(
            bucket=FailureBucket.FAILOVER_ROUTE,
            code="auth_invalid",
            reason="Authentication failed or login session expired",
            scope="account",
            reset_at=reset_at,
        )

    # A 429/RESOURCE_EXHAUSTED alone does not identify a billing window.
    usage_limit = "usage limit reached" in lower or "hit your usage limit" in lower
    model_limit = usage_limit and "switch to a different model" in lower
    if not model_limit and (usage_limit or any(k in lower for k in (
        "ai credits balance is too low", "quota_exhausted", "quota exhausted",
        "credits exhausted", "weekly limit reached", "out of ai credits",
    ))):
        return ClassifiedFailure(
            bucket=FailureBucket.FAILOVER_ROUTE, code="quota_exhausted",
            reason="Subscription quota window exhausted", scope="account", reset_at=reset_at,
        )
    if usage_limit or any(k in lower for k in ("429", "rate_limit", "rate limit", "resource_exhausted", "too many requests", "quota_exhausted")):
        # A provider suggesting a model switch still allows sibling routes on this account.
        return ClassifiedFailure(
            bucket=FailureBucket.FAILOVER_ROUTE,
            code="rate_limit_429",
            reason="Temporary upstream rate limit",
            scope="route" if model_limit else "pool",
            reset_at=reset_at,
        )

    # Transient upstream 5xx / network / missing CLI binary
    if any(k in lower for k in ("502 bad gateway", "503 service unavailable", "504 gateway timeout", "overloaded_error", "connection refused", "connection reset", "econnreset", "temporary failure in name resolution")):
        return ClassifiedFailure(
            bucket=FailureBucket.FAILOVER_ROUTE,
            code="provider_5xx",
            reason="Transient upstream provider or network outage",
            scope="route",
            reset_at=reset_at,
        )

    if any(
        k in lower
        for k in (
            "unknown model",
            "model not found",
            "model_not_found",
            "invalid model",
            "unsupported model",
            "couldn't set model",
            "model is not available",
            "no access to model",
            "not found for api version",
        )
    ):
        return ClassifiedFailure(
            bucket=FailureBucket.FAILOVER_ROUTE,
            code="model_unavailable",
            reason="Requested model is unavailable or unsupported by this channel",
            scope="route",
            reset_at=reset_at,
        )

    if (
        exit_code in (126, 127)
        or "command not found" in lower
        or "binary launch failed" in lower
        or ("no such file or directory" in lower and "binary" in lower)
    ):
        return ClassifiedFailure(
            bucket=FailureBucket.FAILOVER_ROUTE,
            code="binary_missing",
            reason="Harness executable binary not available or not executable",
            scope="route",
        )

    # Default non-zero exit without availability signature -> repairable task error, not silent failover
    return ClassifiedFailure(
        bucket=FailureBucket.REPAIR_STAGE,
        code="stage_execution_failed",
        reason=f"Harness exited with code {exit_code} without availability error signature",
        scope="route",
    )
