"""Ownership arbitration and exactly-once completion coordination."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

from .bounded import MemoryBudget
from .errors import OwnershipValidatorError, ResourceLimitExceeded
from .models import (
    AttemptState,
    DmaAttempt,
    CompletionEvent,
    DriverCompletion,
    DmaRequest,
    DmaVerdict,
    DmaWrite,
    FaultCode,
    FaultRecord,
    InvalidationRequest,
    InvalidationState,
    MemoryLimits,
    MigrationPhase,
    MigrationState,
    PageState,
    QuarantineRecord,
    RequestKey,
    RequestState,
    WriteState,
)


@dataclass
class DeviceRuntime:
    device_id: str
    owner_vm: str
    generation: int
    context_epoch: int
    phase: str = "active"
    migration_id: str | None = None
    accept_new_requests: bool = True
    host_ready_at_ms: float | None = None
    safe_ready_at_ms: float | None = None
    reset_count: int = 0
    fence_count: int = 0


@dataclass
class IommuMapping:
    iova: int
    page_id: int
    owner_vm: str
    generation: int
    lease_token: int
    active: bool = True


@dataclass
class IommuDomain:
    device_id: str
    generation: int
    owner_vm: str
    mappings: dict[int, IommuMapping] = field(default_factory=dict)
    fenced: bool = False
    committed_at_ms: float | None = None


class OwnershipAuthority:
    """Central checkpoint for every modeled DMA, barrier, and completion."""

    def __init__(
        self,
        limits: MemoryLimits | None = None,
        budget: MemoryBudget | None = None,
    ) -> None:
        self.limits = limits or MemoryLimits()
        self.limits.validate()
        self.budget = budget or MemoryBudget(self.limits)
        self.devices: dict[str, DeviceRuntime] = {}
        self.domains: dict[tuple[str, int], IommuDomain] = {}
        self.requests: dict[RequestKey, DmaRequest] = {}
        self.writes: dict[str, DmaWrite] = {}
        self.completion_ids: set[str] = set()
        self.driver_completions: list[DriverCompletion] = []
        self.faults: dict[str, FaultRecord] = {}
        self.fault_history: deque[FaultRecord] = deque(maxlen=self.limits.max_fault_history)
        self.invalidations: dict[str, InvalidationRequest] = {}
        self.quarantines: dict[int, QuarantineRecord] = {}
        self.page_states: dict[int, PageState] = {}
        self.migrations: dict[str, MigrationState] = {}
        self.held_completions: dict[RequestKey, list[CompletionEvent]] = {}
        self.counters: dict[str, int] = {
            "dma_authorized": 0,
            "dma_denied": 0,
            "faults_recorded": 0,
            "completion_events": 0,
            "duplicate_completion_ids": 0,
            "duplicate_driver_completions_suppressed": 0,
            "driver_completions_delivered": 0,
            "early_completions_held": 0,
            "invalidations_completed": 0,
            "pages_quarantined": 0,
            "pages_released_clean": 0,
            "pages_released_repaired": 0,
            "migrations_committed": 0,
            "migrations_rolled_back": 0,
            "context_resets": 0,
        }
        self._fault_seq = 0
        self._request_seq = 0
        self._attempt_seq = 0
        self._completion_seq = 0
        self._driver_seq = 0
        self._invalidation_seq = 0
        self._quarantine_seq = 0
        self._migration_seq = 0
        self._authorization_seq = 0
        self._lease_seq = 0

    def _next(self, prefix: str, counter_name: str) -> str:
        value = getattr(self, counter_name) + 1
        setattr(self, counter_name, value)
        return f"{prefix}-{value:06d}"

    def record_fault(
        self,
        code: str,
        message: str,
        at_ms: float,
        *,
        device_id: str | None = None,
        vm_id: str | None = None,
        ownership_generation: int | None = None,
        context_epoch: int | None = None,
        request_id: str | None = None,
        attempt_id: str | None = None,
        page_id: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> FaultRecord:
        self._fault_seq += 1
        fault_id = f"fault-{self._fault_seq:06d}"
        fault = FaultRecord(
            fault_id=fault_id,
            code=code,
            at_ms=float(at_ms),
            message=message,
            device_id=device_id,
            vm_id=vm_id,
            ownership_generation=ownership_generation,
            context_epoch=context_epoch,
            request_id=request_id,
            attempt_id=attempt_id,
            page_id=page_id,
            details=details or {},
        )
        try:
            self.budget.reserve(
                "fault_requests",
                count=1,
                size_bytes=self.limits.fault_record_bytes,
                count_limit=self.limits.max_fault_records,
                byte_limit=self.limits.fault_record_bytes * self.limits.max_fault_records,
            )
            self.faults[fault_id] = fault
        except ResourceLimitExceeded:
            fault.details["fault_store_overflow"] = True
        self.fault_history.append(fault)
        self.counters["faults_recorded"] += 1
        self.counters[f"fault:{code}"] = self.counters.get(f"fault:{code}", 0) + 1
        return fault

    def _remember_completion_id(self, completion_id: str) -> bool:
        if completion_id in self.completion_ids:
            return False
        self.budget.reserve(
            "completion_ids",
            count=1,
            size_bytes=self.limits.completion_id_bytes,
            count_limit=self.limits.max_completion_ids,
            byte_limit=self.limits.completion_id_bytes * self.limits.max_completion_ids,
        )
        self.completion_ids.add(completion_id)
        return True

    def register_device(
        self,
        device_id: str,
        owner_vm: str,
        *,
        generation: int = 1,
        context_epoch: int = 0,
        at_ms: float = 0.0,
    ) -> DeviceRuntime:
        if device_id in self.devices:
            raise OwnershipValidatorError(f"device {device_id} already registered")
        self.budget.reserve("device_state", count=1, size_bytes=512, count_limit=32, byte_limit=16384)
        device = DeviceRuntime(
            device_id=device_id,
            owner_vm=owner_vm,
            generation=generation,
            context_epoch=context_epoch,
        )
        self.devices[device_id] = device
        self.domains[(device_id, generation)] = IommuDomain(
            device_id=device_id,
            generation=generation,
            owner_vm=owner_vm,
            committed_at_ms=at_ms,
        )
        return device

    def register_page(self, page_id: int, owner_vm: str, state: PageState = PageState.OWNED) -> None:
        self.page_states[page_id] = state
        if state not in {PageState.FREE, PageState.RECLAIMED}:
            self.page_states[page_id] = state

    def map_page(
        self,
        device_id: str,
        generation: int,
        iova: int,
        page_id: int,
        owner_vm: str,
        *,
        lease_token: int | None = None,
    ) -> IommuMapping:
        domain = self.domains.get((device_id, generation))
        if domain is None:
            raise OwnershipValidatorError(f"missing IOMMU domain {device_id} g{generation}")
        existing = domain.mappings.get(iova)
        if existing is not None:
            self.budget.release("device_mappings", count=1, size_bytes=self.limits.mapping_bytes)
        self.budget.reserve(
            "device_mappings",
            count=1,
            size_bytes=self.limits.mapping_bytes,
            count_limit=self.limits.max_device_mappings,
            byte_limit=self.limits.mapping_bytes * self.limits.max_device_mappings,
        )
        self._lease_seq += 1
        mapping = IommuMapping(
            iova=iova,
            page_id=page_id,
            owner_vm=owner_vm,
            generation=generation,
            lease_token=lease_token or self._lease_seq,
        )
        domain.mappings[iova] = mapping
        return mapping

    def remove_mapping(self, device_id: str, generation: int, iova: int) -> None:
        domain = self.domains.get((device_id, generation))
        if domain is None:
            return
        mapping = domain.mappings.pop(iova, None)
        if mapping is not None:
            mapping.active = False
            self.budget.release("device_mappings", count=1, size_bytes=self.limits.mapping_bytes)

    def fence_domain(self, device_id: str, generation: int, at_ms: float) -> IommuDomain | None:
        domain = self.domains.get((device_id, generation))
        if domain is None:
            return None
        domain.fenced = True
        for iova in list(domain.mappings):
            mapping = domain.mappings.pop(iova)
            mapping.active = False
            self.budget.release("device_mappings", count=1, size_bytes=self.limits.mapping_bytes)
        device = self.devices.get(device_id)
        if device is not None and device.generation == generation:
            device.fence_count += 1
            if device.phase not in {"failed_closed"}:
                device.phase = "fenced"
        return domain

    def install_owner_generation(
        self,
        device_id: str,
        owner_vm: str,
        generation: int,
        at_ms: float,
    ) -> IommuDomain:
        device = self.devices[device_id]
        old_generation = device.generation
        if old_generation != generation:
            self.fence_domain(device_id, old_generation, at_ms)
        device.owner_vm = owner_vm
        device.generation = generation
        device.phase = "active"
        device.accept_new_requests = True
        domain = IommuDomain(
            device_id=device_id,
            generation=generation,
            owner_vm=owner_vm,
            committed_at_ms=at_ms,
        )
        self.domains[(device_id, generation)] = domain
        return domain

    def reset_device_context(self, device_id: str, at_ms: float, reason: str) -> DeviceRuntime:
        device = self.devices[device_id]
        device.context_epoch += 1
        device.reset_count += 1
        device.phase = "resetting"
        device.accept_new_requests = False
        self.counters["context_resets"] += 1
        self.record_fault(
            "DEVICE_RESET_BARRIER",
            f"device {device_id} reset context epoch {device.context_epoch}: {reason}",
            at_ms,
            device_id=device_id,
            vm_id=device.owner_vm,
            ownership_generation=device.generation,
            context_epoch=device.context_epoch,
            details={"reason": reason, "resetCount": device.reset_count},
        )
        return device

    def complete_reset(self, device_id: str, at_ms: float) -> DeviceRuntime:
        device = self.devices[device_id]
        device.phase = "active"
        device.accept_new_requests = True
        return device

    def start_migration(
        self,
        device_id: str,
        old_vm: str,
        new_vm: str,
        at_ms: float,
        migration_id: str | None = None,
    ) -> MigrationState:
        device = self.devices[device_id]
        if device.owner_vm != old_vm:
            raise OwnershipValidatorError(
                f"device {device_id} owner is {device.owner_vm}, expected {old_vm}"
            )
        self._migration_seq += 1
        migration_id = migration_id or f"migration-{self._migration_seq:06d}"
        if migration_id in self.migrations:
            raise OwnershipValidatorError(f"migration {migration_id} already exists")
        self.budget.reserve(
            "migration_states",
            count=1,
            size_bytes=self.limits.migration_state_bytes,
            count_limit=self.limits.max_migration_states,
            byte_limit=self.limits.migration_state_bytes * self.limits.max_migration_states,
        )
        migration = MigrationState(
            migration_id=migration_id,
            device_id=device_id,
            old_vm=old_vm,
            new_vm=new_vm,
            started_at_ms=float(at_ms),
            old_generation=device.generation,
            phase=MigrationPhase.PREPARING,
        )
        self.migrations[migration_id] = migration
        device.migration_id = migration_id
        return migration

    def begin_drain(self, migration_id: str, at_ms: float) -> int:
        migration = self.migrations[migration_id]
        migration.phase = MigrationPhase.DRAINING
        migration.drain_started_at_ms = float(at_ms)
        device = self.devices[migration.device_id]
        device.phase = "draining"
        device.accept_new_requests = False
        return sum(
            1
            for request in self.requests.values()
            if request.key.device_id == migration.device_id and not request.terminal()
        )

    def allocate_new_generation(self, migration_id: str) -> int:
        migration = self.migrations[migration_id]
        migration.new_generation = migration.old_generation + 1
        return migration.new_generation

    def commit_handoff(
        self,
        migration_id: str,
        at_ms: float,
        *,
        publish_ready: bool = True,
    ) -> MigrationState:
        migration = self.migrations[migration_id]
        if migration.new_generation is None:
            self.allocate_new_generation(migration_id)
        migration.phase = MigrationPhase.FENCING
        migration.fence_committed_at_ms = float(at_ms)
        self.install_owner_generation(
            migration.device_id,
            migration.new_vm,
            migration.new_generation or migration.old_generation + 1,
            at_ms,
        )
        migration.phase = MigrationPhase.READY_REPORTED
        if publish_ready:
            self.publish_device_ready(migration.device_id, at_ms, proof=True)
            migration.safe_ready_at_ms = float(at_ms)
            migration.host_ready_reported_at_ms = float(at_ms)
        migration.phase = MigrationPhase.COMMITTED
        migration.converged_at_ms = float(at_ms)
        self.counters["migrations_committed"] += 1
        return migration

    def record_external_host_ready(self, device_id: str, at_ms: float) -> DeviceRuntime:
        device = self.devices[device_id]
        device.host_ready_at_ms = float(at_ms)
        for migration in self.migrations.values():
            if migration.device_id == device_id and migration.host_ready_reported_at_ms is None:
                migration.host_ready_reported_at_ms = float(at_ms)
        return device

    def publish_device_ready(self, device_id: str, at_ms: float, *, proof: bool) -> DeviceRuntime:
        device = self.devices[device_id]
        unresolved = [
            record
            for record in self.quarantines.values()
            if record.device_id == device_id and record.state not in {"released_clean", "released_repaired"}
        ]
        domain = self.domains.get((device_id, device.generation))
        fence_proof = domain is not None and not domain.fenced and device.fence_count >= 0
        if not proof or unresolved or not fence_proof:
            self.record_fault(
                FaultCode.UNSAFE_HANDOFF,
                "device ready refused without a committed fence and resolved quarantine",
                at_ms,
                device_id=device_id,
                vm_id=device.owner_vm,
                ownership_generation=device.generation,
                details={"proof": proof, "unresolvedQuarantines": [item.page_id for item in unresolved]},
            )
            raise OwnershipValidatorError(
                f"unsafe handoff for {device_id}: proof={proof}, unresolved={len(unresolved)}",
                code=FaultCode.UNSAFE_HANDOFF,
            )
        device.phase = "handoff_ready"
        device.safe_ready_at_ms = float(at_ms)
        device.host_ready_at_ms = float(at_ms)
        return device

    def rollback_migration(
        self,
        migration_id: str,
        at_ms: float,
        *,
        reason: str = "migration checkpoint failed",
    ) -> MigrationState:
        migration = self.migrations[migration_id]
        migration.phase = MigrationPhase.ROLLING_BACK
        migration.rolled_back_at_ms = float(at_ms)
        device = self.devices[migration.device_id]
        device.phase = "rolling_back"
        rollback_generation = device.generation + 1
        migration.rollback_generation = rollback_generation
        self.reset_device_context(migration.device_id, at_ms, f"rollback: {reason}")
        self.install_owner_generation(
            migration.device_id,
            migration.old_vm,
            rollback_generation,
            at_ms,
        )
        self.complete_reset(migration.device_id, at_ms + 1.0)
        migration.phase = MigrationPhase.ROLLED_BACK
        migration.converged_at_ms = float(at_ms + 1.0)
        self.counters["migrations_rolled_back"] += 1
        self.record_fault(
            "MIGRATION_ROLLBACK_GENERATION_REBUILT",
            f"migration {migration_id} rolled back; stale generations remain fenced",
            at_ms,
            device_id=migration.device_id,
            vm_id=migration.old_vm,
            ownership_generation=rollback_generation,
            details={"reason": reason, "oldGeneration": migration.old_generation},
        )
        return migration

    def create_invalidation(
        self,
        device_id: str,
        kind: str,
        at_ms: float,
        *,
        associated_request_keys: list[RequestKey] | None = None,
        associated_write_ids: list[str] | None = None,
    ) -> InvalidationRequest:
        self._invalidation_seq += 1
        inv_id = f"inv-{self._invalidation_seq:06d}"
        self.budget.reserve(
            "pending_invalidations",
            count=1,
            size_bytes=self.limits.invalidation_bytes,
            count_limit=self.limits.max_pending_invalidations,
            byte_limit=self.limits.invalidation_bytes * self.limits.max_pending_invalidations,
        )
        inv = InvalidationRequest(
            invalidation_id=inv_id,
            device_id=device_id,
            kind=kind,
            created_at_ms=float(at_ms),
            associated_request_keys=[key.as_tuple() for key in associated_request_keys or []],
            associated_write_ids=list(associated_write_ids or []),
        )
        self.invalidations[inv_id] = inv
        return inv

    def invalidation_barrier_ready(self, inv: InvalidationRequest) -> bool:
        for write_id in inv.associated_write_ids:
            write = self.writes.get(write_id)
            if write is None:
                continue
            if write.state not in {WriteState.COMPLETE, WriteState.DENIED, WriteState.FAILED}:
                return False
        return True

    def record_invalidation_completion(
        self,
        inv_id: str,
        completion_id: str,
        at_ms: float,
        *,
        early: bool = False,
    ) -> DmaVerdict:
        if not self._remember_completion_id(completion_id):
            self.counters["duplicate_completion_ids"] += 1
            self.record_fault(
                FaultCode.DUPLICATE_COMPLETION,
                f"duplicate invalidation completion id {completion_id} ignored",
                at_ms,
                device_id=None,
                request_id=inv_id,
                details={"completionId": completion_id},
            )
            return DmaVerdict(
                False,
                error_code=FaultCode.DUPLICATE_COMPLETION,
                message=f"duplicate invalidation completion {completion_id}",
            )
        inv = self.invalidations.get(inv_id)
        if inv is None:
            self.record_fault(FaultCode.UNKNOWN_COMPLETION, f"unknown invalidation {inv_id}", at_ms)
            return DmaVerdict(False, error_code=FaultCode.UNKNOWN_COMPLETION, message="unknown invalidation")
        inv.completion_id = completion_id
        if not self.invalidation_barrier_ready(inv):
            inv.state = InvalidationState.BARRIER_WAIT
            self.counters["early_completions_held"] += 1
            fault = self.record_fault(
                FaultCode.EARLY_COMPLETION_HELD,
                "invalidation completion arrived before associated writes drained; held",
                at_ms,
                device_id=inv.device_id,
                request_id=inv.invalidation_id,
                details={"completionId": completion_id, "writeIds": inv.associated_write_ids, "early": early},
            )
            return DmaVerdict(
                False,
                error_code=FaultCode.EARLY_COMPLETION_HELD,
                fault_id=fault.fault_id,
                message="early invalidation completion held behind write barrier",
                details={"held": True},
            )
        inv.state = InvalidationState.COMPLETE
        inv.completed_at_ms = float(at_ms)
        self.budget.release(
            "pending_invalidations", count=1, size_bytes=self.limits.invalidation_bytes
        )
        self.invalidations.pop(inv_id, None)
        self.counters["invalidations_completed"] += 1
        return DmaVerdict(True, authorization_id=completion_id, message="invalidation barrier complete")

    def pump_invalidations(self, at_ms: float) -> list[InvalidationRequest]:
        completed: list[InvalidationRequest] = []
        for inv in list(self.invalidations.values()):
            if inv.state in {InvalidationState.COMPLETE, InvalidationState.FAILED}:
                continue
            if self.invalidation_barrier_ready(inv):
                inv.state = InvalidationState.COMPLETE
                inv.completed_at_ms = float(at_ms)
                self.budget.release(
                    "pending_invalidations", count=1, size_bytes=self.limits.invalidation_bytes
                )
                self.invalidations.pop(inv.invalidation_id, None)
                self.counters["invalidations_completed"] += 1
                completed.append(inv)
        return completed

    def quarantine_page(
        self,
        page_id: int,
        device_id: str,
        owner_vm: str,
        ownership_generation: int,
        reason: str,
        at_ms: float,
        *,
        digest_before: str | None = None,
    ) -> QuarantineRecord:
        existing = self.quarantines.get(page_id)
        if existing is not None:
            return existing
        self._quarantine_seq += 1
        self.budget.reserve(
            "quarantined_pages",
            count=1,
            size_bytes=self.limits.quarantine_bytes,
            count_limit=self.limits.max_quarantined_pages,
            byte_limit=self.limits.quarantine_bytes * self.limits.max_quarantined_pages,
        )
        record = QuarantineRecord(
            page_id=page_id,
            device_id=device_id,
            owner_vm=owner_vm,
            ownership_generation=ownership_generation,
            reason=reason,
            detected_at_ms=float(at_ms),
            digest_before=digest_before,
        )
        self.quarantines[page_id] = record
        self.page_states[page_id] = PageState.QUARANTINED
        device = self.devices.get(device_id)
        if device is not None:
            self.remove_mapping(device_id, device.generation, self._iova_for_page(device_id, page_id))
        for migration in self.migrations.values():
            if migration.device_id == device_id and migration.phase not in {
                MigrationPhase.COMMITTED,
                MigrationPhase.ROLLED_BACK,
                MigrationPhase.FAILED_CLOSED,
            }:
                migration.quarantine_ids.append(page_id)
        self.counters["pages_quarantined"] += 1
        self.record_fault(
            FaultCode.PAGE_QUARANTINED,
            f"page {page_id} quarantined: {reason}",
            at_ms,
            device_id=device_id,
            vm_id=owner_vm,
            ownership_generation=ownership_generation,
            page_id=page_id,
        )
        return record

    def _iova_for_page(self, device_id: str, page_id: int) -> int:
        for domain in self.domains.values():
            if domain.device_id != device_id:
                continue
            for mapping in domain.mappings.values():
                if mapping.page_id == page_id:
                    return mapping.iova
        return 0x100000 + page_id * 0x1000

    def resolve_quarantine(
        self,
        page_id: int,
        at_ms: float,
        *,
        digest_after: str,
        expected_digest: str | None = None,
        repaired: bool = False,
        repair_action: str = "",
    ) -> QuarantineRecord:
        record = self.quarantines[page_id]
        if expected_digest is not None and digest_after != expected_digest:
            record.state = "failed_closed"
            self.record_fault(
                FaultCode.QUARANTINE_UNRESOLVED,
                f"page {page_id} digest verification failed; keeping it isolated",
                at_ms,
                device_id=record.device_id,
                vm_id=record.owner_vm,
                ownership_generation=record.ownership_generation,
                page_id=page_id,
                details={"expected": expected_digest, "actual": digest_after},
            )
            raise OwnershipValidatorError(
                f"quarantined page {page_id} cannot be proven safe",
                code=FaultCode.QUARANTINE_UNRESOLVED,
            )
        record.state = "released_repaired" if repaired else "released_clean"
        record.resolved_at_ms = float(at_ms)
        record.digest_after = digest_after
        record.repair_action = repair_action
        self.page_states[page_id] = (
            PageState.RELEASED_REPAIRED if repaired else PageState.RELEASED_CLEAN
        )
        self.budget.release("quarantined_pages", count=1, size_bytes=self.limits.quarantine_bytes)
        self.quarantines.pop(page_id, None)
        if repaired:
            self.counters["pages_released_repaired"] += 1
        else:
            self.counters["pages_released_clean"] += 1
        return record

    def submit_request(
        self,
        *,
        device_id: str,
        queue_id: str,
        owner_vm: str,
        request_id: str,
        ownership_generation: int,
        context_epoch: int,
        direction: str,
        at_ms: float,
        timeout_ms: float,
        payload_bytes: int,
    ) -> DmaRequest:
        key = RequestKey(device_id, queue_id, owner_vm, request_id)
        if key in self.requests:
            raise OwnershipValidatorError(f"duplicate logical request key {key.as_tuple()}")
        device = self.devices.get(device_id)
        if device is None:
            self.record_fault(FaultCode.UNKNOWN_COMPLETION, f"unknown device {device_id}", at_ms)
            raise OwnershipValidatorError(f"unknown device {device_id}")
        if not device.accept_new_requests or device.phase in {
            "draining",
            "resetting",
            "fenced",
            "rolling_back",
            "failed_closed",
        }:
            fault = self.record_fault(
                FaultCode.DRAIN_IN_PROGRESS,
                f"new request {request_id} rejected while device {device_id} is {device.phase}",
                at_ms,
                device_id=device_id,
                vm_id=owner_vm,
                ownership_generation=ownership_generation,
                context_epoch=context_epoch,
                request_id=request_id,
            )
            raise OwnershipValidatorError(
                f"request {request_id} rejected during {device.phase}",
                code=FaultCode.DRAIN_IN_PROGRESS,
                details={"faultId": fault.fault_id},
            )
        if device.owner_vm != owner_vm or device.generation != ownership_generation:
            fault = self.record_fault(
                FaultCode.STALE_GENERATION_DMA,
                f"request {request_id} uses stale owner generation",
                at_ms,
                device_id=device_id,
                vm_id=owner_vm,
                ownership_generation=ownership_generation,
                context_epoch=context_epoch,
                request_id=request_id,
            )
            raise OwnershipValidatorError(
                f"stale request generation for {request_id}",
                code=FaultCode.STALE_GENERATION_DMA,
                details={"faultId": fault.fault_id},
            )
        self.budget.reserve(
            "request_records",
            count=1,
            size_bytes=self.limits.request_record_bytes,
            count_limit=self.limits.max_request_records,
            byte_limit=self.limits.request_record_bytes * self.limits.max_request_records,
        )
        request = DmaRequest(
            key=key,
            ownership_generation=ownership_generation,
            context_epoch=context_epoch,
            direction=direction,
            created_at_ms=float(at_ms),
            timeout_ms=float(timeout_ms),
            payload_bytes=payload_bytes,
            state=RequestState.ACTIVE,
        )
        self.requests[key] = request
        self.start_attempt(request, at_ms, timeout_ms)
        return request

    def start_attempt(
        self,
        request: DmaRequest,
        at_ms: float,
        timeout_ms: float | None = None,
        *,
        context_epoch: int | None = None,
    ) -> DmaAttempt:
        self._attempt_seq += 1
        attempt_number = len(request.attempts) + 1
        attempt_id = f"{request.key.request_id}#attempt-{attempt_number}"
        epoch = request.context_epoch if context_epoch is None else context_epoch
        if context_epoch is not None:
            request.context_epoch = context_epoch
        attempt = DmaAttempt(
            attempt_id=attempt_id,
            attempt_number=attempt_number,
            context_epoch=epoch,
            started_at_ms=float(at_ms),
            timeout_ms=float(request.timeout_ms if timeout_ms is None else timeout_ms),
        )
        request.attempts[attempt_id] = attempt
        request.active_attempt_id = attempt_id
        if request.state == RequestState.RETRY_PENDING:
            request.state = RequestState.ACTIVE
        return attempt

    def add_write(
        self,
        request: DmaRequest,
        write_id: str,
        *,
        iova: int,
        page_id: int,
        payload: bytes,
        at_ms: float,
    ) -> DmaWrite:
        attempt = request.attempts[request.active_attempt_id or ""]
        write = DmaWrite(
            write_id=write_id,
            request_key=request.key,
            attempt_id=attempt.attempt_id,
            device_id=request.key.device_id,
            iova=iova,
            page_id=page_id,
            payload=payload,
            issued_at_ms=float(at_ms),
        )
        self.writes[write_id] = write
        request.writes[write_id] = write
        attempt.write_ids.append(write_id)
        return write

    def authorize_write(self, write_id: str, at_ms: float) -> DmaVerdict:
        write = self.writes[write_id]
        request = self.requests[write.request_key]
        device = self.devices[write.device_id]
        attempt = request.attempts[write.attempt_id]
        verdict = self._authorize(
            device_id=write.device_id,
            queue_id=write.request_key.queue_id,
            owner_vm=write.request_key.owner_vm,
            ownership_generation=request.ownership_generation,
            context_epoch=attempt.context_epoch,
            iova=write.iova,
            page_id=write.page_id,
            request_id=request.request_id,
            attempt_id=write.attempt_id,
            at_ms=at_ms,
        )
        if verdict.allowed:
            write.state = WriteState.EXECUTING
            write.executing_at_ms = float(at_ms)
            self._authorization_seq += 1
            verdict.authorization_id = f"auth-{self._authorization_seq:06d}"
        else:
            write.state = WriteState.DENIED
            write.error_code = verdict.error_code
            self._pump_request(write.request_key, at_ms)
        return verdict

    def authorize_raw_dma(
        self,
        *,
        device_id: str,
        queue_id: str,
        owner_vm: str,
        ownership_generation: int,
        context_epoch: int,
        iova: int,
        page_id: int,
        at_ms: float,
        request_id: str | None = None,
        attempt_id: str | None = None,
        payload_bytes: int = 0,
    ) -> DmaVerdict:
        return self._authorize(
            device_id=device_id,
            queue_id=queue_id,
            owner_vm=owner_vm,
            ownership_generation=ownership_generation,
            context_epoch=context_epoch,
            iova=iova,
            page_id=page_id,
            request_id=request_id,
            attempt_id=attempt_id,
            at_ms=at_ms,
            payload_bytes=payload_bytes,
        )

    def _authorize(
        self,
        *,
        device_id: str,
        queue_id: str,
        owner_vm: str,
        ownership_generation: int,
        context_epoch: int,
        iova: int,
        page_id: int,
        at_ms: float,
        request_id: str | None,
        attempt_id: str | None,
        payload_bytes: int = 0,
    ) -> DmaVerdict:
        device = self.devices.get(device_id)
        if device is None:
            fault = self.record_fault(
                FaultCode.IOMMU_TRANSLATION_BLOCKED,
                f"DMA to unknown device {device_id} denied",
                at_ms,
                device_id=device_id,
                request_id=request_id,
                attempt_id=attempt_id,
                page_id=page_id,
            )
            self.counters["dma_denied"] += 1
            return DmaVerdict(False, error_code=FaultCode.IOMMU_TRANSLATION_BLOCKED, fault_id=fault.fault_id)
        if device.phase == "failed_closed":
            fault = self.record_fault(
                FaultCode.UNSAFE_HANDOFF,
                f"device {device_id} is fail-closed; DMA denied",
                at_ms,
                device_id=device_id,
                vm_id=owner_vm,
                ownership_generation=ownership_generation,
                context_epoch=context_epoch,
                request_id=request_id,
                attempt_id=attempt_id,
                page_id=page_id,
            )
            self.counters["dma_denied"] += 1
            return DmaVerdict(False, error_code=FaultCode.UNSAFE_HANDOFF, fault_id=fault.fault_id)
        if ownership_generation != device.generation or owner_vm != device.owner_vm:
            fault = self.record_fault(
                FaultCode.STALE_GENERATION_DMA,
                "DMA carries an ended owner generation; IOMMU fence rejects it",
                at_ms,
                device_id=device_id,
                vm_id=owner_vm,
                ownership_generation=ownership_generation,
                context_epoch=context_epoch,
                request_id=request_id,
                attempt_id=attempt_id,
                page_id=page_id,
                details={
                    "currentVm": device.owner_vm,
                    "currentGeneration": device.generation,
                    "queueId": queue_id,
                    "iova": iova,
                    "payloadBytes": payload_bytes,
                },
            )
            self.counters["dma_denied"] += 1
            return DmaVerdict(
                False,
                error_code=FaultCode.STALE_GENERATION_DMA,
                fault_id=fault.fault_id,
                message="stale-generation DMA explicitly failed",
                details={"currentGeneration": device.generation},
            )
        if context_epoch != device.context_epoch and device.phase in {"resetting", "fenced", "active"}:
            fault = self.record_fault(
                FaultCode.STALE_GENERATION_DMA,
                "DMA uses a superseded device reset context epoch",
                at_ms,
                device_id=device_id,
                vm_id=owner_vm,
                ownership_generation=ownership_generation,
                context_epoch=context_epoch,
                request_id=request_id,
                attempt_id=attempt_id,
                page_id=page_id,
                details={"currentContextEpoch": device.context_epoch},
            )
            self.counters["dma_denied"] += 1
            return DmaVerdict(False, error_code=FaultCode.STALE_GENERATION_DMA, fault_id=fault.fault_id)
        if self.page_states.get(page_id) == PageState.QUARANTINED:
            fault = self.record_fault(
                FaultCode.PAGE_QUARANTINED,
                f"page {page_id} is quarantined and absent from the new mapping",
                at_ms,
                device_id=device_id,
                vm_id=owner_vm,
                ownership_generation=ownership_generation,
                context_epoch=context_epoch,
                request_id=request_id,
                attempt_id=attempt_id,
                page_id=page_id,
            )
            self.counters["dma_denied"] += 1
            return DmaVerdict(False, error_code=FaultCode.PAGE_QUARANTINED, fault_id=fault.fault_id)
        domain = self.domains.get((device_id, ownership_generation))
        mapping = domain.mappings.get(iova) if domain is not None else None
        if domain is None or domain.fenced or mapping is None or not mapping.active:
            fault = self.record_fault(
                FaultCode.IOMMU_TRANSLATION_BLOCKED,
                f"IOMMU translation for IOVA 0x{iova:x} is absent or fenced",
                at_ms,
                device_id=device_id,
                vm_id=owner_vm,
                ownership_generation=ownership_generation,
                context_epoch=context_epoch,
                request_id=request_id,
                attempt_id=attempt_id,
                page_id=page_id,
                details={"iova": iova},
            )
            self.counters["dma_denied"] += 1
            return DmaVerdict(False, error_code=FaultCode.IOMMU_TRANSLATION_BLOCKED, fault_id=fault.fault_id)
        if mapping.page_id != page_id or mapping.owner_vm != owner_vm:
            fault = self.record_fault(
                FaultCode.STALE_PAGE_LEASE,
                "DMA mapping/page lease does not match current physical ownership",
                at_ms,
                device_id=device_id,
                vm_id=owner_vm,
                ownership_generation=ownership_generation,
                context_epoch=context_epoch,
                request_id=request_id,
                attempt_id=attempt_id,
                page_id=page_id,
                details={"mappedPage": mapping.page_id, "mappedOwner": mapping.owner_vm},
            )
            self.counters["dma_denied"] += 1
            return DmaVerdict(False, error_code=FaultCode.STALE_PAGE_LEASE, fault_id=fault.fault_id)
        self.counters["dma_authorized"] += 1
        return DmaVerdict(True, message="DMA ownership and translation valid")

    def mark_write_data_landed(self, write_id: str, at_ms: float) -> None:
        write = self.writes[write_id]
        if write.state == WriteState.EXECUTING:
            write.state = WriteState.WRITTEN

    def complete_write(
        self,
        write_id: str,
        at_ms: float,
        *,
        success: bool = True,
        error_code: str | None = None,
    ) -> None:
        write = self.writes[write_id]
        if write.state in {WriteState.COMPLETE, WriteState.FAILED, WriteState.DENIED}:
            return
        write.completed_at_ms = float(at_ms)
        if success:
            write.state = WriteState.COMPLETE
        else:
            write.state = WriteState.FAILED
            write.error_code = error_code or "DMA_WRITE_FAILED"
        self._pump_request(write.request_key, at_ms)
        self.pump_invalidations(at_ms)

    def record_completion(self, event: CompletionEvent) -> DriverCompletion | DmaVerdict:
        self.counters["completion_events"] += 1
        key = RequestKey(event.device_id, event.queue_id, event.owner_vm, event.request_id)
        if not self._remember_completion_id(event.completion_id):
            self.counters["duplicate_completion_ids"] += 1
            self.record_fault(
                FaultCode.DUPLICATE_COMPLETION,
                f"duplicate device completion id {event.completion_id} ignored",
                event.at_ms,
                device_id=event.device_id,
                vm_id=event.owner_vm,
                ownership_generation=event.ownership_generation,
                context_epoch=event.context_epoch,
                request_id=event.request_id,
                attempt_id=event.attempt_id,
                details={"completionId": event.completion_id},
            )
            existing = self.requests.get(key)
            return DmaVerdict(
                False,
                error_code=FaultCode.DUPLICATE_COMPLETION,
                message="completion id replayed; driver result unchanged",
                details={"existingOutcome": existing.driver_completion.outcome.value if existing and existing.driver_completion else None},
            )
        request = self.requests.get(key)
        if request is None:
            reused = self._find_reused_request(event.device_id, event.request_id, key)
            code = FaultCode.GENERATION_ID_REUSE_COMPLETION if reused is not None else FaultCode.UNKNOWN_COMPLETION
            fault = self.record_fault(
                code,
                f"completion for unknown or reused request {event.request_id} rejected",
                event.at_ms,
                device_id=event.device_id,
                vm_id=event.owner_vm,
                ownership_generation=event.ownership_generation,
                context_epoch=event.context_epoch,
                request_id=event.request_id,
                attempt_id=event.attempt_id,
                details={"completionId": event.completion_id, "currentKey": reused.key.as_tuple() if reused else None},
            )
            return DmaVerdict(False, error_code=code, fault_id=fault.fault_id)
        if request.driver_completion is not None:
            self.counters["duplicate_driver_completions_suppressed"] += 1
            self.record_fault(
                FaultCode.DUPLICATE_COMPLETION,
                "late/replayed completion cannot overwrite the terminal driver result",
                event.at_ms,
                device_id=event.device_id,
                vm_id=event.owner_vm,
                ownership_generation=event.ownership_generation,
                context_epoch=event.context_epoch,
                request_id=event.request_id,
                attempt_id=event.attempt_id,
                details={
                    "completionId": event.completion_id,
                    "existingDriverCompletionId": request.driver_completion.driver_completion_id,
                    "existingOutcome": request.driver_completion.outcome.value,
                },
            )
            attempt = request.attempts.get(event.attempt_id)
            if attempt is not None:
                attempt.state = AttemptState.FENCED
            return request.driver_completion
        attempt = request.attempts.get(event.attempt_id)
        if attempt is None:
            fault = self.record_fault(
                FaultCode.STALE_ATTEMPT_COMPLETION,
                f"completion references unknown attempt {event.attempt_id}",
                event.at_ms,
                device_id=event.device_id,
                vm_id=event.owner_vm,
                ownership_generation=event.ownership_generation,
                context_epoch=event.context_epoch,
                request_id=event.request_id,
                attempt_id=event.attempt_id,
            )
            return DmaVerdict(False, error_code=FaultCode.STALE_ATTEMPT_COMPLETION, fault_id=fault.fault_id)
        if self._writes_open(attempt):
            request.state = RequestState.HELD_COMPLETION
            request.held_completion_ids.append(event.completion_id)
            self.held_completions.setdefault(key, []).append(event)
            self.counters["early_completions_held"] += 1
            self.record_fault(
                FaultCode.EARLY_COMPLETION_HELD,
                "device completion reported before all writes ended; completion held",
                event.at_ms,
                device_id=event.device_id,
                vm_id=event.owner_vm,
                ownership_generation=event.ownership_generation,
                context_epoch=event.context_epoch,
                request_id=event.request_id,
                attempt_id=event.attempt_id,
                details={"completionId": event.completion_id, "openWrites": attempt.write_ids},
            )
            return DmaVerdict(False, error_code=FaultCode.EARLY_COMPLETION_HELD, message="held behind write barrier")
        return self._settle_completion(request, attempt, event)

    def _find_reused_request(
        self,
        device_id: str,
        request_id: str,
        key: RequestKey,
    ) -> DmaRequest | None:
        for candidate_key, request in self.requests.items():
            if (
                candidate_key.device_id == device_id
                and candidate_key.request_id == request_id
                and candidate_key != key
            ):
                return request
        return None

    def _writes_open(self, attempt: DmaAttempt) -> bool:
        for write_id in attempt.write_ids:
            write = self.writes.get(write_id)
            if write is None or write.state not in {
                WriteState.COMPLETE,
                WriteState.DENIED,
                WriteState.FAILED,
            }:
                return True
        return False

    def _settle_completion(
        self,
        request: DmaRequest,
        attempt: DmaAttempt,
        event: CompletionEvent,
        settled_at_ms: float | None = None,
    ) -> DriverCompletion:
        completion_at_ms = event.at_ms if settled_at_ms is None else settled_at_ms
        failed_write = next(
            (
                write
                for write_id in attempt.write_ids
                if (write := self.writes.get(write_id)) is not None
                and write.state in {WriteState.DENIED, WriteState.FAILED}
            ),
            None,
        )
        if event.status != "ok" or event.error_code is not None or failed_write is not None:
            error_code = event.error_code or (failed_write.error_code if failed_write else "DEVICE_COMPLETION_ERROR")
            outcome = RequestState.FAILED
            message = f"request failed with attributable error {error_code}"
            attempt.state = AttemptState.COMPLETED_ERROR
        else:
            outcome = RequestState.SUCCEEDED
            message = "request completed after write barrier"
            attempt.state = AttemptState.COMPLETED_OK
        attempt.completed_at_ms = float(completion_at_ms)
        attempt.completion_id = event.completion_id
        completion = self._deliver_terminal(
            request,
            outcome,
            completion_at_ms,
            event.completion_id,
            error_code=error_code if outcome == RequestState.FAILED else None,
            message=message,
            attempt_id=event.attempt_id,
        )
        self.held_completions.pop(request.key, None)
        return completion

    def _deliver_terminal(
        self,
        request: DmaRequest,
        outcome: RequestState,
        at_ms: float,
        completion_id: str | None,
        *,
        error_code: str | None = None,
        message: str = "",
        attempt_id: str | None = None,
    ) -> DriverCompletion:
        if request.driver_completion is not None:
            self.counters["duplicate_driver_completions_suppressed"] += 1
            return request.driver_completion
        self._driver_seq += 1
        driver_completion = DriverCompletion(
            driver_completion_id=f"driver-completion-{self._driver_seq:006d}",
            request_key=request.key,
            request_id=request.request_id,
            attempt_id=attempt_id or request.active_attempt_id or "",
            outcome=outcome,
            at_ms=float(at_ms),
            error_code=error_code,
            message=message,
            completion_id=completion_id,
            exactly_once_key="|".join(request.key.as_tuple()),
        )
        request.state = outcome
        request.terminal_at_ms = float(at_ms)
        request.driver_completion = driver_completion
        self.driver_completions.append(driver_completion)
        self.counters["driver_completions_delivered"] += 1
        return driver_completion

    def fail_request(
        self,
        key: RequestKey,
        at_ms: float,
        error_code: str,
        message: str,
        *,
        attempt_id: str | None = None,
    ) -> DriverCompletion:
        request = self.requests[key]
        for attempt in request.attempts.values():
            if not attempt.state in {AttemptState.COMPLETED_OK, AttemptState.COMPLETED_ERROR}:
                attempt.state = AttemptState.FENCED
        return self._deliver_terminal(
            request,
            RequestState.FAILED,
            at_ms,
            None,
            error_code=error_code,
            message=message,
            attempt_id=attempt_id or request.active_attempt_id,
        )

    def timeout_attempt(self, key: RequestKey, attempt_id: str, at_ms: float) -> DmaAttempt:
        request = self.requests[key]
        attempt = request.attempts[attempt_id]
        if attempt.state in {AttemptState.COMPLETED_OK, AttemptState.COMPLETED_ERROR}:
            return attempt
        attempt.state = AttemptState.TIMED_OUT
        attempt.timed_out_at_ms = float(at_ms)
        request.retry_count += 1
        request.state = RequestState.RETRY_PENDING
        self.record_fault(
            "REQUEST_TIMEOUT_RETRY",
            f"request {request.request_id} attempt {attempt_id} timed out; retry fenced",
            at_ms,
            device_id=key.device_id,
            vm_id=key.owner_vm,
            ownership_generation=request.ownership_generation,
            context_epoch=attempt.context_epoch,
            request_id=request.request_id,
            attempt_id=attempt_id,
        )
        return self.start_attempt(request, at_ms)

    def _pump_request(self, key: RequestKey, at_ms: float) -> None:
        request = self.requests.get(key)
        if request is None or request.terminal():
            self.held_completions.pop(key, None)
            return
        events = self.held_completions.get(key, [])
        remaining: list[CompletionEvent] = []
        for event in events:
            attempt = request.attempts.get(event.attempt_id)
            if attempt is None:
                continue
            if self._writes_open(attempt):
                remaining.append(event)
                continue
            self._settle_completion(request, attempt, event, settled_at_ms=at_ms)
        if remaining:
            self.held_completions[key] = remaining
        else:
            self.held_completions.pop(key, None)

    def snapshot(self) -> dict[str, Any]:
        return {
            "counters": dict(self.counters),
            "budget": self.budget.snapshot(),
            "deviceCount": len(self.devices),
            "requestCount": len(self.requests),
            "completionIdCount": len(self.completion_ids),
            "faultCount": len(self.faults),
            "faultHistoryCount": len(self.fault_history),
            "pendingInvalidationCount": len(self.invalidations),
            "quarantineCount": len(self.quarantines),
            "migrationCount": len(self.migrations),
            "driverCompletionCount": len(self.driver_completions),
        }
