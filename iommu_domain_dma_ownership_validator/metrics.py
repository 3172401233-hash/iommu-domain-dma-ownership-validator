"""Latency and throughput summary helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .bounded import percentile


@dataclass
class DeviceMetrics:
    device_id: str
    submitted: int = 0
    delivered: int = 0
    latency_ms: list[float] | None = None
    first_submit_ms: float | None = None
    last_completion_ms: float | None = None

    def __post_init__(self) -> None:
        if self.latency_ms is None:
            self.latency_ms = []

    def add_latency(self, value_ms: float, submitted_at_ms: float, completed_at_ms: float) -> None:
        assert self.latency_ms is not None
        self.latency_ms.append(max(0.0, value_ms))
        self.first_submit_ms = submitted_at_ms if self.first_submit_ms is None else min(
            self.first_submit_ms, submitted_at_ms
        )
        self.last_completion_ms = completed_at_ms if self.last_completion_ms is None else max(
            self.last_completion_ms, completed_at_ms
        )

    def to_dict(self) -> dict[str, Any]:
        samples = self.latency_ms or []
        span_ms = 0.0
        if self.first_submit_ms is not None and self.last_completion_ms is not None:
            span_ms = max(0.001, self.last_completion_ms - self.first_submit_ms)
        throughput = self.delivered / (span_ms / 1000.0) if span_ms > 0 else 0.0
        return {
            "deviceId": self.device_id,
            "submitted": self.submitted,
            "delivered": self.delivered,
            "throughputOpsPerSecond": round(throughput, 3),
            "p50Ms": round(percentile(samples, 50), 6),
            "p99Ms": round(percentile(samples, 99), 6),
            "maxMs": round(max(samples, default=0.0), 6),
            "sampleCount": len(samples),
            "spanMs": round(span_ms, 6),
        }


def fingerprint_report(report: dict[str, Any]) -> str:
    import hashlib
    import json

    canonical = json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
