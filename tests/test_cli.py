import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class CliTest(unittest.TestCase):
    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.run(
            [sys.executable, "-m", "iommu_domain_dma_ownership_validator", *args],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )

    def test_acceptance_cli_passes_small_campaign(self) -> None:
        result = self.run_cli("acceptance", "--seeds", "1", "--io-count", "64")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("结论: PASS", result.stdout)
        self.assertIn("51/51 gates", result.stdout)

    def test_demo_json_cli(self) -> None:
        result = self.run_cli("demo", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["success"])
        self.assertLessEqual(report["maxRecoveryLatencyMs"], 3000.0)

    def test_legacy_cli(self) -> None:
        result = self.run_cli("legacy")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("旧协议负对照通过: True", result.stdout)


if __name__ == "__main__":
    unittest.main()
