import unittest

from iommu_domain_dma_ownership_validator.bounded import MemoryBudget
from iommu_domain_dma_ownership_validator.errors import ResourceLimitExceeded
from iommu_domain_dma_ownership_validator.models import FaultCode, MemoryLimits
from iommu_domain_dma_ownership_validator.ownership import OwnershipAuthority


class InvalidationBarrierTest(unittest.TestCase):
    def setUp(self) -> None:
        self.auth = OwnershipAuthority()
        self.auth.register_device("dev-0", "vm-old", generation=1)
        self.auth.map_page("dev-0", 1, 0x1000, 0, "vm-old")
        self.request = self.auth.submit_request(
            device_id="dev-0",
            queue_id="q0",
            owner_vm="vm-old",
            request_id="req-inv",
            ownership_generation=1,
            context_epoch=0,
            direction="write",
            at_ms=0.0,
            timeout_ms=100.0,
            payload_bytes=4,
        )
        self.write = self.auth.add_write(
            self.request,
            "w-inv",
            iova=0x1000,
            page_id=0,
            payload=b"data",
            at_ms=1.0,
        )
        verdict = self.auth.authorize_write("w-inv", 2.0)
        self.assertTrue(verdict.allowed)
        self.auth.mark_write_data_landed("w-inv", 3.0)

    def test_early_invalidation_completion_waits_for_write_barrier(self) -> None:
        inv = self.auth.create_invalidation(
            "dev-0",
            "IOTLB",
            4.0,
            associated_write_ids=["w-inv"],
        )
        early = self.auth.record_invalidation_completion(inv.invalidation_id, "inv-c1", 5.0, early=True)
        self.assertFalse(early.allowed)
        self.assertEqual(early.error_code, FaultCode.EARLY_COMPLETION_HELD)
        self.assertEqual(inv.state.value, "barrier_wait")

        self.auth.complete_write("w-inv", 9.0)
        self.assertEqual(inv.state.value, "complete")
        self.assertEqual(inv.completed_at_ms, 9.0)
        self.assertNotIn(inv.invalidation_id, self.auth.invalidations)

    def test_duplicate_invalidation_completion_is_suppressed(self) -> None:
        inv = self.auth.create_invalidation("dev-0", "DEVICE_CONTEXT", 1.0)
        first = self.auth.record_invalidation_completion(inv.invalidation_id, "inv-done", 2.0)
        self.assertTrue(first.allowed)
        replay = self.auth.record_invalidation_completion(inv.invalidation_id, "inv-done", 3.0)
        self.assertFalse(replay.allowed)
        self.assertEqual(replay.error_code, FaultCode.DUPLICATE_COMPLETION)

    def test_pending_invalidation_count_has_hard_cap(self) -> None:
        limits = MemoryLimits(max_pending_invalidations=1)
        auth = OwnershipAuthority(limits, MemoryBudget(limits))
        auth.register_device("dev-cap", "vm-old")
        auth.create_invalidation("dev-cap", "IOTLB", 1.0)
        with self.assertRaises(ResourceLimitExceeded):
            auth.create_invalidation("dev-cap", "IOTLB", 2.0)


if __name__ == "__main__":
    unittest.main()
