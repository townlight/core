# SPDX-License-Identifier: Apache-2.0
"""Shared source, approval and publication-link store for Townlight products.

Library, Elections and Utilities each keep their own copy of this workflow today. This
package is the one Core implementation they will move to later; it records versioned source
revisions, hash-bound approvals and publication links in PostgreSQL, scoped by a
``scope_id`` (department or module id) so the products can share the tables without sharing
authority. Self-approval is prohibited unless the deployment sets
``SelfApprovalPolicy.ALLOW``.
"""

from __future__ import annotations

from townlight_core.source_approval.errors import (
    Conflict,
    InvalidInput,
    NotFound,
    SelfApprovalProhibited,
    SourceApprovalError,
)
from townlight_core.source_approval.policy import (
    SelfApprovalPolicy,
    ensure_approval_allowed,
)
from townlight_core.source_approval.repository import (
    SourceApprovalRepository,
    canonical_json,
    canonical_sha256,
)

__all__ = [
    "Conflict",
    "InvalidInput",
    "NotFound",
    "SelfApprovalPolicy",
    "SelfApprovalProhibited",
    "SourceApprovalError",
    "SourceApprovalRepository",
    "canonical_json",
    "canonical_sha256",
    "ensure_approval_allowed",
]
