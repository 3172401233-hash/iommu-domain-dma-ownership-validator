import unittest

from iommu_domain_dma_ownership_validator.acceptance import narrative_gates
from iommu_domain_dma_ownership_validator.scenario import build_narrative_report


class NarrativeAcceptanceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.report = build_narrative_report(7)
        cls.gates = narrative_gates(cls.report)

    def test_narrative_converges_successfully(self) -> None:
        self.assertTrue(self.report["success"], self.report)
        failed = [gate.gate_id for gate in self.gates if not gate.passed]
        self.assertEqual(failed, [])

    def test_no_old_vm_write_after_new_ready(self) -> None:
        self.assertEqual(self.report["unexpectedMemoryWrites"], [])
        self.assertGreaterEqual(len(self.report["lateDmaAttempts"]), 2)
        self.assertTrue(all(item["accepted"] is False for item in self.report["lateDmaAttempts"]))
        self.assertTrue(all(item["errorCode"] and item["faultId"] for item in self.report["lateDmaAttempts"]))

    def test_recovery_within_three_seconds(self) -> None:
        self.assertLessEqual(self.report["maxRecoveryLatencyMs"], 3000.0)

    def test_exactly_one_completion_per_logical_request(self) -> None:
        keys = [
            (item["deviceId"], item["queueId"], item["ownerVm"], item["requestId"])
            for item in self.report["driverCompletions"]
        ]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertGreaterEqual(self.report["counters"]["duplicate_driver_completions_suppressed"], 2)

    def test_quarantine_repaired_before_new_mapping(self) -> None:
        counters = self.report["counters"]
        self.assertGreaterEqual(counters["pages_quarantined"], 1)
        self.assertGreaterEqual(counters["pages_released_repaired"], 1)
        self.assertEqual(self.report["quarantines"], [])

    def test_required_state_categories_have_limits(self) -> None:
        categories = self.report["memory"]["categories"]
        for category in [
            "pending_invalidations",
            "fault_requests",
            "quarantined_pages",
            "migration_states",
        ]:
            usage = categories[category]
            self.assertIsNotNone(usage["countLimit"], category)
            self.assertLessEqual(usage["peakCount"], usage["countLimit"])
            self.assertLessEqual(usage["count"], usage["countLimit"])
        self.assertEqual(self.report["memory"]["rejections"], 0)

    def test_unmigrated_device_completes(self) -> None:
        unaffected = [
            item
            for item in self.report["driverCompletions"]
            if item["deviceId"] == "dev-nvme-0" and item["outcome"] == "succeeded"
        ]
        self.assertEqual(len(unaffected), 1)

    def test_narrative_is_stable_across_seed_argument(self) -> None:
        other = build_narrative_report(42)
        self.assertTrue(other["success"])
        self.assertEqual(other["maxRecoveryLatencyMs"], self.report["maxRecoveryLatencyMs"])


if __name__ == "__main__":
    unittest.main()
