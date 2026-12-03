# SPDX-License-Identifier: Apache-2.0
"""Errors raised by the shared durable handoff store."""

from __future__ import annotations


class HandoffError(ValueError):
    """Base class for handoff contract violations."""


class InvalidInput(HandoffError):
    """The caller supplied a blank, oversized or out-of-range value."""


class NotFound(LookupError):
    """The requested handoff does not exist."""


class Conflict(HandoffError):
    """The request conflicts with durable state (idempotency key, receipt, status)."""


__all__ = [
    "Conflict",
    "HandoffError",
    "InvalidInput",
    "NotFound",
]
