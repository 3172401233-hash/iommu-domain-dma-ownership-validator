import unittest

from iommu_domain_dma_ownership_validator.legacy import run_legacy_incident


class LegacyNegativeControlTest(unittest.TestCase):
    def test_legacy_reproduces_all_target_pathologies(self) -> None:
        report = run_legacy_incident(7)
        pathologies = report["pathologies"]
        self.assertTrue(report["passedNegativeControl"])
        self.assertGreaterEqual(pathologies["staleWritesAfterReady"], 2)
        self.assertGreaterEqual(pathologies["silentStaleWrites"], 2)
        self.assertGreaterEqual(pathologies["earlyDriverStarts"], 1)
        self.assertGreaterEqual(pathologies["duplicateCompletions"], 1)
        self.assertGreaterEqual(pathologies["resultOverwrites"], 1)
        self.assertGreaterEqual(pathologies["unquarantinedAmbiguousPages"], 1)
        self.assertEqual(pathologies["deniedDma"], 0)
        self.assertEqual(pathologies["attributableFaults"], 0)

    def test_legacy_stale_write_changes_page_digest(self) -> None:
        report = run_legacy_incident(7)
        stale = report["staleWritesAfterReady"][0]
        self.assertNotEqual(stale["beforeDigest"], stale["afterDigest"])
        self.assertIsNone(stale["errorCode"])


if __name__ == "__main__":
    unittest.main()
