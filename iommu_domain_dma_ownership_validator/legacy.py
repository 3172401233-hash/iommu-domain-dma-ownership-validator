"""Naive ordering replay that reproduces the original incident pathologies."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any


@dataclass
class LegacyCompletion:
    request_id: str
    result: str
    attempt_id: str
    at_ms: float
    owner_vm: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "requestId": self.request_id,
            "result": self.result,
            "attemptId": self.attempt_id,
            "atMs": self.at_ms,
            "ownerVm": self.owner_vm,
        }


@dataclass
class LegacyIncident:
    seed: int = 7
    page_size: int = 4096
    pages: dict[int, bytearray] = field(default_factory=dict)
    completions: list[LegacyCompletion] = field(default_factory=list)
    latest_results: dict[str, str] = field(default_factory=dict)
    driver_starts: list[dict[str, Any]] = field(default_factory=list)
    timeline: list[dict[str, Any]] = field(default_factory=list)
    stale_writes_after_ready: list[dict[str, Any]] = field(default_factory=list)
    early_starts: list[dict[str, Any]] = field(default_factory=list)
    duplicate_completions: list[dict[str, Any]] = field(default_factory=list)
    overwrites: list[dict[str, Any]] = field(default_factory=list)
    unquarantined_pages: list[int] = field(default_factory=list)
    denied_dma: int = 0
    attributable_faults: int = 0

    def __post_init__(self) -> None:
        if not self.pages:
            self.pages = {page_id: bytearray(self.page_size) for page_id in range(64)}

    def digest(self, page_id: int) -> str:
        return hashlib.sha256(bytes(self.pages[page_id])).hexdigest()

    def pattern(self, tag: int) -> bytes:
        return bytes((tag + index * 11) & 0xFF for index in range(self.page_size))

    def log(self, at_ms: float, kind: str, message: str, **details: Any) -> None:
        self.timeline.append({"atMs": at_ms, "kind": kind, "message": message, "details": details})

    def naive_write(self, page_id: int, payload: bytes, at_ms: float, *, generation: int) -> None:
        before = self.digest(page_id)
        self.pages[page_id][: len(payload)] = payload
        after = self.digest(page_id)
        self.stale_writes_after_ready.append(
            {
                "atMs": at_ms,
                "pageId": page_id,
                "oldGeneration": generation,
                "beforeDigest": before,
                "afterDigest": after,
                "silent": True,
                "errorCode": None,
            }
        )
        self.log(at_ms, "silent_dma_write", "naive DMA path accepts stale write", pageId=page_id, generation=generation)

    def deliver(self, request_id: str, result: str, attempt_id: str, at_ms: float, owner_vm: str) -> None:
        self.completions.append(
            LegacyCompletion(request_id, result, attempt_id, at_ms, owner_vm)
        )
        previous = self.latest_results.get(request_id)
        self.latest_results[request_id] = result
        if previous is not None and previous != result:
            self.overwrites.append(
                {"requestId": request_id, "previousResult": previous, "newResult": result, "atMs": at_ms}
            )
        self.log(at_ms, "completion_delivered", "naive completion broker delivers without generation/dedupe fence", requestId=request_id, result=result)

    def run(self) -> "LegacyIncident":
        old_payload = self.pattern(0x01)
        new_payload = self.pattern(0x77)
        self.pages[30][:] = old_payload
        self.pages[31][:] = old_payload

        self.log(100.0, "migration_start", "legacy migration starts but fence ordering is not enforced")
        self.log(200.0, "host_ready", "host reports device usable by new VM before old DMA drain proof")
        self.pages[30][: len(new_payload)] = new_payload
        self.log(210.0, "page_reclaim", "page 30 reclaimed and assigned to new VM")
        self.naive_write(30, old_payload, 260.0, generation=1)

        self.pages[31][: len(new_payload)] = new_payload
        self.log(300.0, "page_reclaim", "page 31 reclaimed after normal reclaim")
        self.naive_write(31, self.pattern(0x02), 340.0, generation=1)

        write_end_at = 450.0
        self.log(400.0, "early_completion", "device reports invalidation/request complete while writes remain open")
        self.deliver("req-early-barrier", "ok", "attempt-1", 400.0, "vm-new")
        self.driver_starts.append(
            {"requestId": "new-transfer-after-early", "startedAtMs": 401.0, "writeEndAtMs": write_end_at}
        )
        self.early_starts.append({"atMs": 401.0, "beforeWriteEnd": True, "requestId": "new-transfer-after-early"})
        self.log(401.0, "driver_start", "new driver starts transfer before underlying writes finish")
        self.log(write_end_at, "write_end", "open writes finish after premature completion")

        self.log(500.0, "timeout", "request req-duplicate times out")
        self.deliver("req-duplicate", "ok", "attempt-2", 560.0, "vm-old")
        self.deliver("req-duplicate", "ok", "attempt-1-late", 600.0, "vm-old")
        duplicate_count = sum(item.request_id == "req-duplicate" for item in self.completions) - 1
        self.duplicate_completions.append({"requestId": "req-duplicate", "extraCompletions": duplicate_count})

        self.deliver("req-shared-id", "NEW_RESULT", "new-attempt", 700.0, "vm-new")
        self.deliver("req-shared-id", "OLD_RESULT", "old-attempt", 720.0, "vm-old")

        self.unquarantined_pages.append(32)
        self.log(800.0, "reclaim_without_quarantine", "ambiguous page 32 is delivered to new VM without drain proof")
        return self

    def passed_negative_control(self) -> bool:
        return (
            len(self.stale_writes_after_ready) >= 2
            and len(self.early_starts) >= 1
            and sum(item["extraCompletions"] for item in self.duplicate_completions) >= 1
            and len(self.overwrites) >= 1
            and len(self.unquarantined_pages) >= 1
            and self.denied_dma == 0
            and self.attributable_faults == 0
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": "legacy",
            "seed": self.seed,
            "passedNegativeControl": self.passed_negative_control(),
            "pathologies": {
                "staleWritesAfterReady": len(self.stale_writes_after_ready),
                "silentStaleWrites": len(self.stale_writes_after_ready),
                "earlyDriverStarts": len(self.early_starts),
                "duplicateCompletions": sum(item["extraCompletions"] for item in self.duplicate_completions),
                "resultOverwrites": len(self.overwrites),
                "unquarantinedAmbiguousPages": len(self.unquarantined_pages),
                "deniedDma": self.denied_dma,
                "attributableFaults": self.attributable_faults,
            },
            "staleWritesAfterReady": self.stale_writes_after_ready,
            "earlyStarts": self.early_starts,
            "duplicateCompletions": self.duplicate_completions,
            "overwrites": self.overwrites,
            "unquarantinedPages": self.unquarantined_pages,
            "completions": [item.to_dict() for item in self.completions],
            "timeline": self.timeline,
        }


def run_legacy_incident(seed: int = 7) -> dict[str, Any]:
    return LegacyIncident(seed=seed).run().to_dict()
