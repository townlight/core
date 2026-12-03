"""Database-free tests for the self-approval setting and canonical hashing.

The self-approval decision runs before any database write, so it is proven here without a
database. The PostgreSQL behaviour lives in ``test_source_approval_postgres.py``.
"""

from __future__ import annotations

import hashlib
import json

import pytest
from sqlalchemy import create_engine

from townlight_core.source_approval import (
    SelfApprovalPolicy,
    SelfApprovalProhibited,
    SourceApprovalRepository,
    canonical_sha256,
    ensure_approval_allowed,
)


def _offline_engine():
    # Constructed but never connected: the policy check needs no database.
    return create_engine("sqlite://")


def _call(policy, *, author_id="author-1", actor_id="author-1"):
    return ensure_approval_allowed(
        policy,
        author_id=author_id,
        actor_id=actor_id,
        scope_id="library",
        identifier="program-1",
        revision=2,
    )


def test_repository_defaults_to_prohibit() -> None:
    repository = SourceApprovalRepository(_offline_engine())
    assert repository.self_approval_policy is SelfApprovalPolicy.PROHIBIT


def test_prohibit_refuses_the_author_approving_their_own_revision() -> None:
    with pytest.raises(SelfApprovalProhibited) as raised:
        _call(SelfApprovalPolicy.PROHIBIT)
    message = str(raised.value)
    assert "self-approval is prohibited" in message
    assert "author-1" in message
    assert "revision 2" in message


def test_prohibit_allows_a_different_actor() -> None:
    _call(SelfApprovalPolicy.PROHIBIT, author_id="author-1", actor_id="approver-1")


def test_allow_permits_the_author_to_approve() -> None:
    _call(SelfApprovalPolicy.ALLOW)
    _call("allow")


def test_string_setting_values_are_parsed() -> None:
    with pytest.raises(SelfApprovalProhibited):
        _call("prohibit")


def test_unknown_setting_fails_closed_with_a_clear_error() -> None:
    with pytest.raises(ValueError, match="unknown self-approval policy"):
        _call("sometimes")


def test_canonical_sha256_ignores_key_order_and_tracks_content() -> None:
    first = {"title": "Budget", "body": "Line", "nested": {"b": 2, "a": 1}}
    reordered = {"nested": {"a": 1, "b": 2}, "body": "Line", "title": "Budget"}
    assert canonical_sha256(first) == canonical_sha256(reordered)
    assert canonical_sha256(first) != canonical_sha256({**first, "title": "Budget v2"})
    expected = hashlib.sha256(
        json.dumps(first, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()
    assert canonical_sha256(first) == expected
