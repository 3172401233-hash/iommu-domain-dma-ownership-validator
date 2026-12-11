"""Command-line interface for the DMA ownership validator."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .acceptance import run_acceptance
from .legacy import run_legacy_incident
from .scenario import build_narrative_report


def _parse_seeds(value: str) -> tuple[int, ...]:
    return tuple(int(item.strip()) for item in value.split(",") if item.strip())


def _print_narrative(report: dict) -> None:
    print("IOMMU DMA 所有权剧情验证")
    print(f"结论: {'PASS' if report['success'] else 'FAIL'}")
    print(f"最大恢复延迟: {report['maxRecoveryLatencyMs']:.3f} ms / 上限 {report['recoveryDeadlineMs']:.1f} ms")
    print(f"迟到 DMA 尝试: {len(report['lateDmaAttempts'])}；意外内存写入: {len(report['unexpectedMemoryWrites'])}")
    print(f"驱动完成数: {len(report['driverCompletions'])}；重复结果抑制: {report['counters'].get('duplicate_driver_completions_suppressed', 0)}")
    print(f"隔离页面: 进入 {report['counters'].get('pages_quarantined', 0)}，修复释放 {report['counters'].get('pages_released_repaired', 0)}")
    print("故障代码:")
    for code, count in sorted(
        (code, report["counters"].get(f"fault:{code}", 0))
        for code in {fault["code"] for fault in report["faults"]}
    ):
        print(f"  - {code}: {count}")


def _print_acceptance(report: dict) -> None:
    print("IOMMU DMA 所有权验收战役")
    print(f"结论: {report['status']} ({report['passedGateCount']}/{report['gateCount']} gates passed)")
    if report["failedGateIds"]:
        print("失败闸门:")
        for gate_id in report["failedGateIds"]:
            print(f"  - {gate_id}")
    narrative = report["narrativeSummary"]
    print(f"剧情成功: {narrative['success']}；最大恢复: {narrative['maxRecoveryLatencyMs']:.3f} ms")
    print("性能 SLO:")
    for item in report["performance"]:
        print(
            f"  seed={item['seed']} io={item['ioCount']} "
            f"吞吐比={item['throughputRatio']:.4f} "
            f"P99比={item['p99Ratio']:.4f} "
            f"未迁移吞吐比={item['unaffectedThroughputRatio']:.4f} "
            f"未迁移P99比={item['unaffectedP99Ratio']:.4f}"
        )
    legacy = report["legacy"]["pathologies"]
    print(
        "旧协议负对照: "
        f"stale={legacy['staleWritesAfterReady']}, early={legacy['earlyDriverStarts']}, "
        f"dup={legacy['duplicateCompletions']}, overwrite={legacy['resultOverwrites']}, "
        f"quarantineMiss={legacy['unquarantinedAmbiguousPages']}"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="iommu-dma-ownership-validator",
        description="Deterministic validator for IOMMU DMA ownership across migration, reset, retry, and reclaim races.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    demo = subparsers.add_parser("demo", help="run the Chinese narrative incident")
    demo.add_argument("--seed", type=int, default=7)
    demo.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    demo.add_argument("--out", type=Path, help="write JSON report to this path")

    acceptance = subparsers.add_parser("acceptance", help="run all safety, SLO, memory-budget, and negative-control gates")
    acceptance.add_argument("--seeds", type=str, default="7,42,101", help="comma-separated deterministic seeds")
    acceptance.add_argument("--io-count", type=int, default=512)
    acceptance.add_argument("--json", action="store_true", help="emit the full JSON report to stdout")
    acceptance.add_argument("--out", type=Path, help="write the full JSON report to this path")

    legacy = subparsers.add_parser("legacy", help="run the naive-protocol negative control")
    legacy.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "demo":
        report = build_narrative_report(args.seed)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            _print_narrative(report)
        return 0 if report["success"] else 1
    if args.command == "legacy":
        report = run_legacy_incident()
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f"旧协议负对照通过: {report['passedNegativeControl']}")
            print(json.dumps(report["pathologies"], ensure_ascii=False, indent=2))
        return 0 if report["passedNegativeControl"] else 1
    if args.command == "acceptance":
        report = run_acceptance(seeds=_parse_seeds(args.seeds), io_count=args.io_count, output=args.out)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            _print_acceptance(report)
            if args.out:
                print(f"报告已写入: {args.out}")
        return 0 if report["success"] else 1
    parser.error(f"unknown command {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
