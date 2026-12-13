# SPDX-License-Identifier: Apache-2.0
"""Durable shared staff-session grants for Townlight Core.

The Windows shared host keeps staff grants in a process-local dict (bounded at
256 entries). This store moves the same grant data into one PostgreSQL table so
a grant survives a restart and every worker process sees it. There is no count
limit.

Only a SHA-256 digest of the sign-in proof is stored, never the proof itself.
Every store call runs in exactly one transaction: the caller passes an
``Engine`` and the store opens ``engine.begin()`` for that call.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.engine import Engine

__all__ = [
    "StaffSessionGrant",
    "StaffSessionStore",
    "session_digest",
]

_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_ACCOUNT_ID = 320
_MAX_ROLE = 64


class StaffSessionGrantError(ValueError):
    """Raised when a staff-session grant is not valid."""


def session_digest(proof: str) -> str:
    """Return the lowercase SHA-256 hex digest of a sign-in proof."""

    if not isinstance(proof, str) or not proof:
        raise StaffSessionGrantError("proof must be a non-empty string")
    return hashlib.sha256(proof.encode("utf-8")).hexdigest()


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@dataclass(frozen=True)
class StaffSessionGrant:
    """One durable staff-session grant, keyed by the digest of its proof."""

    digest: str
    account_id: str
    role: str
    expires_at: datetime
    created_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.digest, str) or _DIGEST_RE.fullmatch(self.digest) is None:
            raise StaffSessionGrantError("digest must be 64 lowercase hex characters")
        if not isinstance(self.account_id, str) or not self.account_id.strip():
            raise StaffSessionGrantError("account_id must be a non-empty string")
        if len(self.account_id) > _MAX_ACCOUNT_ID:
            raise StaffSessionGrantError("account_id is too long")
        if not isinstance(self.role, str) or not self.role.strip():
            raise StaffSessionGrantError("role must be a non-empty string")
        if len(self.role) > _MAX_ROLE:
            raise StaffSessionGrantError("role is too long")
        if not isinstance(self.expires_at, datetime):
            raise StaffSessionGrantError("expires_at must be a datetime")
        if self.created_at is not None and not isinstance(self.created_at, datetime):
            raise StaffSessionGrantError("created_at must be a datetime or None")
        object.__setattr__(self, "account_id", self.account_id.strip())
        object.__setattr__(self, "role", self.role.strip())
        object.__setattr__(self, "expires_at", _as_utc(self.expires_at))
        if self.created_at is not None:
            object.__setattr__(self, "created_at", _as_utc(self.created_at))


_INSERT = text(
    """
    INSERT INTO townlight_core_staff_sessions
        (digest, account_id, role, created_at, expires_at)
    VALUES
        (:digest, :account_id, :role,
         COALESCE(CAST(:created_at AS timestamptz), now()), :expires_at)
    ON CONFLICT (digest) DO UPDATE SET
        account_id = EXCLUDED.account_id,
        role = EXCLUDED.role,
        expires_at = EXCLUDED.expires_at
    """
)

_GET = text(
    """
    SELECT digest, account_id, role, created_at, expires_at
    FROM townlight_core_staff_sessions
    WHERE digest = :digest
      AND revoked_at IS NULL
      AND expires_at > :now
    """
)

_REVOKE = text(
    """
    UPDATE townlight_core_staff_sessions
    SET revoked_at = now(), revoked_by = :by
    WHERE digest = :digest AND revoked_at IS NULL
    """
)

_REVOKE_ACCOUNT = text(
    """
    UPDATE townlight_core_staff_sessions
    SET revoked_at = now(), revoked_by = :by
    WHERE account_id = :account_id AND revoked_at IS NULL
    """
)

_PURGE_EXPIRED = text(
    """
    DELETE FROM townlight_core_staff_sessions
    WHERE expires_at <= :now
    """
)


class StaffSessionStore:
    """PostgreSQL-backed store for staff-session grants and their revocation."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def put(self, grant: StaffSessionGrant) -> None:
        """Insert or refresh one grant. A prior revocation is left in place."""

        with self._engine.begin() as connection:
            connection.execute(
                _INSERT,
                {
                    "digest": grant.digest,
                    "account_id": grant.account_id,
                    "role": grant.role,
                    "created_at": grant.created_at,
                    "expires_at": grant.expires_at,
                },
            )

    def get(self, digest: str, now: datetime) -> StaffSessionGrant | None:
        """Return the grant, or ``None`` when it is missing, expired or revoked."""

        with self._engine.begin() as connection:
            row = connection.execute(
                _GET, {"digest": digest, "now": _as_utc(now)}
            ).mappings().first()
        if row is None:
            return None
        return StaffSessionGrant(
            digest=row["digest"],
            account_id=row["account_id"],
            role=row["role"],
            expires_at=row["expires_at"],
            created_at=row["created_at"],
        )

    def revoke(self, digest: str, by: str) -> bool:
        """Revoke one grant. Returns ``True`` when an active grant was revoked."""

        with self._engine.begin() as connection:
            result = connection.execute(_REVOKE, {"digest": digest, "by": by})
        return result.rowcount > 0

    def revoke_account(self, account_id: str, by: str) -> int:
        """Revoke every active grant for one account. Returns the count revoked."""

        with self._engine.begin() as connection:
            result = connection.execute(
                _REVOKE_ACCOUNT, {"account_id": account_id, "by": by}
            )
        return result.rowcount

    def purge_expired(self, now: datetime) -> int:
        """Delete grants whose expiry is at or before ``now``. Returns the count."""

        with self._engine.begin() as connection:
            result = connection.execute(_PURGE_EXPIRED, {"now": _as_utc(now)})
        return result.rowcount
