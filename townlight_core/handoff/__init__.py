# SPDX-License-Identifier: Apache-2.0
"""One durable handoff and delivery-receipt store for Townlight products.

A department records an approved item to send, with its source id, exact revision, approval
reference, correlation id and an idempotency key. Delivery writes an append-only receipt. An
exact retry with the same idempotency key returns the first result and never records or sends
the work twice. Utilities' outbox uses this store next; the portal queue will follow.

Every row carries a ``scope_id`` (department or module id) so products share the tables
without sharing authority.
"""

from __future__ import annotations

from townlight_core.handoff.errors import (
    Conflict,
    HandoffError,
    InvalidInput,
    NotFound,
)
from townlight_core.handoff.repository import (
    HandoffStore,
    canonical_json,
    canonical_sha256,
)

__all__ = [
    "Conflict",
    "HandoffError",
    "HandoffStore",
    "InvalidInput",
    "NotFound",
    "canonical_json",
    "canonical_sha256",
]
