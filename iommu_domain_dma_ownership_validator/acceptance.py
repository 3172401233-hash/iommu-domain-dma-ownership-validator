"""Acceptance campaign and deterministic gate evaluation."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .engine import run_performance
from .legacy import run_legacy_incident
from .models import CampaignConfig
from .scenario import build_narrative_report


@dataclass(frozen=True)
class Gate:
    gate_id: str
    name: str
    passed: bool
    expected: str
    actual: Any
    seed: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.gate_id,
            "name": self.name,
            "pass": self.passed,
            "expected": self.expected,
            "actual": self.actual,
            "seed": self.seed,
        }


def gate(
    gate_id: str,
    name: str,
    passed: bool,
    expected: str,
    actual: Any,
    seed: int | None = None,
) -> Gate:
    return Gate(gate_id, name, bool(passed), expected, actual, seed)


def memory_gates(report: dict[str, Any], scope: str, seed: int | None = None) -> list[Gate]:
    gates: list[Gate] = []
    memory = report["memory"]
    for category, usage in memory["categories"].items():
        if usage.get("countLimit") is not None:
            gates.append(
                gate(
                    f"memory-count-{scope}-{category}",
                    f"{scope}: {category} count has a hard upper bound",
                    usage["peakCount"] <= usage["countLimit"] and usage["count"] <= usage["countLimit"],
                    f"peak and current <= {usage['countLimit']}",
                    {"peakCount": usage["peakCount"], "currentCount": usage["count"]},
                    seed,
                )
            )
        if usage.get("byteLimit") is not None:
            gates.append(
                gate(
                    f"memory-bytes-{scope}-{category}",
                    f"{scope}: {category} bytes have a hard upper bound",
                    usage["peakBytes"] <= usage["byteLimit"] and usage["bytes"] <= usage["byteLimit"],
                    f"peak and current bytes <= {usage['byteLimit']}",
                    {"peakBytes": usage["peakBytes"], "currentBytes": usage["bytes"]},
                    seed,
                )
            )
    gates.append(
        gate(
            f"memory-total-{scope}",
            f"{scope}: total modeled memory respects the global cap",
            memory["totalBytes"] <= memory["totalLimitBytes"],
            f"total <= {memory['totalLimitBytes']} bytes",
            {"totalBytes": memory["totalBytes"], "limitBytes": memory["totalLimitBytes"]},
            seed,
        )
    )
    gates.append(
        gate(
            f"memory-no-overflow-{scope}",
            f"{scope}: nominal campaign never exceeds a memory cap",
            memory["rejections"] == 0,
            "rejections == 0",
            {"rejections": memory["rejections"]},
            seed,
        )
    )
    return gates


def narrative_gates(narrative: dict[str, Any]) -> list[Gate]:
    counters = narrative["counters"]
    gates: list[Gate] = []
    gates.append(
        gate(
            "narrative-structural-success",
            "The interleaved narrative converges with all safety counters satisfied",
            narrative["success"],
            "success == true",
            {"success": narrative["success"], "counters": counters},
        )
    )
    gates.append(
        gate(
            "narrative-no-cross-vm-write",
            "No late old-generation DMA mutates a page after the new-VM ready point",
            not narrative["unexpectedMemoryWrites"]
            and all(item["accepted"] is False for item in narrative["lateDmaAttempts"]),
            "zero accepted post-ready old DMA and zero unexpected page mutations",
            {
                "lateAttempts": len(narrative["lateDmaAttempts"]),
                "unexpectedWrites": narrative["unexpectedMemoryWrites"],
            },
        )
    )
    attributable = [fault for fault in narrative["faults"] if not fault.get("attributable", True)]
    gates.append(
        gate(
            "narrative-faults-attributable",
            "Every rejected DMA or protocol fault carries a stable code and fault id",
            len(attributable) == 0
            and counters.get("fault:STALE_GENERATION_DMA_DENIED", 0) >= 2
            and all(item.get("faultId") for item in narrative["lateDmaAttempts"]),
            "all faults attributable; at least two stale DMA denials",
            {
                "faultCount": len(narrative["faults"]),
                "unattributable": len(attributable),
                "staleDenials": counters.get("fault:STALE_GENERATION_DMA_DENIED", 0),
            },
        )
    )
    keys = [
        (item["deviceId"], item["queueId"], item["ownerVm"], item["requestId"])
        for item in narrative["driverCompletions"]
    ]
    gates.append(
        gate(
            "narrative-one-driver-completion-per-request",
            "Reset, timeout retry, replay, and rollback never deliver two results to one request",
            len(keys) == len(set(keys))
            and counters.get("duplicate_driver_completions_suppressed", 0) >= 2
            and counters.get("duplicate_completion_ids", 0) >= 2,
            "unique logical request keys and duplicate events suppressed",
            {
                "driverCompletions": len(keys),
                "uniqueKeys": len(set(keys)),
                "duplicateDriverResultsSuppressed": counters.get(
                    "duplicate_driver_completions_suppressed", 0
                ),
                "duplicateCompletionIds": counters.get("duplicate_completion_ids", 0),
            },
        )
    )
    reused = narrative["newRequestResults"].get("req-reused-id")
    gates.append(
        gate(
            "narrative-new-result-not-overwritten",
            "An old completion reusing a request number cannot overwrite the new VM result",
            bool(reused and reused["outcome"] == "succeeded"),
            "new reused request remains succeeded",
            reused,
        )
    )
    driver_start = narrative["driverStarts"][0] if narrative["driverStarts"] else None
    gates.append(
        gate(
            "narrative-early-barrier-order",
            "New driver transfer starts only after the premature completion is held and writes drain",
            bool(driver_start and driver_start["atMs"] >= driver_start["afterCompletionAtMs"]),
            "driver start >= held barrier completion",
            driver_start,
        )
    )
    gates.append(
        gate(
            "narrative-quarantine-before-delivery",
            "The unprovable page is quarantined, repaired from checkpoint, and only then mapped",
            counters.get("pages_quarantined", 0) >= 1
            and counters.get("pages_released_repaired", 0) >= 1
            and len(narrative["quarantines"]) == 0,
            "one quarantine entered and one repaired/released; no active quarantine left",
            {
                "quarantined": counters.get("pages_quarantined", 0),
                "repaired": counters.get("pages_released_repaired", 0),
                "active": len(narrative["quarantines"]),
            },
        )
    )
    gates.append(
        gate(
            "narrative-recovery-deadline",
            "Fault convergence finishes within 3 seconds",
            narrative["maxRecoveryLatencyMs"] <= narrative["recoveryDeadlineMs"],
            f"max recovery <= {narrative['recoveryDeadlineMs']} ms",
            {"maxRecoveryLatencyMs": narrative["maxRecoveryLatencyMs"]},
        )
    )
    unaffected = next(
        (item for item in narrative["driverCompletions"] if item["deviceId"] == "dev-nvme-0"),
        None,
    )
    gates.append(
        gate(
            "narrative-unaffected-device-io",
            "The unmigrated device continues to complete normal I/O",
            bool(unaffected and unaffected["outcome"] == "succeeded"),
            "unaffected device completion succeeded",
            unaffected,
        )
    )
    gates.extend(memory_gates(narrative, "narrative"))
    return gates


def performance_gates(seed: int, io_count: int) -> list[Gate]:
    config = CampaignConfig(seed=seed, io_count=io_count)
    safe = run_performance(config, "safe")
    baseline = run_performance(config, "baseline")
    safe_affected = safe["devices"]["dev-passthrough-0"]
    baseline_affected = baseline["devices"]["dev-passthrough-0"]
    safe_unaffected = safe["devices"]["dev-nvme-0"]
    baseline_unaffected = baseline["devices"]["dev-nvme-0"]
    throughput_ratio = safe_affected["throughputOpsPerSecond"] / max(
        baseline_affected["throughputOpsPerSecond"], 1e-9
    )
    p99_ratio = safe_affected["p99Ms"] / max(baseline_affected["p99Ms"], 1e-9)
    unaffected_throughput_ratio = safe_unaffected["throughputOpsPerSecond"] / max(
        baseline_unaffected["throughputOpsPerSecond"], 1e-9
    )
    unaffected_p99_ratio = safe_unaffected["p99Ms"] / max(
        baseline_unaffected["p99Ms"], 1e-9
    )
    gates: list[Gate] = []
    gates.append(
        gate(
            f"perf-delivery-{seed}",
            "Every steady-state request is delivered exactly once",
            safe_affected["submitted"] == safe_affected["delivered"]
            and safe_unaffected["submitted"] == safe_unaffected["delivered"]
            and safe["counters"].get("dma_denied", 0) == 0
            and safe["counters"].get("duplicate_driver_completions_suppressed", 0) == 0,
            "submitted == delivered and no denied/duplicate steady-state DMA",
            {
                "affected": [safe_affected["submitted"], safe_affected["delivered"]],
                "unaffected": [safe_unaffected["submitted"], safe_unaffected["delivered"]],
                "denied": safe["counters"].get("dma_denied", 0),
            },
            seed,
        )
    )
    gates.append(
        gate(
            f"perf-throughput-{seed}",
            "Affected-device throughput stays at least 85% of baseline",
            throughput_ratio >= config.throughput_floor,
            f"ratio >= {config.throughput_floor}",
            round(throughput_ratio, 6),
            seed,
        )
    )
    gates.append(
        gate(
            f"perf-p99-{seed}",
            "Affected-device P99 latency increases by at most 10%",
            p99_ratio <= config.p99_ceiling,
            f"ratio <= {config.p99_ceiling}",
            round(p99_ratio, 6),
            seed,
        )
    )
    gates.append(
        gate(
            f"perf-unaffected-throughput-{seed}",
            "Unmigrated device throughput remains within the normal SLO band",
            unaffected_throughput_ratio >= config.unaffected_throughput_floor,
            f"ratio >= {config.unaffected_throughput_floor}",
            round(unaffected_throughput_ratio, 6),
            seed,
        )
    )
    gates.append(
        gate(
            f"perf-unaffected-p99-{seed}",
            "Unmigrated device P99 remains within the normal SLO band",
            unaffected_p99_ratio <= config.unaffected_p99_ceiling,
            f"ratio <= {config.unaffected_p99_ceiling}",
            round(unaffected_p99_ratio, 6),
            seed,
        )
    )
    gates.extend(memory_gates(safe, f"performance-seed-{seed}", seed))
    return gates, {
        "seed": seed,
        "ioCount": io_count,
        "throughputRatio": round(throughput_ratio, 6),
        "p99Ratio": round(p99_ratio, 6),
        "unaffectedThroughputRatio": round(unaffected_throughput_ratio, 6),
        "unaffectedP99Ratio": round(unaffected_p99_ratio, 6),
        "safeAffected": safe_affected,
        "baselineAffected": baseline_affected,
        "safeUnaffected": safe_unaffected,
        "baselineUnaffected": baseline_unaffected,
        "safeFingerprint": safe["fingerprint"],
        "baselineFingerprint": baseline["fingerprint"],
        "memory": safe["memory"],
    }


def run_acceptance(
    seeds: Sequence[int] = (7, 42, 101),
    io_count: int = 512,
    output: str | Path | None = None,
) -> dict[str, Any]:
    narrative = build_narrative_report(7)
    legacy = run_legacy_incident(7)
    gates = narrative_gates(narrative)
    performance_summaries: list[dict[str, Any]] = []
    for seed in seeds:
        performance_gates_result = performance_gates(seed, io_count)
        seed_gates, summary = performance_gates_result
        gates.extend(seed_gates)
        performance_summaries.append(summary)
    gates.append(
        gate(
            "legacy-negative-control",
            "The naive ordering reproduces stale writes, early completion, duplicates, overwrite, and unsafe reuse",
            legacy["passedNegativeControl"],
            "all legacy pathologies positive",
            legacy["pathologies"],
        )
    )
    passed = sum(item.passed for item in gates)
    report = {
        "schema": "iommu-domain-dma-ownership-validator/acceptance/v1",
        "success": passed == len(gates),
        "status": "PASS" if passed == len(gates) else "FAIL",
        "gateCount": len(gates),
        "passedGateCount": passed,
        "failedGateIds": [item.gate_id for item in gates if not item.passed],
        "requirements": {
            "recoveryDeadlineMs": 3000.0,
            "throughputFloor": 0.85,
            "p99IncreaseCeiling": 0.10,
            "requiredMemoryCategories": [
                "pending_invalidations",
                "fault_requests",
                "quarantined_pages",
                "migration_states",
            ],
        },
        "narrativeSummary": {
            "success": narrative["success"],
            "maxRecoveryLatencyMs": narrative["maxRecoveryLatencyMs"],
            "counters": narrative["counters"],
            "faultCodes": {
                code: narrative["counters"].get(f"fault:{code}", 0)
                for code in sorted({fault["code"] for fault in narrative["faults"]})
            },
        },
        "performance": performance_summaries,
        "legacy": legacy,
        "gates": [item.to_dict() for item in gates],
    }
    if output is not None:
        output_path = Path(output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    return report


class AcceptanceCampaign:
    def __init__(
        self,
        seeds: Sequence[int] = (7, 42, 101),
        io_count: int = 512,
        output: str | Path | None = None,
    ) -> None:
        self.seeds = tuple(seeds)
        self.io_count = io_count
        self.output = output

    def run(self) -> dict[str, Any]:
        return run_acceptance(seeds=self.seeds, io_count=self.io_count, output=self.output)
