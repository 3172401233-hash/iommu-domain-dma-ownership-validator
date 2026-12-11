import unittest

from iommu_domain_dma_ownership_validator.bounded import MemoryBudget
from iommu_domain_dma_ownership_validator.errors import ResourceLimitExceeded
from iommu_domain_dma_ownership_validator.memory import PhysicalMemory
from iommu_domain_dma_ownership_validator.models import FaultCode, MemoryLimits, PageState
from iommu_domain_dma_ownership_validator.ownership import OwnershipAuthority


class OwnershipCoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.budget = MemoryBudget()
        self.auth = OwnershipAuthority(MemoryLimits(), self.budget)
        self.memory = PhysicalMemory(8, 4096, self.budget)
        self.auth.register_device("dev-0", "vm-old", generation=1, context_epoch=0)
        self.auth.map_page("dev-0", 1, 0x1000, 0, "vm-old")
        self.memory.fill_pattern(0, 0x11)

    def test_stale_generation_dma_is_explicitly_denied(self) -> None:
        self.auth.install_owner_generation("dev-0", "vm-new", 2, 10.0)
        self.auth.map_page("dev-0", 2, 0x1000, 0, "vm-new")
        before = self.memory.digest(0)

        verdict = self.auth.authorize_raw_dma(
            device_id="dev-0",
            queue_id="q0",
            owner_vm="vm-old",
            ownership_generation=1,
            context_epoch=0,
            iova=0x1000,
            page_id=0,
            at_ms=20.0,
            request_id="old-late",
        )

        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.error_code, FaultCode.STALE_GENERATION_DMA)
        self.assertIsNotNone(verdict.fault_id)
        self.assertEqual(self.memory.digest(0), before)
        self.assertEqual(self.auth.counters["dma_denied"], 1)
        self.assertTrue(any(fault.code == FaultCode.STALE_GENERATION_DMA for fault in self.auth.fault_history))

    def test_current_generation_dma_is_authorized(self) -> None:
        self.auth.install_owner_generation("dev-0", "vm-new", 2, 10.0)
        self.auth.map_page("dev-0", 2, 0x1000, 0, "vm-new")
        verdict = self.auth.authorize_raw_dma(
            device_id="dev-0",
            queue_id="q0",
            owner_vm="vm-new",
            ownership_generation=2,
            context_epoch=0,
            iova=0x1000,
            page_id=0,
            at_ms=12.0,
        )
        self.assertTrue(verdict.allowed, verdict.message)
        self.assertEqual(self.auth.counters["dma_authorized"], 1)

    def test_quarantined_page_is_removed_from_translation(self) -> None:
        record = self.auth.quarantine_page(
            0, "dev-0", "vm-old", 1, "ambiguous drain", 5.0
        )
        self.assertEqual(record.state, "quarantined")
        verdict = self.auth.authorize_raw_dma(
            device_id="dev-0",
            queue_id="q0",
            owner_vm="vm-old",
            ownership_generation=1,
            context_epoch=0,
            iova=0x1000,
            page_id=0,
            at_ms=6.0,
        )
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.error_code, FaultCode.PAGE_QUARANTINED)
        self.assertEqual(self.auth.page_states[0], PageState.QUARANTINED)

    def test_unresolved_quarantine_fails_closed(self) -> None:
        self.auth.quarantine_page(0, "dev-0", "vm-old", 1, "unknown write", 1.0)
        with self.assertRaises(Exception):
            self.auth.resolve_quarantine(
                0,
                2.0,
                digest_after="actual",
                expected_digest="expected",
                repaired=False,
            )
        self.assertIn(0, self.auth.quarantines)

    def test_quarantine_count_has_hard_cap(self) -> None:
        limits = MemoryLimits(max_quarantined_pages=1)
        auth = OwnershipAuthority(limits, MemoryBudget(limits))
        auth.register_device("dev-cap", "vm-old")
        auth.quarantine_page(0, "dev-cap", "vm-old", 1, "first", 1.0)
        with self.assertRaises(ResourceLimitExceeded):
            auth.quarantine_page(1, "dev-cap", "vm-old", 1, "second", 2.0)
        snapshot = auth.budget.snapshot()
        self.assertEqual(snapshot["categories"]["quarantined_pages"]["peakCount"], 1)
        self.assertGreaterEqual(snapshot["rejections"], 1)

    def test_migration_state_count_has_hard_cap(self) -> None:
        limits = MemoryLimits(max_migration_states=1)
        auth = OwnershipAuthority(limits, MemoryBudget(limits))
        auth.register_device("dev-mig", "vm-old")
        auth.start_migration("dev-mig", "vm-old", "vm-new", 1.0, "m-1")
        with self.assertRaises(ResourceLimitExceeded):
            auth.start_migration("dev-mig", "vm-old", "vm-new", 2.0, "m-2")

    def test_unknown_completion_is_attributed(self) -> None:
        from iommu_domain_dma_ownership_validator.models import CompletionEvent

        result = self.auth.record_completion(
            CompletionEvent(
                completion_id="c-unknown",
                device_id="dev-0",
                queue_id="q0",
                owner_vm="vm-old",
                request_id="missing",
                ownership_generation=1,
                context_epoch=0,
                attempt_id="a1",
                at_ms=1.0,
            )
        )
        self.assertEqual(result.error_code, FaultCode.UNKNOWN_COMPLETION)
        self.assertTrue(result.fault_id)


if __name__ == "__main__":
    unittest.main()
