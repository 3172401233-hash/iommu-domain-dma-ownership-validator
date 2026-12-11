import unittest

from iommu_domain_dma_ownership_validator.engine import run_performance
from iommu_domain_dma_ownership_validator.models import CampaignConfig


class PerformanceSloTest(unittest.TestCase):
    def test_safe_overhead_meets_throughput_and_p99_bounds(self) -> None:
        for seed in (7, 42):
            with self.subTest(seed=seed):
                config = CampaignConfig(seed=seed, io_count=256)
                safe = run_performance(config, "safe")
                baseline = run_performance(config, "baseline")
                safe_device = safe["devices"]["dev-passthrough-0"]
                baseline_device = baseline["devices"]["dev-passthrough-0"]
                throughput_ratio = safe_device["throughputOpsPerSecond"] / baseline_device["throughputOpsPerSecond"]
                p99_ratio = safe_device["p99Ms"] / baseline_device["p99Ms"]

                self.assertEqual(safe_device["submitted"], safe_device["delivered"])
                self.assertEqual(
                    safe["devices"]["dev-nvme-0"]["submitted"],
                    safe["devices"]["dev-nvme-0"]["delivered"],
                )
                self.assertEqual(safe["counters"]["dma_denied"], 0)
                self.assertGreaterEqual(throughput_ratio, config.throughput_floor)
                self.assertLessEqual(p99_ratio, config.p99_ceiling)

    def test_unaffected_device_keeps_normal_performance(self) -> None:
        config = CampaignConfig(seed=101, io_count=192)
        safe = run_performance(config, "safe")
        baseline = run_performance(config, "baseline")
        safe_device = safe["devices"]["dev-nvme-0"]
        baseline_device = baseline["devices"]["dev-nvme-0"]
        throughput_ratio = safe_device["throughputOpsPerSecond"] / baseline_device["throughputOpsPerSecond"]
        p99_ratio = safe_device["p99Ms"] / baseline_device["p99Ms"]
        self.assertGreaterEqual(throughput_ratio, config.unaffected_throughput_floor)
        self.assertLessEqual(p99_ratio, config.unaffected_p99_ceiling)

    def test_same_seed_is_deterministic(self) -> None:
        config = CampaignConfig(seed=20261211, io_count=64)
        first = run_performance(config, "safe")
        second = run_performance(config, "safe")
        self.assertEqual(first["fingerprint"], second["fingerprint"])

    def test_performance_memory_caps_are_respected(self) -> None:
        report = run_performance(CampaignConfig(seed=3, io_count=128), "safe")
        for category, usage in report["memory"]["categories"].items():
            if usage["countLimit"] is not None:
                self.assertLessEqual(usage["peakCount"], usage["countLimit"], category)
            if usage["byteLimit"] is not None:
                self.assertLessEqual(usage["peakBytes"], usage["byteLimit"], category)
        self.assertEqual(report["memory"]["rejections"], 0)


if __name__ == "__main__":
    unittest.main()
