# SPDX-License-Identifier: Apache-2.0
"""Transaction-owned store for versioned source items, approvals and publication links.

The application authenticates the caller, decides which principal may act and owns retries.
This library never publishes, serves or schedules anything; it records durable facts.

Every write issued by one repository call runs in one transaction. When the caller passes an
``Engine`` the repository opens ``engine.begin()`` for that call. When the caller passes a
``Connection`` the write joins the caller's transaction and the caller owns commit/rollback.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from townlight_core.source_approval.errors import Conflict, InvalidInput, NotFound
from townlight_core.source_approval.policy import (
    SelfApprovalPolicy,
    ensure_approval_allowed,
)

MAX_SCOPE_ID = 64
MAX_IDENTIFIER = 200
MAX_ACTOR_ID = 128
MAX_ACTOR_NAME = 200
MAX_TARGET_KIND = 40
MAX_TARGET_ID = 200

logger = logging.getLogger(__name__)


def canonical_json(value: dict[str, Any]) -> str:
    """Return the canonical JSON text used for hashing and storage."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def canonical_sha256(value: dict[str, Any]) -> str:
    """Return the SHA-256 hex digest of a content document's canonical JSON."""
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _required_text(value: Any, field: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise InvalidInput(f"{field} must be a string")
    if not value.strip():
        raise InvalidInput(f"{field} must not be blank")
    if len(value) > maximum:
        raise InvalidInput(f"{field} is too long")
    return value


def _json_document(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise InvalidInput(f"{field} must be a JSON object")
    try:
        canonical_json(value)
    except (TypeError, ValueError) as exc:
        raise InvalidInput(f"{field} is not JSON-serializable") from exc
    return value


def _revision_row(row: Any) -> dict[str, Any]:
    return {
        "scope_id": row.scope_id,
        "identifier": row.identifier,
        "revision": row.revision,
        "content": row.content_json,
        "public": row.public_json,
        "sha256": row.sha256,
        "author_id": row.author_id,
        "author_name": row.author_name,
        "created_at": row.created_at,
    }


def _approval_row(row: Any) -> dict[str, Any]:
    return {
        "scope_id": row.scope_id,
        "identifier": row.identifier,
        "revision": row.revision,
        "actor_id": row.actor_id,
        "actor_name": row.actor_name,
        "approved_at": row.approved_at,
        "sha256": row.sha256,
    }


class SourceApprovalRepository:
    """Record source revisions, approvals and publication links for one or more scopes."""

    def __init__(
        self,
        bind: Engine | Connection,
        *,
        self_approval_policy: SelfApprovalPolicy | str = SelfApprovalPolicy.PROHIBIT,
    ) -> None:
        if not isinstance(bind, (Engine, Connection)):
            raise TypeError("bind must be a SQLAlchemy Engine or Connection")
        self._bind = bind
        self.self_approval_policy = SelfApprovalPolicy(self_approval_policy)

    @contextmanager
    def _transaction(self) -> Iterator[Connection]:
        if isinstance(self._bind, Engine):
            with self._bind.begin() as connection:
                yield connection
        else:
            yield self._bind

    def save_revision(
        self,
        scope_id: str,
        identifier: str,
        content: dict[str, Any],
        *,
        author_id: str,
        author_name: str,
        public: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append the next revision of an item and return it.

        ``public`` is the caller-filtered view safe to publish. It defaults to ``{}``:
        nothing is public until the owning product supplies an allowlisted projection.
        """
        scope_id = _required_text(scope_id, "scope_id", MAX_SCOPE_ID)
        identifier = _required_text(identifier, "identifier", MAX_IDENTIFIER)
        author_id = _required_text(author_id, "author_id", MAX_ACTOR_ID)
        author_name = _required_text(author_name, "author_name", MAX_ACTOR_NAME)
        content = _json_document(content, "content")
        public_json = _json_document(public if public is not None else {}, "public")
        digest = canonical_sha256(content)

        with self._transaction() as connection:
            revision = connection.execute(
                text(
                    "INSERT INTO townlight_core_source_items "
                    "(scope_id, identifier, current_revision) "
                    "VALUES (:scope_id, :identifier, 1) "
                    "ON CONFLICT (scope_id, identifier) DO UPDATE SET "
                    "current_revision = townlight_core_source_items.current_revision + 1 "
                    "RETURNING current_revision"
                ),
                {"scope_id": scope_id, "identifier": identifier},
            ).scalar_one()
            created_at = connection.execute(
                text(
                    "INSERT INTO townlight_core_source_revisions "
                    "(scope_id, identifier, revision, content_json, public_json, sha256, "
                    "author_id, author_name) "
                    "VALUES (:scope_id, :identifier, :revision, CAST(:content AS jsonb), "
                    "CAST(:public AS jsonb), :sha256, :author_id, :author_name) "
                    "RETURNING created_at"
                ),
                {
                    "scope_id": scope_id,
                    "identifier": identifier,
                    "revision": revision,
                    "content": canonical_json(content),
                    "public": canonical_json(public_json),
                    "sha256": digest,
                    "author_id": author_id,
                    "author_name": author_name,
                },
            ).scalar_one()
        return {
            "scope_id": scope_id,
            "identifier": identifier,
            "revision": revision,
            "content": content,
            "public": public_json,
            "sha256": digest,
            "author_id": author_id,
            "author_name": author_name,
            "created_at": created_at,
        }

    def approve(
        self,
        scope_id: str,
        identifier: str,
        revision: int,
        *,
        actor_id: str,
        actor_name: str,
        sha256: str | None = None,
    ) -> dict[str, Any]:
        """Approve one exact revision, binding the approval to its ``sha256``.

        A supplied ``sha256`` that no longer matches the stored revision is refused, as is a
        second approval of the same revision and self-approval while the policy is ``prohibit``.
        """
        scope_id = _required_text(scope_id, "scope_id", MAX_SCOPE_ID)
        identifier = _required_text(identifier, "identifier", MAX_IDENTIFIER)
        actor_id = _required_text(actor_id, "actor_id", MAX_ACTOR_ID)
        actor_name = _required_text(actor_name, "actor_name", MAX_ACTOR_NAME)
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
            raise InvalidInput("revision must be a positive integer")

        with self._transaction() as connection:
            stored = (
                connection.execute(
                    text(
                        "SELECT author_id, sha256 FROM townlight_core_source_revisions "
                        "WHERE scope_id = :scope_id AND identifier = :identifier "
                        "AND revision = :revision"
                    ),
                    {"scope_id": scope_id, "identifier": identifier, "revision": revision},
                )
                .mappings()
                .first()
            )
            if stored is None:
                raise NotFound(
                    f"revision {revision} of {scope_id!r}/{identifier!r} does not exist"
                )
            if sha256 is not None and sha256 != stored["sha256"]:
                raise Conflict(
                    f"approval sha256 does not match revision {revision} of "
                    f"{scope_id!r}/{identifier!r}"
                )
            ensure_approval_allowed(
                self.self_approval_policy,
                author_id=stored["author_id"],
                actor_id=actor_id,
                scope_id=scope_id,
                identifier=identifier,
                revision=revision,
            )
            already = connection.execute(
                text(
                    "SELECT 1 FROM townlight_core_source_approvals "
                    "WHERE scope_id = :scope_id AND identifier = :identifier "
                    "AND revision = :revision"
                ),
                {"scope_id": scope_id, "identifier": identifier, "revision": revision},
            ).first()
            if already is not None:
                raise Conflict(
                    f"revision {revision} of {scope_id!r}/{identifier!r} is already approved"
                )
            self_approved = actor_id == stored["author_id"]
            approved_at = connection.execute(
                text(
                    "INSERT INTO townlight_core_source_approvals "
                    "(scope_id, identifier, revision, actor_id, actor_name, sha256, "
                    "self_approved) "
                    "VALUES (:scope_id, :identifier, :revision, :actor_id, :actor_name, "
                    ":sha256, :self_approved) "
                    "RETURNING approved_at"
                ),
                {
                    "scope_id": scope_id,
                    "identifier": identifier,
                    "revision": revision,
                    "actor_id": actor_id,
                    "actor_name": actor_name,
                    "sha256": stored["sha256"],
                    "self_approved": self_approved,
                },
            ).scalar_one()
        if self_approved:
            logger.warning(
                "self-approval recorded: %r approved their own revision %s of %r/%r",
                actor_id,
                revision,
                scope_id,
                identifier,
                extra={
                    "scope_id": scope_id,
                    "identifier": identifier,
                    "revision": revision,
                    "actor_id": actor_id,
                    "event": "self_approval",
                },
            )
        return {
            "scope_id": scope_id,
            "identifier": identifier,
            "revision": revision,
            "actor_id": actor_id,
            "actor_name": actor_name,
            "approved_at": approved_at,
            "sha256": stored["sha256"],
            "self_approved": self_approved,
        }

    def link(
        self,
        scope_id: str,
        identifier: str,
        source_revision: int,
        *,
        target_kind: str,
        target_id: str,
    ) -> dict[str, Any]:
        """Record that one approved-capable source revision was published at a target."""
        scope_id = _required_text(scope_id, "scope_id", MAX_SCOPE_ID)
        identifier = _required_text(identifier, "identifier", MAX_IDENTIFIER)
        target_kind = _required_text(target_kind, "target_kind", MAX_TARGET_KIND)
        target_id = _required_text(target_id, "target_id", MAX_TARGET_ID)
        if not isinstance(source_revision, int) or isinstance(source_revision, bool):
            raise InvalidInput("source_revision must be an integer")

        with self._transaction() as connection:
            exists = connection.execute(
                text(
                    "SELECT 1 FROM townlight_core_source_revisions "
                    "WHERE scope_id = :scope_id AND identifier = :identifier "
                    "AND revision = :revision"
                ),
                {"scope_id": scope_id, "identifier": identifier, "revision": source_revision},
            ).first()
            if exists is None:
                raise NotFound(
                    f"revision {source_revision} of {scope_id!r}/{identifier!r} does not exist"
                )
            duplicate = connection.execute(
                text(
                    "SELECT 1 FROM townlight_core_source_links "
                    "WHERE scope_id = :scope_id AND identifier = :identifier "
                    "AND source_revision = :revision AND target_kind = :target_kind "
                    "AND target_id = :target_id"
                ),
                {
                    "scope_id": scope_id,
                    "identifier": identifier,
                    "revision": source_revision,
                    "target_kind": target_kind,
                    "target_id": target_id,
                },
            ).first()
            if duplicate is not None:
                raise Conflict(
                    f"revision {source_revision} of {scope_id!r}/{identifier!r} "
                    f"is already linked to {target_kind!r}/{target_id!r}"
                )
            created_at = connection.execute(
                text(
                    "INSERT INTO townlight_core_source_links "
                    "(scope_id, identifier, source_revision, target_kind, target_id) "
                    "VALUES (:scope_id, :identifier, :revision, :target_kind, :target_id) "
                    "RETURNING created_at"
                ),
                {
                    "scope_id": scope_id,
                    "identifier": identifier,
                    "revision": source_revision,
                    "target_kind": target_kind,
                    "target_id": target_id,
                },
            ).scalar_one()
        return {
            "scope_id": scope_id,
            "identifier": identifier,
            "source_revision": source_revision,
            "target_kind": target_kind,
            "target_id": target_id,
            "created_at": created_at,
        }

    def history(self, scope_id: str, identifier: str) -> list[dict[str, Any]]:
        """Return every revision of one item in ascending revision order."""
        scope_id = _required_text(scope_id, "scope_id", MAX_SCOPE_ID)
        identifier = _required_text(identifier, "identifier", MAX_IDENTIFIER)
        with self._transaction() as connection:
            rows = (
                connection.execute(
                    text(
                        "SELECT scope_id, identifier, revision, content_json, public_json, "
                        "sha256, author_id, author_name, created_at "
                        "FROM townlight_core_source_revisions "
                        "WHERE scope_id = :scope_id AND identifier = :identifier "
                        "ORDER BY revision ASC"
                    ),
                    {"scope_id": scope_id, "identifier": identifier},
                )
                .mappings()
                .all()
            )
        return [_revision_row(row) for row in rows]

    def current(self, scope_id: str, identifier: str) -> dict[str, Any]:
        """Return the highest revision of one item, including its approval if any."""
        scope_id = _required_text(scope_id, "scope_id", MAX_SCOPE_ID)
        identifier = _required_text(identifier, "identifier", MAX_IDENTIFIER)
        with self._transaction() as connection:
            row = (
                connection.execute(
                    text(
                        "SELECT scope_id, identifier, revision, content_json, public_json, "
                        "sha256, author_id, author_name, created_at "
                        "FROM townlight_core_source_revisions "
                        "WHERE scope_id = :scope_id AND identifier = :identifier "
                        "ORDER BY revision DESC LIMIT 1"
                    ),
                    {"scope_id": scope_id, "identifier": identifier},
                )
                .mappings()
                .first()
            )
            if row is None:
                raise NotFound(f"{scope_id!r}/{identifier!r} has no revisions")
            approval = (
                connection.execute(
                    text(
                        "SELECT scope_id, identifier, revision, actor_id, actor_name, "
                        "approved_at, sha256 FROM townlight_core_source_approvals "
                        "WHERE scope_id = :scope_id AND identifier = :identifier "
                        "AND revision = :revision"
                    ),
                    {
                        "scope_id": scope_id,
                        "identifier": identifier,
                        "revision": row["revision"],
                    },
                )
                .mappings()
                .first()
            )
        result = _revision_row(row)
        result["approval"] = _approval_row(approval) if approval is not None else None
        return result


__all__ = [
    "SourceApprovalRepository",
    "canonical_json",
    "canonical_sha256",
]
