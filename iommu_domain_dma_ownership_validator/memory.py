"""Deterministic physical-page memory with digest and checkpoint support."""

from __future__ import annotations

import hashlib

from .bounded import MemoryBudget


class PhysicalMemory:
    def __init__(self, page_count: int, page_size: int, budget: MemoryBudget) -> None:
        if page_count <= 0 or page_size <= 0:
            raise ValueError("page geometry must be positive")
        self.page_count = page_count
        self.page_size = page_size
        self.budget = budget
        self.pages: dict[int, bytearray] = {
            page_id: bytearray(page_size) for page_id in range(page_count)
        }
        self.checkpoints: dict[int, bytes] = {}
        budget.reserve(
            "page_memory",
            count=page_count,
            size_bytes=page_count * page_size,
            count_limit=page_count,
            byte_limit=page_count * page_size,
        )
        budget.reserve(
            "checkpoint_memory",
            count=0,
            size_bytes=0,
            count_limit=page_count,
            byte_limit=page_count * page_size,
        )

    def write_page(self, page_id: int, payload: bytes, offset: int = 0) -> None:
        page = self.pages[page_id]
        end = offset + len(payload)
        if offset < 0 or end > self.page_size:
            raise ValueError(f"write outside page {page_id}: offset={offset}, len={len(payload)}")
        page[offset:end] = payload

    def read_page(self, page_id: int) -> bytes:
        return bytes(self.pages[page_id])

    def digest(self, page_id: int) -> str:
        return hashlib.sha256(bytes(self.pages[page_id])).hexdigest()

    def fill_pattern(self, page_id: int, tag: int) -> None:
        page = self.pages[page_id]
        for index in range(self.page_size):
            page[index] = (tag + index * 7) & 0xFF

    def checkpoint(self, page_id: int) -> bytes:
        data = bytes(self.pages[page_id])
        if page_id not in self.checkpoints:
            self.budget.reserve(
                "checkpoint_memory",
                count=1,
                size_bytes=self.page_size,
                count_limit=self.page_count,
                byte_limit=self.page_count * self.page_size,
            )
        self.checkpoints[page_id] = data
        return self.digest(page_id)

    def restore_checkpoint(self, page_id: int) -> str:
        data = self.checkpoints.get(page_id)
        if data is None:
            raise KeyError(f"no checkpoint for page {page_id}")
        self.pages[page_id] = bytearray(data)
        return self.digest(page_id)

    def checkpoint_digest(self, page_id: int) -> str:
        data = self.checkpoints.get(page_id)
        if data is None:
            raise KeyError(f"no checkpoint for page {page_id}")
        return hashlib.sha256(data).hexdigest()

    def scrub(self, page_id: int) -> str:
        self.pages[page_id] = bytearray(self.page_size)
        return self.digest(page_id)
