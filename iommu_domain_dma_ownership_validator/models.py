"""Domain records, state enums, limits, and campaign configuration."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


RECOVERY_DEADLINE_MS = 3000.0
THROUGHPUT_RATIO_MIN = 0.85
P99_RATIO_MAX = 1.10
UNAFECTED_THROUGHPUT_RATIO_MIN = 0.95
UNAFECTED_P99_RATIO_MAX = 1.05


class SimulationMode(str, Enum):
    SAFE = "safe"
    BASELINE = "baseline"
    LEGACY = "legacy"


class DevicePhase(str, Enum):
    ACTIVE = "active"
    DRAINING = "draining"
    RESETTING = "resetting"
    FENCED = "fenced"
    HANDOFF_READY = "handoff_ready"
    ROLLING_BACK = "rolling_back"
    FAILED_CLOSED = "failed_closed"


class MigrationPhase(str, Enum):
    IDLE = "idle"
    PREPARING = "preparing"
    DRAINING = "draining"
    FENCING = "fencing"
    READY_REPORTED = "ready_reported"
    RECONCILING = "reconciling"
    COMMITTED = "committed"
    ROLLING_BACK = "rolling_back"
    ROLLED_BACK = "rolled_back"
    FAILED_CLOSED = "failed_closed"


class PageState(str, Enum):
    FREE = "free"
    OWNED = "owned"
    RECLAIM_PENDING = "reclaim_pending"
    RECLAIMED = "reclaimed"
    QUARANTINED = "quarantined"
    RELEASED_CLEAN = "released_clean"
    RELEASED_REPAIRED = "released_repaired"


class RequestState(str, Enum):
    CREATED = "created"
    ACTIVE = "active"
    HELD_COMPLETION = "held_completion"
    RETRY_PENDING = "retry_pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AttemptState(str, Enum):
    STARTED = "started"
    TIMED_OUT = "timed_out"
    COMPLETED_OK = "completed_ok"
    COMPLETED_ERROR = "completed_error"
    FENCED = "fenced"


class WriteState(str, Enum):
    ISSUED = "issued"
    EXECUTING = "executing"
    WRITTEN = "written"
    COMPLETE = "complete"
    DENIED = "denied"
    FAILED = "failed"


class InvalidationState(str, Enum):
    PENDING = "pending"
    BARRIER_WAIT = "barrier_wait"
    COMPLETE = "complete"
    FAILED = "failed"


class FaultCode:
    STALE_GENERATION_DMA = "STALE_GENERATION_DMA_DENIED"
    STALE_PAGE_LEASE = "STALE_PAGE_LEASE_DENIED"
    IOMMU_TRANSLATION_BLOCKED = "IOMMU_TRANSLATION_BLOCKED"
    PAGE_QUARANTINED = "PAGE_QUARANTINED_NOT_MAPPED"
    DRAIN_IN_PROGRESS = "DRAIN_IN_PROGRESS_REQUEST_REJECTED"
    GENERATION_ID_REUSE_COMPLETION = "GENERATION_ID_REUSE_COMPLETION_REJECTED"
    UNKNOWN_COMPLETION = "UNKNOWN_COMPLETION_REJECTED"
    DUPLICATE_COMPLETION = "DUPLICATE_COMPLETION_SUPPRESSED"
    STALE_ATTEMPT_COMPLETION = "STALE_ATTEMPT_COMPLETION_IGNORED"
    EARLY_COMPLETION_HELD = "EARLY_COMPLETION_BARRIER_HELD"
    BARRIER_NOT_DRAINED = "INVALIDATION_BARRIER_NOT_DRAINED"
    QUARANTINE_UNRESOLVED = "QUARANTINE_UNRESOLVED_FAIL_CLOSED"
    RESOURCE_LIMIT = "RESOURCE_LIMIT_EXCEEDED"
    UNSAFE_HANDOFF = "UNSAFE_HANDOFF_REFUSED"
    RESET_DRAIN_TIMEOUT = "RESET_DRAIN_TIMEOUT_QUARANTINE"


@dataclass(frozen=True)
class MemoryLimits:
    max_pending_invalidations: int = 256
    max_fault_records: int = 512
    max_quarantined_pages: int = 128
    max_migration_states: int = 16
    max_request_records: int = 8192
    max_completion_ids: int = 16384
    max_device_mappings: int = 16384
    max_fault_history: int = 2048
    request_record_bytes: int = 384
    completion_id_bytes: int = 96
    mapping_bytes: int = 128
    invalidation_bytes: int = 320
    fault_record_bytes: int = 512
    quarantine_bytes: int = 512
    migration_state_bytes: int = 1024
    total_bytes: int = 96 * 1024 * 1024

    def validate(self) -> None:
        positive = {
            "max_pending_invalidations": self.max_pending_invalidations,
            "max_fault_records": self.max_fault_records,
            "max_quarantined_pages": self.max_quarantined_pages,
            "max_migration_states": self.max_migration_states,
            "max_request_records": self.max_request_records,
            "max_completion_ids": self.max_completion_ids,
            "max_device_mappings": self.max_device_mappings,
            "max_fault_history": self.max_fault_history,
        }
        for name, value in positive.items():
            if value <= 0:
                raise ValueError(f"{name} must be positive")
        if self.total_bytes <= 0:
            raise ValueError("total_bytes must be positive")


@dataclass(frozen=True)
class CampaignConfig:
    seed: int = 20261211
    io_count: int = 1024
    affected_queues: int = 4
    unaffected_queues: int = 2
    page_count: int = 128
    page_size: int = 4096
    arrival_interval_ms: float = 0.34
    service_min_ms: float = 0.42
    service_max_ms: float = 1.75
    ownership_overhead_ms: float = 0.018
    timeout_ms: float = 120.0
    recovery_deadline_ms: float = RECOVERY_DEADLINE_MS
    throughput_floor: float = THROUGHPUT_RATIO_MIN
    p99_ceiling: float = P99_RATIO_MAX
    unaffected_throughput_floor: float = UNAFECTED_THROUGHPUT_RATIO_MIN
    unaffected_p99_ceiling: float = UNAFECTED_P99_RATIO_MAX
    include_rollback: bool = True

    def validate(self) -> None:
        if self.seed < 0:
            raise ValueError("seed must be non-negative")
        if self.io_count <= 0 or self.affected_queues <= 0 or self.unaffected_queues <= 0:
            raise ValueError("workload counts must be positive")
        if self.page_count <= 0 or self.page_size <= 0:
            raise ValueError("page geometry must be positive")
        if self.arrival_interval_ms <= 0 or self.service_min_ms <= 0 or self.service_max_ms < self.service_min_ms:
            raise ValueError("timing configuration is invalid")
        if self.recovery_deadline_ms <= 0:
            raise ValueError("recovery deadline must be positive")


@dataclass
class FaultRecord:
    fault_id: str
    code: str
    at_ms: float
    message: str
    device_id: str | None = None
    vm_id: str | None = None
    ownership_generation: int | None = None
    context_epoch: int | None = None
    request_id: str | None = None
    attempt_id: str | None = None
    page_id: int | None = None
    attributable: bool = True
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "faultId": self.fault_id,
            "code": self.code,
            "atMs": round(self.at_ms, 6),
            "message": self.message,
            "deviceId": self.device_id,
            "vmId": self.vm_id,
            "ownershipGeneration": self.ownership_generation,
            "contextEpoch": self.context_epoch,
            "requestId": self.request_id,
            "attemptId": self.attempt_id,
            "pageId": self.page_id,
            "attributable": self.attributable,
            "details": self.details,
        }


@dataclass(frozen=True)
class RequestKey:
    device_id: str
    queue_id: str
    owner_vm: str
    request_id: str

    def as_tuple(self) -> tuple[str, str, str, str]:
        return (self.device_id, self.queue_id, self.owner_vm, self.request_id)


@dataclass
class DmaWrite:
    write_id: str
    request_key: RequestKey
    attempt_id: str
    device_id: str
    iova: int
    page_id: int
    payload: bytes
    state: WriteState = WriteState.ISSUED
    issued_at_ms: float = 0.0
    executing_at_ms: float | None = None
    completed_at_ms: float | None = None
    error_code: str | None = None


@dataclass
class DmaAttempt:
    attempt_id: str
    attempt_number: int
    context_epoch: int
    started_at_ms: float
    timeout_ms: float
    write_ids: list[str] = field(default_factory=list)
    state: AttemptState = AttemptState.STARTED
    timed_out_at_ms: float | None = None
    completed_at_ms: float | None = None
    completion_id: str | None = None


@dataclass
class DriverCompletion:
    driver_completion_id: str
    request_key: RequestKey
    request_id: str
    attempt_id: str
    outcome: RequestState
    at_ms: float
    error_code: str | None = None
    message: str = ""
    completion_id: str | None = None
    exactly_once_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "driverCompletionId": self.driver_completion_id,
            "deviceId": self.request_key.device_id,
            "queueId": self.request_key.queue_id,
            "ownerVm": self.request_key.owner_vm,
            "requestId": self.request_key.request_id,
            "attemptId": self.attempt_id,
            "outcome": self.outcome.value,
            "atMs": round(self.at_ms, 6),
            "errorCode": self.error_code,
            "message": self.message,
            "completionId": self.completion_id,
            "exactlyOnceKey": self.exactly_once_key,
        }


@dataclass
class DmaRequest:
    key: RequestKey
    ownership_generation: int
    context_epoch: int
    direction: str
    created_at_ms: float
    timeout_ms: float
    payload_bytes: int
    attempts: dict[str, DmaAttempt] = field(default_factory=dict)
    active_attempt_id: str | None = None
    writes: dict[str, DmaWrite] = field(default_factory=dict)
    state: RequestState = RequestState.CREATED
    driver_completion: DriverCompletion | None = None
    held_completion_ids: list[str] = field(default_factory=list)
    retry_count: int = 0
    terminal_at_ms: float | None = None

    @property
    def request_id(self) -> str:
        return self.key.request_id

    def terminal(self) -> bool:
        return self.state in {RequestState.SUCCEEDED, RequestState.FAILED, RequestState.CANCELLED}


@dataclass
class CompletionEvent:
    completion_id: str
    device_id: str
    queue_id: str
    owner_vm: str
    request_id: str
    ownership_generation: int
    context_epoch: int
    attempt_id: str
    at_ms: float
    status: str = "ok"
    error_code: str | None = None
    early_while_writes_open: bool = False
    duplicate_replay: bool = False


@dataclass
class InvalidationRequest:
    invalidation_id: str
    device_id: str
    kind: str
    created_at_ms: float
    associated_request_keys: list[tuple[str, str, str, str]] = field(default_factory=list)
    associated_write_ids: list[str] = field(default_factory=list)
    state: InvalidationState = InvalidationState.PENDING
    completed_at_ms: float | None = None
    completion_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "invalidationId": self.invalidation_id,
            "deviceId": self.device_id,
            "kind": self.kind,
            "createdAtMs": self.created_at_ms,
            "state": self.state.value,
            "completedAtMs": self.completed_at_ms,
            "associatedWriteCount": len(self.associated_write_ids),
        }


@dataclass
class QuarantineRecord:
    page_id: int
    device_id: str
    owner_vm: str
    ownership_generation: int
    reason: str
    detected_at_ms: float
    state: str = "quarantined"
    resolved_at_ms: float | None = None
    repair_action: str = ""
    digest_before: str | None = None
    digest_after: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pageId": self.page_id,
            "deviceId": self.device_id,
            "ownerVm": self.owner_vm,
            "ownershipGeneration": self.ownership_generation,
            "reason": self.reason,
            "detectedAtMs": self.detected_at_ms,
            "state": self.state,
            "resolvedAtMs": self.resolved_at_ms,
            "repairAction": self.repair_action,
            "digestBefore": self.digest_before,
            "digestAfter": self.digest_after,
        }


@dataclass
class MigrationState:
    migration_id: str
    device_id: str
    old_vm: str
    new_vm: str
    started_at_ms: float
    old_generation: int
    new_generation: int | None = None
    phase: MigrationPhase = MigrationPhase.PREPARING
    drain_started_at_ms: float | None = None
    fence_committed_at_ms: float | None = None
    host_ready_reported_at_ms: float | None = None
    safe_ready_at_ms: float | None = None
    reconciliation_started_at_ms: float | None = None
    converged_at_ms: float | None = None
    rolled_back_at_ms: float | None = None
    recovery_deadline_ms: float = RECOVERY_DEADLINE_MS
    quarantine_ids: list[int] = field(default_factory=list)
    rollback_generation: int | None = None
    note: str = ""

    def recovery_latency_ms(self) -> float | None:
        start = self.reconciliation_started_at_ms or self.drain_started_at_ms or self.started_at_ms
        end = self.converged_at_ms or self.rolled_back_at_ms
        if end is None:
            return None
        return max(0.0, end - start)

    def to_dict(self) -> dict[str, Any]:
        return {
            "migrationId": self.migration_id,
            "deviceId": self.device_id,
            "oldVm": self.old_vm,
            "newVm": self.new_vm,
            "phase": self.phase.value,
            "startedAtMs": self.started_at_ms,
            "drainStartedAtMs": self.drain_started_at_ms,
            "fenceCommittedAtMs": self.fence_committed_at_ms,
            "hostReadyReportedAtMs": self.host_ready_reported_at_ms,
            "safeReadyAtMs": self.safe_ready_at_ms,
            "convergedAtMs": self.converged_at_ms,
            "rolledBackAtMs": self.rolled_back_at_ms,
            "recoveryLatencyMs": self.recovery_latency_ms(),
            "deadlineMs": self.recovery_deadline_ms,
            "oldGeneration": self.old_generation,
            "newGeneration": self.new_generation,
            "rollbackGeneration": self.rollback_generation,
            "quarantineIds": list(self.quarantine_ids),
            "note": self.note,
        }


@dataclass
class IoWorkItem:
    sequence: int
    device_id: str
    queue_id: str
    submit_at_ms: float
    payload_bytes: int
    service_ms: float
    is_write: bool
    payload_tag: int


@dataclass
class DmaVerdict:
    allowed: bool
    authorization_id: str | None = None
    error_code: str | None = None
    fault_id: str | None = None
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "authorizationId": self.authorization_id,
            "errorCode": self.error_code,
            "faultId": self.fault_id,
            "message": self.message,
            "details": self.details,
        }
