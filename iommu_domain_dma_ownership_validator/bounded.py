"""Hard memory accounting and deterministic statistics helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .errors import ResourceLimitExceeded
from .models import MemoryLimits


@dataclass
class CategoryUsage:
    count: int = 0
    bytes: int = 0
    peak_count: int = 0
    peak_bytes: int = 0
    count_limit: int | None = None
    byte_limit: int | None = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "bytes": self.bytes,
            "peakCount": self.peak_count,
            "peakBytes": self.peak_bytes,
            "countLimit": self.count_limit,
            "byteLimit": self.byte_limit,
        }


class MemoryBudget:
    def __init__(self, limits: MemoryLimits | None = None) -> None:
        self.limits = limits or MemoryLimits()
        self.limits.validate()
        self.categories: dict[str, CategoryUsage] = {}
        self.rejections = 0

    def _category(
        self,
        name: str,
        count_limit: int | None,
        byte_limit: int | None,
    ) -> CategoryUsage:
        category = self.categories.get(name)
        if category is None:
            category = CategoryUsage(count_limit=count_limit, byte_limit=byte_limit)
            self.categories[name] = category
        else:
            if count_limit is not None:
                category.count_limit = count_limit
            if byte_limit is not None:
                category.byte_limit = byte_limit
        return category

    def reserve(
        self,
        category: str,
        count: int = 1,
        size_bytes: int = 0,
        *,
        count_limit: int | None = None,
        byte_limit: int | None = None,
    ) -> None:
        if count < 0 or size_bytes < 0:
            raise ValueError("reservation amounts must be non-negative")
        category_usage = self._category(category, count_limit, byte_limit)
        if category_usage.count_limit is not None and category_usage.count + count > category_usage.count_limit:
            self.rejections += 1
            raise ResourceLimitExceeded(
                f"{category} count limit exceeded: "
                f"{category_usage.count + count} > {category_usage.count_limit}"
            )
        if category_usage.byte_limit is not None and category_usage.bytes + size_bytes > category_usage.byte_limit:
            self.rejections += 1
            raise ResourceLimitExceeded(
                f"{category} byte limit exceeded: "
                f"{category_usage.bytes + size_bytes} > {category_usage.byte_limit}"
            )
        projected_total = sum(item.bytes for item in self.categories.values()) + size_bytes
        if projected_total > self.limits.total_bytes:
            self.rejections += 1
            raise ResourceLimitExceeded(
                f"total memory limit exceeded: {projected_total} > {self.limits.total_bytes}"
            )
        category_usage.count += count
        category_usage.bytes += size_bytes
        category_usage.peak_count = max(category_usage.peak_count, category_usage.count)
        category_usage.peak_bytes = max(category_usage.peak_bytes, category_usage.bytes)

    def release(self, category: str, count: int = 1, size_bytes: int = 0) -> None:
        category_usage = self.categories.get(category)
        if category_usage is None:
            return
        category_usage.count = max(0, category_usage.count - count)
        category_usage.bytes = max(0, category_usage.bytes - size_bytes)

    def snapshot(self) -> dict[str, Any]:
        return {
            "totalBytes": sum(item.bytes for item in self.categories.values()),
            "totalLimitBytes": self.limits.total_bytes,
            "rejections": self.rejections,
            "categories": {
                name: item.snapshot() for name, item in sorted(self.categories.items())
            },
        }


def percentile(values: list[float | int], percent: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(value) for value in values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * (percent / 100.0)
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] * (1.0 - fraction) + ordered[upper] * fraction


def ratio(numerator: float, denominator: float) -> float:
    if denominator <= 0:
        return 0.0 if numerator <= 0 else float("inf")
    return numerator / denominator
