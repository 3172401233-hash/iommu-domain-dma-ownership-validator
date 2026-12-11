"""Deterministic event-driven steady-state I/O performance model."""

from __future__ import annotations

import heapq
import random
from dataclasses import asdict
from typing import Any

from .bounded import MemoryBudget
from .memory import PhysicalMemory
from .metrics import DeviceMetrics, fingerprint_report
from .models import (
    CampaignConfig,
    CompletionEvent,
    DriverCompletion,
    IoWorkItem,
    RequestKey,
    SimulationMode,
)
from .ownership import OwnershipAuthority


class PerformanceSimulation:
    def __init__(self, config: CampaignConfig, mode: SimulationMode | str = SimulationMode.SAFE) -> None:
        config.validate()
        self.config = config
        self.mode = SimulationMode(mode)
        self.budget = MemoryBudget()
        self.authority = OwnershipAuthority(None, self.budget)
        self.memory = PhysicalMemory(config.page_count * 2, config.page_size, self.budget)
        self.rng = random.Random(config.seed)
        self.items = self._build_workload()
        self.items_by_sequence = {item.sequence: item for item in self.items}
        self.heap: list[tuple[float, int, str, dict[str, Any]]] = []
        self.event_sequence = 0
        self.now_ms = 0.0
        self.queue_busy_until: dict[tuple[str, str], float] = {}
        self.metrics: dict[str, DeviceMetrics] = {
            "dev-passthrough-0": DeviceMetrics("dev-passthrough-0"),
            "dev-nvme-0": DeviceMetrics("dev-nvme-0"),
        }
        self.trace: list[dict[str, Any]] = []
        self._setup_topology()

    def _build_workload(self) -> list[IoWorkItem]:
        items: list[IoWorkItem] = []
        sequence = 0
        payload_choices = (512, 1024, 2048, 4096)

        def add_device(device_id: str, queue_count: int, total_count: int, start_ms: float) -> None:
            nonlocal sequence
            per_queue, remainder = divmod(total_count, queue_count)
            for queue_index in range(queue_count):
                queue_id = f"q{queue_index}" if device_id.startswith("dev-passthrough") else f"u{queue_index}"
                count = per_queue + (1 if queue_index < remainder else 0)
                current = start_ms + self.rng.uniform(0.0, 4.0)
                for _ in range(count):
                    current += self.config.arrival_interval_ms * self.rng.uniform(0.72, 1.28)
                    service = self.rng.uniform(self.config.service_min_ms, self.config.service_max_ms)
                    payload_bytes = payload_choices[self.rng.randrange(len(payload_choices))]
                    items.append(
                        IoWorkItem(
                            sequence=sequence,
                            device_id=device_id,
                            queue_id=queue_id,
                            submit_at_ms=round(current, 6),
                            payload_bytes=payload_bytes,
                            service_ms=round(service, 6),
                            is_write=self.rng.random() < 0.72,
                            payload_tag=sequence % 251,
                        )
                    )
                    sequence += 1

        add_device(
            "dev-passthrough-0",
            self.config.affected_queues,
            self.config.io_count,
            50.0,
        )
        add_device(
            "dev-nvme-0",
            self.config.unaffected_queues,
            max(128, self.config.io_count // 4),
            70.0,
        )
        items.sort(key=lambda item: (item.submit_at_ms, item.device_id, item.queue_id, item.sequence))
        for reordered_sequence, item in enumerate(items):
            object.__setattr__(item, "sequence", reordered_sequence)
        return items

    def _setup_topology(self) -> None:
        self.authority.register_device(
            "dev-passthrough-0",
            "vm-old",
            generation=1,
            context_epoch=0,
            at_ms=0.0,
        )
        self.authority.register_device(
            "dev-nvme-0",
            "vm-storage",
            generation=1,
            context_epoch=0,
            at_ms=0.0,
        )
        for page_id in range(self.config.page_count):
            iova = 0x100000 + page_id * self.config.page_size
            self.authority.map_page(
                "dev-passthrough-0", 1, iova, page_id, "vm-old"
            )
            other_page = self.config.page_count + page_id
            other_iova = 0x200000 + page_id * self.config.page_size
            self.authority.map_page(
                "dev-nvme-0", 1, other_iova, other_page, "vm-storage"
            )
            self.memory.fill_pattern(page_id, 0xA0 + page_id % 96)
            self.memory.fill_pattern(other_page, 0x40 + page_id % 96)

    def schedule(self, at_ms: float, kind: str, payload: dict[str, Any]) -> None:
        self.event_sequence += 1
        heapq.heappush(self.heap, (float(at_ms), self.event_sequence, kind, payload))

    def payload_bytes_for(self, item: IoWorkItem) -> bytes:
        return bytes((item.payload_tag + index * 13 + index // 16) & 0xFF for index in range(item.payload_bytes))

    def run(self) -> dict[str, Any]:
        for item in self.items:
            self.schedule(item.submit_at_ms, "submit", {"sequence": item.sequence})
        while self.heap:
            at_ms, _sequence, kind, payload = heapq.heappop(self.heap)
            self.now_ms = at_ms
            self._handle(kind, payload)
        affected = self.metrics["dev-passthrough-0"].to_dict()
        unaffected = self.metrics["dev-nvme-0"].to_dict()
        report: dict[str, Any] = {
            "mode": self.mode.value,
            "config": {
                key: value
                for key, value in asdict(self.config).items()
                if key not in {"throughput_floor", "p99_ceiling", "unaffected_throughput_floor", "unaffected_p99_ceiling"}
            },
            "devices": {
                "dev-passthrough-0": affected,
                "dev-nvme-0": unaffected,
            },
            "counters": dict(self.authority.counters),
            "memory": self.budget.snapshot(),
            "authority": self.authority.snapshot(),
            "traceEvents": len(self.trace),
        }
        report["fingerprint"] = fingerprint_report(report)
        return report

    def _handle(self, kind: str, payload: dict[str, Any]) -> None:
        if kind == "submit":
            self._handle_submit(self.items_by_sequence[payload["sequence"]])
        elif kind == "execute_write":
            self._handle_execute(payload["sequence"])
        elif kind == "write_barrier":
            self.authority.complete_write(payload["write_id"], self.now_ms, success=True)
        elif kind == "device_completion":
            self._handle_completion(payload["sequence"], payload["completion_id"])
        else:
            raise ValueError(f"unknown event kind {kind}")

    def _handle_submit(self, item: IoWorkItem) -> None:
        metrics = self.metrics[item.device_id]
        metrics.submitted += 1
        device = self.authority.devices[item.device_id]
        request = self.authority.submit_request(
            device_id=item.device_id,
            queue_id=item.queue_id,
            owner_vm=device.owner_vm,
            request_id=f"req-{item.sequence:06d}",
            ownership_generation=device.generation,
            context_epoch=device.context_epoch,
            direction="write" if item.is_write else "read",
            at_ms=self.now_ms,
            timeout_ms=self.config.timeout_ms,
            payload_bytes=item.payload_bytes,
        )
        if item.device_id == "dev-passthrough-0":
            page_id = item.sequence % self.config.page_count
            iova = 0x100000 + page_id * self.config.page_size
        else:
            page_id = self.config.page_count + item.sequence % self.config.page_count
            iova = 0x200000 + (item.sequence % self.config.page_count) * self.config.page_size
        write_id = f"w-{item.sequence:06d}"
        self.authority.add_write(
            request,
            write_id,
            iova=iova,
            page_id=page_id,
            payload=self.payload_bytes_for(item),
            at_ms=self.now_ms,
        )
        queue_key = (item.device_id, item.queue_id)
        busy_until = self.queue_busy_until.get(queue_key, 0.0)
        overhead = 0.0 if self.mode == SimulationMode.BASELINE else self.config.ownership_overhead_ms
        start_at = max(self.now_ms, busy_until) + overhead
        self.queue_busy_until[queue_key] = start_at + item.service_ms
        self.schedule(start_at, "execute_write", {"sequence": item.sequence})

    def _handle_execute(self, sequence: int) -> None:
        item = self.items_by_sequence[sequence]
        write_id = f"w-{sequence:06d}"
        verdict = self.authority.authorize_write(write_id, self.now_ms)
        if not verdict.allowed:
            raise RuntimeError(
                f"steady-state DMA was denied in {self.mode.value}: {verdict.error_code} {verdict.message}"
            )
        write = self.authority.writes[write_id]
        self.memory.write_page(write.page_id, write.payload)
        self.authority.mark_write_data_landed(write_id, self.now_ms)
        self.schedule(
            self.now_ms + item.service_ms * 0.35,
            "write_barrier",
            {"write_id": write_id},
        )
        self.schedule(
            self.now_ms + item.service_ms,
            "device_completion",
            {"sequence": sequence, "completion_id": f"comp-{sequence:06d}"},
        )

    def _handle_completion(self, sequence: int, completion_id: str) -> None:
        item = self.items_by_sequence[sequence]
        owner_vm = self.authority.devices[item.device_id].owner_vm
        key = RequestKey(item.device_id, item.queue_id, owner_vm, f"req-{sequence:06d}")
        request = self.authority.requests[key]
        event = CompletionEvent(
            completion_id=completion_id,
            device_id=item.device_id,
            queue_id=item.queue_id,
            owner_vm=request.key.owner_vm,
            request_id=request.request_id,
            ownership_generation=request.ownership_generation,
            context_epoch=request.context_epoch,
            attempt_id=request.active_attempt_id or "",
            at_ms=self.now_ms,
            status="ok",
        )
        result = self.authority.record_completion(event)
        if not isinstance(result, DriverCompletion):
            raise RuntimeError(f"steady-state completion failed: {result}")
        metrics = self.metrics[item.device_id]
        metrics.delivered += 1
        metrics.add_latency(self.now_ms - item.submit_at_ms, item.submit_at_ms, self.now_ms)


def run_performance(config: CampaignConfig | None = None, mode: SimulationMode | str = SimulationMode.SAFE) -> dict[str, Any]:
    return PerformanceSimulation(config or CampaignConfig(), mode).run()
