"""Deterministic narrative covering the interleaved migration/reset/reclaim race."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from .bounded import MemoryBudget
from .memory import PhysicalMemory
from .models import (
    CampaignConfig,
    CompletionEvent,
    DriverCompletion,
    FaultCode,
    MigrationPhase,
    MemoryLimits,
    PageState,
    RequestState,
)
from .ownership import OwnershipAuthority


NARRATIVE_DEVICE = "dev-passthrough-0"
OLD_VM = "vm-old-79790"
NEW_VM = "vm-new-79790"
UNAFECTED_DEVICE = "dev-nvme-0"


class NarrativeWorld:
    def __init__(self, config: CampaignConfig | None = None, limits: MemoryLimits | None = None) -> None:
        self.config = config or CampaignConfig(seed=7, io_count=256)
        self.config.validate()
        self.limits = limits or MemoryLimits()
        self.budget = MemoryBudget(self.limits)
        self.auth = OwnershipAuthority(self.limits, self.budget)
        self.memory = PhysicalMemory(self.config.page_count, self.config.page_size, self.budget)
        self.timeline: list[dict[str, Any]] = []
        self.memory_mutations_after_ready: list[dict[str, Any]] = []
        self.unexpected_memory_writes: list[dict[str, Any]] = []
        self.driver_start_after_early_completion: list[dict[str, Any]] = []
        self.new_request_results: dict[str, DriverCompletion] = {}
        self._setup()

    def event(self, at_ms: float, kind: str, message: str, **details: Any) -> dict[str, Any]:
        entry = {"atMs": round(at_ms, 6), "kind": kind, "message": message, "details": details}
        self.timeline.append(entry)
        return entry

    def _setup(self) -> None:
        self.auth.register_device(NARRATIVE_DEVICE, OLD_VM, generation=1, context_epoch=0, at_ms=0.0)
        self.auth.register_device(UNAFECTED_DEVICE, "vm-other", generation=1, context_epoch=0, at_ms=0.0)
        for page_id in range(self.config.page_count):
            iova = 0x100000 + page_id * self.config.page_size
            self.auth.register_page(page_id, OLD_VM, PageState.OWNED)
            self.auth.map_page(NARRATIVE_DEVICE, 1, iova, page_id, OLD_VM)
            self.memory.fill_pattern(page_id, 0x10 + page_id % 200)
            self.memory.checkpoint(page_id)
        other_page = self.config.page_count - 1
        self.auth.register_page(other_page, "vm-other", PageState.OWNED)
        self.auth.map_page(UNAFECTED_DEVICE, 1, 0x300000, other_page, "vm-other")
        self.memory.fill_pattern(other_page, 0x77)
        self.event(0.0, "setup", "IOMMU domains and deterministic page contents initialized")

    def _map_all_pages(self, generation: int, owner_vm: str) -> None:
        for page_id in range(self.config.page_count):
            iova = 0x100000 + page_id * self.config.page_size
            self.auth.register_page(page_id, owner_vm, PageState.OWNED)
            self.auth.map_page(NARRATIVE_DEVICE, generation, iova, page_id, owner_vm)

    def _write_payload(self, tag: int, size: int = 4096) -> bytes:
        return bytes((tag + index * 17 + index // 31) & 0xFF for index in range(size))

    def _submit_simple(
        self,
        request_id: str,
        at_ms: float,
        *,
        queue_id: str = "q0",
        owner_vm: str = OLD_VM,
        generation: int | None = None,
        context_epoch: int | None = None,
        page_id: int,
        iova: int | None = None,
        tag: int = 1,
        payload_size: int = 4096,
        timeout_ms: float = 120.0,
    ) -> tuple[Any, Any, bytes]:
        device = self.auth.devices[NARRATIVE_DEVICE]
        request = self.auth.submit_request(
            device_id=NARRATIVE_DEVICE,
            queue_id=queue_id,
            owner_vm=owner_vm,
            request_id=request_id,
            ownership_generation=device.generation if generation is None else generation,
            context_epoch=device.context_epoch if context_epoch is None else context_epoch,
            direction="write",
            at_ms=at_ms,
            timeout_ms=timeout_ms,
            payload_bytes=payload_size,
        )
        page_iova = iova or (0x100000 + page_id * self.config.page_size)
        payload = self._write_payload(tag, min(payload_size, self.config.page_size))
        write_id = f"w-{request_id}"
        write = self.auth.add_write(
            request,
            write_id,
            iova=page_iova,
            page_id=page_id,
            payload=payload,
            at_ms=at_ms,
        )
        return request, write, payload

    def _execute_write(self, write_id: str, at_ms: float, *, expect_allowed: bool = True) -> bool:
        verdict = self.auth.authorize_write(write_id, at_ms)
        if not verdict.allowed:
            if expect_allowed:
                raise AssertionError(f"expected write {write_id} allowed: {verdict.error_code}")
            return False
        write = self.auth.writes[write_id]
        self.memory.write_page(write.page_id, write.payload)
        self.auth.mark_write_data_landed(write_id, at_ms)
        return True

    def _complete_write(self, write_id: str, at_ms: float, success: bool = True) -> None:
        self.auth.complete_write(write_id, at_ms, success=success)

    def _send_completion(
        self,
        request: Any,
        completion_id: str,
        at_ms: float,
        *,
        status: str = "ok",
        error_code: str | None = None,
        attempt_id: str | None = None,
        owner_vm: str | None = None,
        generation: int | None = None,
        context_epoch: int | None = None,
        queue_id: str | None = None,
        early: bool = False,
        device_id: str | None = None,
    ) -> Any:
        event = CompletionEvent(
            completion_id=completion_id,
            device_id=device_id or request.key.device_id,
            queue_id=queue_id or request.key.queue_id,
            owner_vm=owner_vm or request.key.owner_vm,
            request_id=request.request_id,
            ownership_generation=request.ownership_generation if generation is None else generation,
            context_epoch=request.context_epoch if context_epoch is None else context_epoch,
            attempt_id=attempt_id or request.active_attempt_id or "",
            at_ms=at_ms,
            status=status,
            error_code=error_code,
            early_while_writes_open=early,
        )
        return self.auth.record_completion(event)

    def run(self) -> dict[str, Any]:
        self._run_timeout_retry()
        self._run_early_invalidation()
        self._run_rollback_attempt()
        self._run_main_handoff_and_late_dma()
        self._run_unaffected_io()
        return self.report()

    def _run_timeout_retry(self) -> None:
        t0 = 200.0
        request, write, _ = self._submit_simple(
            "req-timeout-retry", t0, page_id=10, tag=11, timeout_ms=80.0
        )
        self._execute_write(write.write_id, t0 + 2.0)
        self._complete_write(write.write_id, t0 + 8.0)
        first_attempt = request.active_attempt_id
        self.event(t0 + 80.0, "timeout", "first attempt exceeds timeout; retry is fenced", requestId=request.request_id, attemptId=first_attempt)
        new_attempt = self.auth.timeout_attempt(request.key, first_attempt, t0 + 80.0)
        retry_write_id = "w-req-timeout-retry-2"
        retry_write = self.auth.add_write(
            request,
            retry_write_id,
            iova=write.iova,
            page_id=write.page_id,
            payload=write.payload,
            at_ms=t0 + 84.0,
        )
        self._execute_write(retry_write_id, t0 + 86.0)
        self._complete_write(retry_write_id, t0 + 92.0)
        delivery = self._send_completion(request, "comp-timeout-retry-2", t0 + 96.0, attempt_id=new_attempt.attempt_id)
        assert isinstance(delivery, DriverCompletion)
        self.event(
            t0 + 130.0,
            "late_completion",
            "first attempt completion arrives after retry; broker suppresses second driver result",
            requestId=request.request_id,
            completionId="comp-timeout-retry-1-late",
        )
        late_result = self._send_completion(
            request,
            "comp-timeout-retry-1-late",
            t0 + 130.0,
            attempt_id=first_attempt,
        )
        assert isinstance(late_result, DriverCompletion) and late_result.driver_completion_id == delivery.driver_completion_id
        duplicate_replay = self._send_completion(
            request,
            "comp-timeout-retry-2",
            t0 + 132.0,
            attempt_id=new_attempt.attempt_id,
        )
        assert not isinstance(duplicate_replay, DriverCompletion)
        self.event(t0 + 132.0, "exactly_once", "timeout retry produced one driver completion", requestId=request.request_id)

    def _run_early_invalidation(self) -> None:
        t0 = 700.0
        request, write, _ = self._submit_simple(
            "req-early-barrier", t0, page_id=11, queue_id="q1", tag=21
        )
        inv = self.auth.create_invalidation(
            NARRATIVE_DEVICE,
            "IOTLB_CONTEXT",
            t0 + 5.0,
            associated_request_keys=[request.key],
            associated_write_ids=[write.write_id],
        )
        self._execute_write(write.write_id, t0 + 8.0)
        early = self.auth.record_invalidation_completion(inv.invalidation_id, "inv-comp-early", t0 + 20.0, early=True)
        assert not early.allowed and early.error_code == FaultCode.EARLY_COMPLETION_HELD
        early_request_completion = self._send_completion(
            request,
            "comp-early-before-write",
            t0 + 22.0,
            early=True,
        )
        assert not isinstance(early_request_completion, DriverCompletion)
        self.event(t0 + 22.0, "early_completion_held", "invalidated request completion held until writes end", invalidationId=inv.invalidation_id)
        self._complete_write(write.write_id, t0 + 45.0)
        pumped = self.auth.pump_invalidations(t0 + 46.0)
        assert inv.state.value == "complete" or any(
            item.invalidation_id == inv.invalidation_id for item in pumped
        )
        delivery = self._send_completion(request, "comp-early-after-barrier", t0 + 47.0)
        assert isinstance(delivery, DriverCompletion) and delivery.outcome == RequestState.SUCCEEDED
        driver_start_at = t0 + 52.0
        self.driver_start_after_early_completion.append(
            {"atMs": driver_start_at, "afterCompletionAtMs": delivery.at_ms, "requestId": "new-transfer-after-inv"}
        )
        self.event(
            driver_start_at,
            "driver_start",
            "new driver starts next transfer only after held barrier completes",
            invalidationId=inv.invalidation_id,
            completionAtMs=delivery.at_ms,
        )

    def _run_rollback_attempt(self) -> None:
        t0 = 1000.0
        migration = self.auth.start_migration(NARRATIVE_DEVICE, OLD_VM, NEW_VM, t0, migration_id="migration-rollback-case")
        request, write, _ = self._submit_simple(
            "req-rollback-reset",
            t0 + 10.0,
            queue_id="q2",
            page_id=12,
            tag=31,
        )
        self._execute_write(write.write_id, t0 + 14.0)
        self._complete_write(write.write_id, t0 + 20.0)
        completion = self._send_completion(request, "comp-rollback-request", t0 + 24.0)
        assert isinstance(completion, DriverCompletion)
        drain_at = t0 + 40.0
        outstanding = self.auth.begin_drain(migration.migration_id, drain_at)
        self.event(drain_at, "drain_begin", "rollback migration drains tracked request", outstanding=outstanding)
        self.auth.reset_device_context(NARRATIVE_DEVICE, t0 + 80.0, "checkpoint copy timeout triggers rollback reset")
        self.auth.rollback_migration(migration.migration_id, t0 + 120.0, reason="memory checkpoint timeout")
        self._map_all_pages(migration.rollback_generation or 2, OLD_VM)
        replay = self._send_completion(
            request,
            "comp-rollback-request",
            t0 + 180.0,
            attempt_id=request.active_attempt_id,
            generation=1,
            context_epoch=0,
        )
        assert not isinstance(replay, DriverCompletion)
        self.event(
            t0 + 180.0,
            "rollback_exactly_once",
            "reset/rollback completion replay does not create a second result",
            migrationId=migration.migration_id,
            rollbackGeneration=migration.rollback_generation,
        )

    def _run_main_handoff_and_late_dma(self) -> None:
        start = 1600.0
        migration = self.auth.start_migration(
            NARRATIVE_DEVICE, OLD_VM, NEW_VM, start, migration_id="migration-main-handoff"
        )
        reclaim_page = 20
        reclaim_request, reclaim_write, old_payload = self._submit_simple(
            "req-reclaim-old", start + 10.0, page_id=reclaim_page, queue_id="q3", tag=41
        )
        reclaim_blocked = self.auth.authorize_write(reclaim_write.write_id, start + 15.0)
        assert reclaim_blocked.allowed
        self.memory.write_page(reclaim_write.page_id, reclaim_write.payload)
        self.auth.mark_write_data_landed(reclaim_write.write_id, start + 15.0)
        self._complete_write(reclaim_write.write_id, start + 22.0)
        reclaim_completion = self._send_completion(
            reclaim_request, "comp-reclaim-old", start + 26.0
        )
        assert isinstance(reclaim_completion, DriverCompletion)
        self.memory.checkpoint(reclaim_page)
        self.auth.page_states[reclaim_page] = PageState.RECLAIMED
        self.memory.fill_pattern(reclaim_page, 0xCC)
        self.event(start + 35.0, "memory_reclaim", "page reclaimed after old request completed", pageId=reclaim_page)
        drain_at = start + 80.0
        outstanding = self.auth.begin_drain(migration.migration_id, drain_at)
        self.event(drain_at, "drain_begin", "old generation stops accepting new DMA; outstanding requests tracked", outstanding=outstanding)

        ambiguous_page = 21
        self.auth.quarantine_page(
            ambiguous_page,
            NARRATIVE_DEVICE,
            OLD_VM,
            migration.old_generation,
            "lost write acknowledgement before migration fence",
            drain_at + 100.0,
            digest_before=self.memory.digest(ambiguous_page),
        )
        self.memory.write_page(ambiguous_page, self._write_payload(66, self.config.page_size))
        self.event(drain_at + 100.0, "page_quarantine", "ambiguous page removed from new mapping and isolated", pageId=ambiguous_page)

        new_generation = self.auth.allocate_new_generation(migration.migration_id)
        fence_at = drain_at + 160.0
        migration.phase = MigrationPhase.FENCING
        migration.fence_committed_at_ms = fence_at
        self.auth.install_owner_generation(NARRATIVE_DEVICE, NEW_VM, new_generation, fence_at)
        for page_id in range(self.config.page_count):
            if page_id == ambiguous_page:
                continue
            iova = 0x100000 + page_id * self.config.page_size
            self.auth.map_page(NARRATIVE_DEVICE, new_generation, iova, page_id, NEW_VM)
            self.auth.register_page(page_id, NEW_VM, PageState.OWNED)
        self.auth.page_states[ambiguous_page] = PageState.QUARANTINED
        self.event(fence_at, "iommu_fence", "old domain fenced; new generation mappings installed except quarantined page", newGeneration=new_generation)

        repair_at = fence_at + 120.0
        canonical_digest = self.memory.checkpoint_digest(ambiguous_page)
        current_digest = self.memory.digest(ambiguous_page)
        if current_digest != canonical_digest:
            self.memory.restore_checkpoint(ambiguous_page)
        repaired_digest = self.memory.digest(ambiguous_page)
        self.auth.resolve_quarantine(
            ambiguous_page,
            repair_at,
            digest_after=repaired_digest,
            expected_digest=canonical_digest,
            repaired=True,
            repair_action="restore migration checkpoint and verify digest",
        )
        self.auth.map_page(
            NARRATIVE_DEVICE,
            new_generation,
            0x100000 + ambiguous_page * self.config.page_size,
            ambiguous_page,
            NEW_VM,
        )
        self.event(repair_at, "quarantine_repaired", "quarantined page verified and only then mapped to new VM", pageId=ambiguous_page)

        ready_at = repair_at + 30.0
        self.auth.record_external_host_ready(NARRATIVE_DEVICE, ready_at - 10.0)
        self.auth.publish_device_ready(NARRATIVE_DEVICE, ready_at, proof=True)
        migration.host_ready_reported_at_ms = ready_at - 10.0
        migration.safe_ready_at_ms = ready_at
        migration.phase = MigrationPhase.COMMITTED
        migration.converged_at_ms = ready_at
        self.auth.counters["migrations_committed"] += 1
        self.event(ready_at - 10.0, "host_ready_reported", "host reports device usable by new VM", newVm=NEW_VM)
        self.event(ready_at, "safe_ready", "ownership barrier and quarantine reconciliation complete", migrationId=migration.migration_id)

        new_page = 22
        self.memory.write_page(new_page, self._write_payload(77, 128))
        new_digest_before_late = self.memory.digest(new_page)
        late_at = ready_at + 80.0
        late_verdict = self.auth.authorize_raw_dma(
            device_id=NARRATIVE_DEVICE,
            queue_id="q0",
            owner_vm=OLD_VM,
            ownership_generation=migration.old_generation,
            context_epoch=self.auth.devices[NARRATIVE_DEVICE].context_epoch,
            iova=0x100000 + new_page * self.config.page_size,
            page_id=new_page,
            at_ms=late_at,
            request_id="req-old-late-dma",
            attempt_id="req-old-late-dma#attempt-1",
            payload_bytes=4096,
        )
        if late_verdict.allowed:
            raise AssertionError("late old-generation DMA was allowed after new ready")
        self.memory_mutations_after_ready.append(
            {"atMs": late_at, "pageId": new_page, "accepted": False, "errorCode": late_verdict.error_code, "faultId": late_verdict.fault_id}
        )
        self.event(late_at, "stale_dma_denied", "late old VM DMA rejected at ownership/IOMMU checkpoint", verdict=late_verdict.to_dict())
        if self.memory.digest(new_page) != new_digest_before_late:
            self.unexpected_memory_writes.append({"pageId": new_page, "atMs": late_at})

        reuse_at = ready_at + 120.0
        new_request = self.auth.submit_request(
            device_id=NARRATIVE_DEVICE,
            queue_id="q0",
            owner_vm=NEW_VM,
            request_id="req-reused-id",
            ownership_generation=new_generation,
            context_epoch=self.auth.devices[NARRATIVE_DEVICE].context_epoch,
            direction="write",
            at_ms=reuse_at,
            timeout_ms=120.0,
            payload_bytes=512,
        )
        new_write = self.auth.add_write(
            new_request,
            "w-new-reused",
            iova=0x100000 + 23 * self.config.page_size,
            page_id=23,
            payload=self._write_payload(88, 512),
            at_ms=reuse_at,
        )
        self._execute_write(new_write.write_id, reuse_at + 2.0)
        self._complete_write(new_write.write_id, reuse_at + 8.0)
        new_completion = self._send_completion(
            new_request, "comp-new-reused-ok", reuse_at + 12.0
        )
        assert isinstance(new_completion, DriverCompletion)
        self.new_request_results[new_request.request_id] = new_completion
        stale_reuse_completion = self._send_completion(
            new_request,
            "comp-old-reused-id",
            reuse_at + 20.0,
            owner_vm=OLD_VM,
            generation=migration.old_generation,
            attempt_id="req-reused-id#attempt-old",
        )
        assert not isinstance(stale_reuse_completion, DriverCompletion)
        self.event(
            reuse_at + 20.0,
            "completion_generation_fence",
            "old completion reusing request number cannot overwrite new request result",
            newOutcome=new_completion.outcome.value,
            rejectedCode=stale_reuse_completion.error_code if hasattr(stale_reuse_completion, "error_code") else None,
        )

        reclaim_late_page = reclaim_page
        self.memory.write_page(reclaim_late_page, self._write_payload(91, 256))
        reclaim_digest = self.memory.digest(reclaim_late_page)
        second_late = self.auth.authorize_raw_dma(
            device_id=NARRATIVE_DEVICE,
            queue_id="q3",
            owner_vm=OLD_VM,
            ownership_generation=migration.old_generation,
            context_epoch=self.auth.devices[NARRATIVE_DEVICE].context_epoch,
            iova=0x100000 + reclaim_late_page * self.config.page_size,
            page_id=reclaim_late_page,
            at_ms=ready_at + 180.0,
            request_id="req-old-reclaim-late",
            payload_bytes=4096,
        )
        assert not second_late.allowed
        self.memory_mutations_after_ready.append(
            {"atMs": ready_at + 180.0, "pageId": reclaim_late_page, "accepted": False,
             "errorCode": second_late.error_code, "faultId": second_late.fault_id}
        )
        self.event(ready_at + 180.0, "reclaim_stale_write_denied", "old data injection into reclaimed page blocked", verdict=second_late.to_dict())
        if self.memory.digest(reclaim_late_page) != reclaim_digest:
            self.unexpected_memory_writes.append({"pageId": reclaim_late_page, "atMs": ready_at + 180.0})

    def _run_unaffected_io(self) -> None:
        t0 = 2300.0
        request = self.auth.submit_request(
            device_id=UNAFECTED_DEVICE,
            queue_id="u0",
            owner_vm="vm-other",
            request_id="req-unaffected-ok",
            ownership_generation=1,
            context_epoch=0,
            direction="write",
            at_ms=t0,
            timeout_ms=120.0,
            payload_bytes=1024,
        )
        write = self.auth.add_write(
            request,
            "w-unaffected-ok",
            iova=0x300000,
            page_id=self.config.page_count - 1,
            payload=self._write_payload(123, 1024),
            at_ms=t0,
        )
        verdict = self.auth.authorize_write(write.write_id, t0 + 1)
        assert verdict.allowed
        self.memory.write_page(write.page_id, write.payload)
        self.auth.mark_write_data_landed(write.write_id, t0 + 1)
        self._complete_write(write.write_id, t0 + 5)
        completion = self._send_completion(request, "comp-unaffected-ok", t0 + 8, queue_id="u0", owner_vm="vm-other")
        assert isinstance(completion, DriverCompletion) and completion.outcome == RequestState.SUCCEEDED
        self.event(t0 + 8, "unaffected_io", "unmigrated device completes normal I/O", deviceId=UNAFECTED_DEVICE)

    def report(self) -> dict[str, Any]:
        migration_reports = [item.to_dict() for item in self.auth.migrations.values()]
        recovery_latencies = [
            item.recovery_latency_ms()
            for item in self.auth.migrations.values()
            if item.recovery_latency_ms() is not None
        ]
        return {
            "success": self._structural_success(),
            "timeline": self.timeline,
            "faults": [fault.to_dict() for fault in self.auth.fault_history],
            "driverCompletions": [item.to_dict() for item in self.auth.driver_completions],
            "migrations": migration_reports,
            "quarantines": [item.to_dict() for item in self.auth.quarantines.values()],
            "counters": dict(self.auth.counters),
            "memory": self.budget.snapshot(),
            "lateDmaAttempts": self.memory_mutations_after_ready,
            "unexpectedMemoryWrites": self.unexpected_memory_writes,
            "driverStarts": self.driver_start_after_early_completion,
            "newRequestResults": {key: value.to_dict() for key, value in self.new_request_results.items()},
            "maxRecoveryLatencyMs": max(recovery_latencies, default=0.0),
            "recoveryDeadlineMs": self.config.recovery_deadline_ms,
            "config": asdict(self.config),
        }

    def _structural_success(self) -> bool:
        if self.unexpected_memory_writes:
            return False
        if any(item["accepted"] for item in self.memory_mutations_after_ready):
            return False
        if self.auth.counters.get("duplicate_driver_completions_suppressed", 0) < 1:
            return False
        if self.auth.counters.get("fault:" + FaultCode.STALE_GENERATION_DMA, 0) < 2:
            return False
        if self.auth.counters.get("fault:" + FaultCode.EARLY_COMPLETION_HELD, 0) < 2:
            return False
        if self.auth.counters.get("pages_quarantined", 0) < 1 or self.auth.counters.get("pages_released_repaired", 0) < 1:
            return False
        if self.auth.counters.get("migrations_rolled_back", 0) < 1 or self.auth.counters.get("migrations_committed", 0) < 1:
            return False
        if self.auth.budget.rejections != 0:
            return False
        return True


def build_narrative_report(seed: int = 7) -> dict[str, Any]:
    return NarrativeWorld(CampaignConfig(seed=seed, io_count=256)).run()
