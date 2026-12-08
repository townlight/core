# SPDX-License-Identifier: Apache-2.0
"""Errors raised by the shared source, approval and link store."""

from __future__ import annotations


class SourceApprovalError(ValueError):
    """Base class for source-approval contract violations."""


class InvalidInput(SourceApprovalError):
    """The caller supplied a blank, oversized or out-of-range value."""


class NotFound(LookupError):
    """The requested item, revision or approval does not exist."""


class Conflict(SourceApprovalError):
    """The request conflicts with durable state (hash, duplicate approval, link)."""


class SelfApprovalProhibited(PermissionError):
    """Self-approval policy refuses an approval by the revision's author."""


__all__ = [
    "Conflict",
    "InvalidInput",
    "NotFound",
    "SelfApprovalProhibited",
    "SourceApprovalError",
]
