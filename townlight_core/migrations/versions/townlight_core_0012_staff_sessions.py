# SPDX-License-Identifier: Apache-2.0
"""Durable shared staff-session grants and their revocation.

Additive only: no existing table, row or consumer path is changed. The primary key is the
SHA-256 hex digest of the sign-in proof, so the proof itself is never stored. Rows carry the
account id, role, creation and expiry times, and optional revocation metadata. There is no row
count limit; expiry and account lookups are indexed. Downgrade is deliberately a no-op because
the runtime still owns the live session state; recovery is restore-from-backup.
"""

from alembic import op

revision = "townlight_core_0012"
down_revision = "townlight_core_0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """CREATE TABLE IF NOT EXISTS townlight_core_staff_sessions (
        digest char(64) NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
        account_id varchar(320) NOT NULL CHECK (length(btrim(account_id)) > 0),
        role varchar(64) NOT NULL CHECK (length(btrim(role)) > 0),
        created_at timestamptz NOT NULL DEFAULT now(),
        expires_at timestamptz NOT NULL,
        revoked_at timestamptz NULL,
        revoked_by varchar(320) NULL CHECK (revoked_by IS NULL OR length(btrim(revoked_by)) > 0),
        CONSTRAINT townlight_core_staff_sessions_pkey PRIMARY KEY (digest),
        CONSTRAINT townlight_core_staff_sessions_revocation_pair
            CHECK ((revoked_at IS NULL) = (revoked_by IS NULL))
    )"""
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_townlight_core_staff_sessions_account "
        "ON townlight_core_staff_sessions (account_id) "
        "WHERE revoked_at IS NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_townlight_core_staff_sessions_expiry "
        "ON townlight_core_staff_sessions (expires_at)"
    )


def downgrade() -> None:
    """Preserve staff-session grants; recover through backup/restore."""
