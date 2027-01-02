"""Foundational data contracts and abstract interfaces shared across M1-M4 modules.

Implementing models (M2-M4) MUST adhere to these types and ABCs rather than
inventing ad-hoc dicts at module boundaries.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from functools import cached_property
from pathlib import Path
from typing import Any, Mapping


class FailureBucket(str, Enum):
    """Strict 3-bucket disposition for harness and workspace errors."""

    FAILOVER_ROUTE = "failover_route"  # 429, quota, expired sub, network/5xx -> switch route
    REPAIR_STAGE = "repair_stage"      # unit test fail, missing deliverable -> repair loop
    FAIL_CLOSED = "fail_closed"        # unauthorized commit, path traversal, leak, corrupt DB -> halt


class CostMode(str, Enum):
    SUBSCRIPTION_QUOTA = "subscription_quota"
    METERED_API = "metered_api"


class ModelTier(str, Enum):
    FLAGSHIP = "flagship"
    BALANCED = "balanced"
    ECONOMY_FAST = "economy_fast"


class QuotaTier(str, Enum):
    """Auto-sensed per-route subscription quota abundance tier."""

    ABUNDANT = "abundant"   # Native channel workhorse / generous shared pool
    STANDARD = "standard"   # Normal 5h/weekly rolling limit flagship
    SCARCE = "scarce"       # Sub-allocated third-party partner pool or high-burn Opus tier


class QuotaFreshness(str, Enum):
    FRESH = "fresh"
    STALE = "stale"
    UNKNOWN = "unknown"


class QuotaSource(str, Enum):
    STATIC_RULE = "static_rule"
    LIVE_PROBE = "live_probe"
    USER_OVERRIDE = "user_override"


class HysteresisState(str, Enum):
    NORMAL = "normal"
    DEGRADED = "degraded"
    EXHAUSTED = "exhausted"


@dataclass(frozen=True)
class QuotaSnapshot:
    """Normalized quota state for a shared account/channel pool."""

    quota_pool_id: str
    quota_tier: QuotaTier
    static_tier: QuotaTier
    quota_source: str = QuotaSource.STATIC_RULE.value
    remaining_fraction: float | None = None
    observed_at: str | None = None
    freshness: str = QuotaFreshness.UNKNOWN.value
    reset_at: str | None = None
    cooldown_until: str | None = None
    exhausted: bool = False
    hysteresis_state: str = HysteresisState.NORMAL.value
    degrade_reason: str | None = None
    windows_json: str = "[]"
    # Display only. Never persist a conflicting positive reading as routing capacity.
    latest_reading: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "quota_pool_id": self.quota_pool_id,
            "quota_tier": self.quota_tier.value,
            "static_tier": self.static_tier.value,
            "quota_source": self.quota_source,
            "remaining_fraction": self.remaining_fraction,
            "observed_at": self.observed_at,
            "freshness": self.freshness,
            "reset_at": self.reset_at,
            "cooldown_until": self.cooldown_until,
            "exhausted": self.exhausted,
            "hysteresis_state": self.hysteresis_state,
            "degrade_reason": self.degrade_reason,
        }


@dataclass(frozen=True)
class PoolLease:
    """Atomic SQLite concurrency lease for a shared quota pool."""

    lease_id: str
    quota_pool_id: str
    task_id: str
    stage_id: str
    acquired_at: str
    expires_at: str
    status: str = "active"  # active | released | expired


@dataclass(frozen=True)
class PlanIdentity:
    """Unified immutable identity binding plan, card, confirmation, and launch."""

    plan_id: str
    task_id: str
    plan_revision: int
    goal_digest: str
    config_digest: str
    workflow_mode: str
    created_at: str
    expires_at: str


@dataclass(frozen=True)
class RouteSpec:
    """A concrete executable lane: {node}:{harness}:{account_id}:{model}."""

    node: str
    harness: str
    account_id: str
    family: str
    model: str
    tier: ModelTier = ModelTier.BALANCED
    capabilities: tuple[str, ...] = ("backend_code",)
    cost_mode: CostMode = CostMode.SUBSCRIPTION_QUOTA
    source: str = "configured"
    usable: bool = True
    quota_tier: QuotaTier = QuotaTier.STANDARD
    quota_pool_id: str = ""
    quota_source: str = QuotaSource.STATIC_RULE.value
    quota_freshness: str = QuotaFreshness.UNKNOWN.value
    remaining_fraction: float | None = None
    quota_observed_at: str | None = None
    quota_reset_at: str | None = None

    @cached_property
    def route_id(self) -> str:
        return f"{self.node}:{self.harness}:{self.account_id}:{self.model}"

    @cached_property
    def effective_quota_pool_id(self) -> str:
        if self.quota_pool_id:
            return self.quota_pool_id
        return f"{self.harness}:{self.account_id}:default"


@dataclass(frozen=True)
class StageRequirement:
    """Capability-driven stage specification (never hardcodes a model list)."""

    stage_id: str
    role_type: str  # architect | implementer | verifier | adjudicator | deterministic_gate
    write_mode: str = "read_only"  # read_only | sandbox_write
    required_capabilities: tuple[str, ...] = ()
    preferred_tier: ModelTier = ModelTier.BALANCED
    exclude_families: tuple[str, ...] = ()
    pinned_route_id: str | None = None
    max_repairs: int = 2
    check_command: tuple[str, ...] | None = None
    parallel_group: str | None = None
    collect_from_group: str | None = None
    diversify_within_group: bool = False
    confirmed_route_ids: tuple[str, ...] | None = None
    avoid_accounts: tuple[str, ...] = ()
    title: str | None = None


@dataclass(frozen=True)
class ClassifiedFailure:
    """Normalized classification produced by router.classifier."""

    bucket: FailureBucket
    code: str
    reason: str
    scope: str = "route"  # "route" | "pool" | "account"
    reset_at: str | None = None  # ISO-8601 timestamp if upstream reports quota reset


@dataclass(frozen=True)
class BudgetReservation:
    """Atomic spend reservation record in SQLite WAL state store."""

    reservation_id: str
    account_id: str
    task_id: str
    stage_id: str
    day_bucket: str
    currency: str
    reserved_amount: float
    settled_amount: float | None = None
    status: str = "reserved"  # reserved | settled | released


@dataclass(frozen=True)
class HarnessRequest:
    """Input envelope passed to a HarnessAdapter."""

    task_id: str
    stage_id: str
    route: RouteSpec
    prompt: str
    cwd: Path
    write_mode: str = "read_only"
    timeout_seconds: int = 600
    extra_env: Mapping[str, str] = field(default_factory=dict)
    pure_reasoning: bool = False
    council_goal: str = ""
    brief_council: bool | None = None


@dataclass(frozen=True)
class HarnessResponse:
    """Normalized execution receipt returned by a HarnessAdapter."""

    exit_code: int
    stdout: str
    stderr: str
    requested_model: str
    observed_model: str | None = None
    evidence_level: str = "cli_accepted"  # cli_accepted | observed_metadata | rollout_verified | profile_default
    input_tokens: int | None = None
    output_tokens: int | None = None
    actual_cost: float | None = None
    duration_ms: int = 0
    web_events: tuple[str, ...] = ()


class HarnessAdapter(ABC):
    """Pluggable adapter interface for Codex, Claude Code, Antigravity, DSH, ACP, etc."""

    harness_name: str
    supports_model_selection: bool = True

    @abstractmethod
    def probe_local(self) -> dict[str, Any]:
        """Fast zero-token check returning installed/authenticated status and known models."""

    @abstractmethod
    def invoke(self, request: HarnessRequest) -> HarnessResponse:
        """Execute a single bounded stage attempt inside request.cwd."""


@dataclass(frozen=True)
class SandboxInfo:
    """Prepared isolated workspace handle."""

    driver_name: str
    source_path: Path
    sandbox_path: Path
    base_snapshot_ref: str
    branch_name: str | None = None


@dataclass(frozen=True)
class VerificationArtifact:
    """Captured diff, changed file list, and check results from a sandbox."""

    verdict: str  # PASS | FAIL | BLOCKED
    files_changed: tuple[str, ...]
    patch_bytes: bytes
    patch_sha256: str
    checks_run: tuple[str, ...] = ()
    check_output: str = ""


class WorkspaceDriver(ABC):
    """Dual-mode workspace isolation contract (GitWorktreeDriver & FolderSandboxDriver)."""

    driver_name: str

    @abstractmethod
    def prepare(self, task_id: str, source_path: Path) -> SandboxInfo:
        """Create an isolated sandbox without mutating source_path."""

    @abstractmethod
    def capture_and_verify(
        self,
        sandbox: SandboxInfo,
        check_command: tuple[str, ...] | None = None,
    ) -> VerificationArtifact:
        """Verify source invariants, compute patch SHA-256, and run deterministic checks."""

    @abstractmethod
    def apply(self, sandbox: SandboxInfo) -> None:
        """Safely promote verified sandbox changes to source_path."""

    @abstractmethod
    def rollback(self, sandbox: SandboxInfo) -> None:
        """Time-machine revert: restore source_path to base_snapshot_ref."""
