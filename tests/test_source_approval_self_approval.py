"""Database-free tests for the self-approval setting and canonical hashing.

The self-approval decision runs before any database write, so it is proven here without a
database. The PostgreSQL behaviour lives in ``test_source_approval_postgres.py``.
"""

from __future__ import annotations

import hashlib
import json
import logging
from contextlib import contextmanager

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


class _FakeResult:
    def __init__(self, value):
        self._value = value

    def mappings(self):
        return self

    def first(self):
        return self._value

    def scalar_one(self):
        return self._value


class _FakeConnection:
    """Stand-in for the approval transaction so the marking logic needs no database."""

    def __init__(self, *, author_id="author-1", sha256="a" * 64):
        self.author_id = author_id
        self.sha256 = sha256
        self.statements: list[tuple[str, dict | None]] = []

    def execute(self, statement, parameters=None):
        sql = str(statement)
        self.statements.append((sql, parameters))
        if "FROM townlight_core_source_revisions" in sql:
            return _FakeResult({"author_id": self.author_id, "sha256": self.sha256})
        if "FROM townlight_core_source_approvals" in sql:
            return _FakeResult(None)
        if "INSERT INTO townlight_core_source_approvals" in sql:
            return _FakeResult("2026-12-04T00:00:00Z")
        raise AssertionError(f"unexpected statement: {sql}")


def _offline_repository(connection, policy):
    repository = SourceApprovalRepository(_offline_engine(), self_approval_policy=policy)

    @contextmanager
    def transaction():
        yield connection

    repository._transaction = transaction
    return repository


def _self_approval_warnings(caplog):
    return [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "self_approval"
    ]


def test_allow_records_and_logs_one_self_approval(caplog) -> None:
    connection = _FakeConnection(author_id="author-1")
    repository = _offline_repository(connection, "allow")

    with caplog.at_level(logging.WARNING):
        approval = repository.approve(
            "library",
            "program-1",
            2,
            actor_id="author-1",
            actor_name="Author One",
        )

    assert approval["self_approved"] is True
    inserted = [
        parameters
        for sql, parameters in connection.statements
        if "INSERT INTO townlight_core_source_approvals" in sql
    ]
    assert inserted and inserted[0]["self_approved"] is True

    warnings = _self_approval_warnings(caplog)
    assert len(warnings) == 1
    record = warnings[0]
    assert record.levelno == logging.WARNING
    assert record.scope_id == "library"
    assert record.identifier == "program-1"
    assert record.revision == 2
    assert record.actor_id == "author-1"


def test_allow_by_another_actor_is_not_self_approved_and_logs_nothing(caplog) -> None:
    connection = _FakeConnection(author_id="author-1")
    repository = _offline_repository(connection, "allow")

    with caplog.at_level(logging.WARNING):
        approval = repository.approve(
            "library",
            "program-1",
            2,
            actor_id="approver-1",
            actor_name="Approver One",
        )

    assert approval["self_approved"] is False
    assert _self_approval_warnings(caplog) == []


def test_prohibit_refuses_before_writing_an_approval() -> None:
    connection = _FakeConnection(author_id="author-1")
    repository = _offline_repository(connection, "prohibit")

    with pytest.raises(SelfApprovalProhibited):
        repository.approve(
            "library",
            "program-1",
            2,
            actor_id="author-1",
            actor_name="Author One",
        )

    assert not [sql for sql, _ in connection.statements if "INSERT" in sql]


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
