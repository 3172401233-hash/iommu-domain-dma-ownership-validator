import unittest

from iommu_domain_dma_ownership_validator.models import (
    CompletionEvent,
    DriverCompletion,
    FaultCode,
    RequestState,
)
from iommu_domain_dma_ownership_validator.ownership import OwnershipAuthority


class CompletionExactlyOnceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.auth = OwnershipAuthority()
        self.auth.register_device("dev-0", "vm-old", generation=1, context_epoch=0)
        self.auth.map_page("dev-0", 1, 0x1000, 0, "vm-old")

    def completion(self, request, completion_id: str, at_ms: float, *, attempt_id: str | None = None) -> CompletionEvent:
        return CompletionEvent(
            completion_id=completion_id,
            device_id=request.key.device_id,
            queue_id=request.key.queue_id,
            owner_vm=request.key.owner_vm,
            request_id=request.request_id,
            ownership_generation=request.ownership_generation,
            context_epoch=request.context_epoch,
            attempt_id=attempt_id or request.active_attempt_id or "",
            at_ms=at_ms,
        )

    def prepare_write(self, request, write_id: str, at_ms: float) -> None:
        write = self.auth.add_write(
            request,
            write_id,
            iova=0x1000,
            page_id=0,
            payload=b"dma-data",
            at_ms=at_ms,
        )
        verdict = self.auth.authorize_write(write_id, at_ms + 1.0)
        self.assertTrue(verdict.allowed, verdict.message)
        self.auth.mark_write_data_landed(write_id, at_ms + 2.0)

    def test_early_completion_is_held_until_write_barrier(self) -> None:
        request = self.auth.submit_request(
            device_id="dev-0",
            queue_id="q0",
            owner_vm="vm-old",
            request_id="early",
            ownership_generation=1,
            context_epoch=0,
            direction="write",
            at_ms=0.0,
            timeout_ms=100.0,
            payload_bytes=8,
        )
        self.prepare_write(request, "w-early", 1.0)
        held = self.auth.record_completion(self.completion(request, "c-early", 4.0))
        self.assertEqual(held.error_code, FaultCode.EARLY_COMPLETION_HELD)
        self.assertEqual(request.state, RequestState.HELD_COMPLETION)

        self.auth.complete_write("w-early", 5.0)
        self.assertIsNotNone(request.driver_completion)
        self.assertEqual(request.driver_completion.outcome, RequestState.SUCCEEDED)
        self.assertEqual(request.driver_completion.at_ms, 5.0)
        self.assertEqual(len(self.auth.driver_completions), 1)

    def test_duplicate_completion_id_and_late_result_do_not_redeliver(self) -> None:
        request = self.auth.submit_request(
            device_id="dev-0",
            queue_id="q0",
            owner_vm="vm-old",
            request_id="dup",
            ownership_generation=1,
            context_epoch=0,
            direction="write",
            at_ms=0.0,
            timeout_ms=100.0,
            payload_bytes=8,
        )
        self.prepare_write(request, "w-dup", 1.0)
        self.auth.complete_write("w-dup", 3.0)
        first = self.auth.record_completion(self.completion(request, "c-ok", 4.0))
        self.assertIsInstance(first, DriverCompletion)

        replay_same_id = self.auth.record_completion(self.completion(request, "c-ok", 5.0))
        self.assertEqual(replay_same_id.error_code, FaultCode.DUPLICATE_COMPLETION)

        late_attempt = self.auth.record_completion(
            self.completion(request, "c-late", 6.0, attempt_id=request.active_attempt_id)
        )
        self.assertIs(late_attempt, first)
        self.assertEqual(len(self.auth.driver_completions), 1)
        self.assertGreaterEqual(self.auth.counters["duplicate_driver_completions_suppressed"], 1)

    def test_timeout_retry_has_one_terminal_completion(self) -> None:
        request = self.auth.submit_request(
            device_id="dev-0",
            queue_id="q0",
            owner_vm="vm-old",
            request_id="retry",
            ownership_generation=1,
            context_epoch=0,
            direction="write",
            at_ms=0.0,
            timeout_ms=80.0,
            payload_bytes=8,
        )
        self.prepare_write(request, "w-attempt-1", 1.0)
        self.auth.complete_write("w-attempt-1", 8.0)
        first_attempt = request.active_attempt_id
        retry_attempt = self.auth.timeout_attempt(request.key, first_attempt, 80.0)

        self.prepare_write(request, "w-attempt-2", 84.0)
        self.auth.complete_write("w-attempt-2", 90.0)
        delivered = self.auth.record_completion(
            self.completion(request, "c-retry-ok", 92.0, attempt_id=retry_attempt.attempt_id)
        )
        self.assertIsInstance(delivered, DriverCompletion)

        late_first = self.auth.record_completion(
            self.completion(request, "c-first-late", 130.0, attempt_id=first_attempt)
        )
        self.assertIs(late_first, delivered)
        logical = [item for item in self.auth.driver_completions if item.request_id == "retry"]
        self.assertEqual(len(logical), 1)
        self.assertEqual(logical[0].attempt_id, retry_attempt.attempt_id)

    def test_old_completion_reusing_new_request_id_is_fenced(self) -> None:
        self.auth.install_owner_generation("dev-0", "vm-new", 2, 10.0)
        self.auth.map_page("dev-0", 2, 0x1000, 0, "vm-new")
        request = self.auth.submit_request(
            device_id="dev-0",
            queue_id="q0",
            owner_vm="vm-new",
            request_id="shared-id",
            ownership_generation=2,
            context_epoch=0,
            direction="write",
            at_ms=20.0,
            timeout_ms=100.0,
            payload_bytes=8,
        )
        self.prepare_write(request, "w-new", 21.0)
        self.auth.complete_write("w-new", 25.0)
        new_result = self.auth.record_completion(self.completion(request, "c-new", 26.0))
        self.assertIsInstance(new_result, DriverCompletion)

        old_event = CompletionEvent(
            completion_id="c-old-reuse",
            device_id="dev-0",
            queue_id="q0",
            owner_vm="vm-old",
            request_id="shared-id",
            ownership_generation=1,
            context_epoch=0,
            attempt_id="old-attempt",
            at_ms=30.0,
            status="error",
            error_code="OLD_RESULT",
        )
        rejected = self.auth.record_completion(old_event)
        self.assertEqual(rejected.error_code, FaultCode.GENERATION_ID_REUSE_COMPLETION)
        self.assertEqual(request.driver_completion.outcome, RequestState.SUCCEEDED)
        self.assertEqual(len(self.auth.driver_completions), 1)

    def test_rollback_rebuilds_generation_and_fences_original_dma(self) -> None:
        migration = self.auth.start_migration("dev-0", "vm-old", "vm-new", 1.0, "m-rollback")
        rolled_back = self.auth.rollback_migration(migration.migration_id, 10.0, reason="checkpoint failure")
        self.assertEqual(rolled_back.phase.value, "rolled_back")
        self.assertEqual(self.auth.devices["dev-0"].owner_vm, "vm-old")
        self.assertGreater(rolled_back.rollback_generation or 0, migration.old_generation)

        stale = self.auth.authorize_raw_dma(
            device_id="dev-0",
            queue_id="q0",
            owner_vm="vm-old",
            ownership_generation=migration.old_generation,
            context_epoch=0,
            iova=0x1000,
            page_id=0,
            at_ms=11.0,
        )
        self.assertFalse(stale.allowed)
        self.assertEqual(stale.error_code, FaultCode.STALE_GENERATION_DMA)

        new_generation = rolled_back.rollback_generation or 2
        self.auth.map_page("dev-0", new_generation, 0x1000, 0, "vm-old")
        current = self.auth.authorize_raw_dma(
            device_id="dev-0",
            queue_id="q0",
            owner_vm="vm-old",
            ownership_generation=new_generation,
            context_epoch=self.auth.devices["dev-0"].context_epoch,
            iova=0x1000,
            page_id=0,
            at_ms=12.0,
        )
        self.assertTrue(current.allowed, current.message)


if __name__ == "__main__":
    unittest.main()
