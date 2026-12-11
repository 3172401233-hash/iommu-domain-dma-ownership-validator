"""Typed failures for the DMA ownership validator."""

from __future__ import annotations

from typing import Any


class OwnershipValidatorError(Exception):
    code = "OWNERSHIP_VALIDATOR_ERROR"

    def __init__(self, message: str, *, code: str | None = None, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        self.details = details or {}


class ResourceLimitExceeded(OwnershipValidatorError):
    code = "RESOURCE_LIMIT_EXCEEDED"


class UnsafeHandoffError(OwnershipValidatorError):
    code = "UNSAFE_HANDOFF"


class ProtocolInvariantError(OwnershipValidatorError):
    code = "PROTOCOL_INVARIANT"


class DuplicateCompletionError(OwnershipValidatorError):
    code = "DUPLICATE_COMPLETION"
