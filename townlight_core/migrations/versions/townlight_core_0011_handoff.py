# SPDX-License-Identifier: Apache-2.0
"""Durable handoffs and append-only delivery receipts.

Additive only: no existing table, row or consumer path is changed. Every row carries a
``scope_id`` (department or module id) so products share the tables without one scope ever
selecting another scope's rows. An idempotency key is unique within its scope, so an exact
retry returns the first handoff instead of recording a second one.

Status may only move ``pending -> delivered``, ``pending -> failed`` or ``failed -> pending``
(retry); a trigger refuses every other move. Receipts are append-only: PostgreSQL refuses
UPDATE and DELETE so a later writer cannot rewrite what delivery returned or when it landed.
Downgrade is deliberately a no-op; recovery is restore-from-backup.
"""

from alembic import op

revision = "townlight_core_0011"
down_revision = "townlight_core_0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """CREATE TABLE IF NOT EXISTS townlight_core_handoffs (
        scope_id varchar(64) NOT NULL CHECK (length(btrim(scope_id)) > 0),
        handoff_id uuid NOT NULL,
        source_id varchar(200) NOT NULL CHECK (length(btrim(source_id)) > 0),
        source_revision integer NOT NULL CHECK (source_revision >= 1),
        approval_ref varchar(200) NOT NULL CHECK (length(btrim(approval_ref)) > 0),
        correlation_id varchar(200) NOT NULL CHECK (length(btrim(correlation_id)) > 0),
        idempotency_key varchar(200) NOT NULL CHECK (length(btrim(idempotency_key)) > 0),
        payload_json jsonb NOT NULL,
        payload_sha256 char(64) NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
        status varchar(16) NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'delivered', 'failed')),
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT townlight_core_handoffs_pkey PRIMARY KEY (handoff_id),
        CONSTRAINT townlight_core_handoffs_scope_handoff_unique UNIQUE (scope_id, handoff_id),
        CONSTRAINT townlight_core_handoffs_idempotency_unique
            UNIQUE (scope_id, idempotency_key)
    )"""
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_townlight_core_handoffs_pending "
        "ON townlight_core_handoffs (scope_id, status, created_at)"
    )
    op.execute(
        """CREATE TABLE IF NOT EXISTS townlight_core_handoff_receipts (
        scope_id varchar(64) NOT NULL CHECK (length(btrim(scope_id)) > 0),
        handoff_id uuid NOT NULL,
        receipt_json jsonb NOT NULL,
        receipt_sha256 char(64) NOT NULL CHECK (receipt_sha256 ~ '^[0-9a-f]{64}$'),
        delivered_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT townlight_core_handoff_receipts_pkey PRIMARY KEY (scope_id, handoff_id),
        CONSTRAINT townlight_core_handoff_receipts_handoff_fk
            FOREIGN KEY (scope_id, handoff_id)
            REFERENCES townlight_core_handoffs (scope_id, handoff_id)
    )"""
    )
    op.execute(
        """CREATE OR REPLACE FUNCTION townlight_core_handoffs_status_transition()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.status = OLD.status THEN
                RETURN NEW;
            END IF;
            IF (OLD.status = 'pending' AND NEW.status IN ('delivered', 'failed'))
               OR (OLD.status = 'failed' AND NEW.status = 'pending') THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'townlight_core handoff status cannot move from % to %',
                OLD.status, NEW.status
                USING ERRCODE = 'restrict_violation';
        END;
        $$"""
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_townlight_core_handoffs_status_transition "
        "ON townlight_core_handoffs"
    )
    op.execute(
        """CREATE TRIGGER trg_townlight_core_handoffs_status_transition
        BEFORE UPDATE ON townlight_core_handoffs
        FOR EACH ROW EXECUTE FUNCTION townlight_core_handoffs_status_transition()"""
    )
    op.execute(
        """CREATE OR REPLACE FUNCTION townlight_core_handoff_receipts_append_only()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'townlight_core handoff receipts are append-only'
                USING ERRCODE = 'restrict_violation';
        END;
        $$"""
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_townlight_core_handoff_receipts_append_only "
        "ON townlight_core_handoff_receipts"
    )
    op.execute(
        """CREATE TRIGGER trg_townlight_core_handoff_receipts_append_only
        BEFORE UPDATE OR DELETE ON townlight_core_handoff_receipts
        FOR EACH ROW EXECUTE FUNCTION townlight_core_handoff_receipts_append_only()"""
    )


def downgrade() -> None:
    """Preserve handoff and receipt records; recover through backup/restore."""
