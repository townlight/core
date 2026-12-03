# SPDX-License-Identifier: Apache-2.0
"""Shared source items, revisions, approvals and publication links.

Additive only: no existing table, row or consumer path is changed. Every row carries a
``scope_id`` (department or module id) in its primary key, so Library, Elections and
Utilities can share these tables without one scope ever selecting another scope's rows.

Revisions and approvals are append-only receipts: PostgreSQL refuses UPDATE and DELETE so a
later writer cannot rewrite which bytes were approved, by whom, or under which hash. Links
stay mutable because republishing to a corrected target is a distinct fact, not a rewrite.
Downgrade is deliberately a no-op; recovery is restore-from-backup.
"""

from alembic import op

revision = "townlight_core_0010"
down_revision = "townlight_core_0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """CREATE TABLE IF NOT EXISTS townlight_core_source_items (
        scope_id varchar(64) NOT NULL CHECK (length(btrim(scope_id)) > 0),
        identifier varchar(200) NOT NULL CHECK (length(btrim(identifier)) > 0),
        current_revision integer NOT NULL CHECK (current_revision >= 1),
        created_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT townlight_core_source_items_pkey PRIMARY KEY (scope_id, identifier)
    )"""
    )
    op.execute(
        """CREATE TABLE IF NOT EXISTS townlight_core_source_revisions (
        scope_id varchar(64) NOT NULL CHECK (length(btrim(scope_id)) > 0),
        identifier varchar(200) NOT NULL CHECK (length(btrim(identifier)) > 0),
        revision integer NOT NULL CHECK (revision >= 1),
        content_json jsonb NOT NULL,
        public_json jsonb NOT NULL,
        sha256 char(64) NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
        author_id varchar(128) NOT NULL CHECK (length(btrim(author_id)) > 0),
        author_name varchar(200) NOT NULL CHECK (length(btrim(author_name)) > 0),
        created_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT townlight_core_source_revisions_pkey
            PRIMARY KEY (scope_id, identifier, revision),
        CONSTRAINT townlight_core_source_revisions_item_fk
            FOREIGN KEY (scope_id, identifier)
            REFERENCES townlight_core_source_items (scope_id, identifier)
    )"""
    )
    op.execute(
        """CREATE TABLE IF NOT EXISTS townlight_core_source_approvals (
        scope_id varchar(64) NOT NULL CHECK (length(btrim(scope_id)) > 0),
        identifier varchar(200) NOT NULL CHECK (length(btrim(identifier)) > 0),
        revision integer NOT NULL CHECK (revision >= 1),
        actor_id varchar(128) NOT NULL CHECK (length(btrim(actor_id)) > 0),
        actor_name varchar(200) NOT NULL CHECK (length(btrim(actor_name)) > 0),
        approved_at timestamptz NOT NULL DEFAULT now(),
        sha256 char(64) NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
        CONSTRAINT townlight_core_source_approvals_pkey
            PRIMARY KEY (scope_id, identifier, revision),
        CONSTRAINT townlight_core_source_approvals_revision_fk
            FOREIGN KEY (scope_id, identifier, revision)
            REFERENCES townlight_core_source_revisions (scope_id, identifier, revision)
    )"""
    )
    op.execute(
        """CREATE TABLE IF NOT EXISTS townlight_core_source_links (
        scope_id varchar(64) NOT NULL CHECK (length(btrim(scope_id)) > 0),
        identifier varchar(200) NOT NULL CHECK (length(btrim(identifier)) > 0),
        source_revision integer NOT NULL CHECK (source_revision >= 1),
        target_kind varchar(40) NOT NULL CHECK (length(btrim(target_kind)) > 0),
        target_id varchar(200) NOT NULL CHECK (length(btrim(target_id)) > 0),
        created_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT townlight_core_source_links_pkey
            PRIMARY KEY (scope_id, identifier, source_revision, target_kind, target_id),
        CONSTRAINT townlight_core_source_links_revision_fk
            FOREIGN KEY (scope_id, identifier, source_revision)
            REFERENCES townlight_core_source_revisions (scope_id, identifier, revision)
    )"""
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_townlight_core_source_links_target "
        "ON townlight_core_source_links (scope_id, target_kind, target_id)"
    )
    op.execute(
        """CREATE OR REPLACE FUNCTION townlight_core_source_revisions_append_only()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'townlight_core source revisions are append-only'
                USING ERRCODE = 'restrict_violation';
        END;
        $$"""
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_townlight_core_source_revisions_append_only "
        "ON townlight_core_source_revisions"
    )
    op.execute(
        """CREATE TRIGGER trg_townlight_core_source_revisions_append_only
        BEFORE UPDATE OR DELETE ON townlight_core_source_revisions
        FOR EACH ROW EXECUTE FUNCTION townlight_core_source_revisions_append_only()"""
    )
    op.execute(
        """CREATE OR REPLACE FUNCTION townlight_core_source_approvals_append_only()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'townlight_core source approvals are append-only'
                USING ERRCODE = 'restrict_violation';
        END;
        $$"""
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_townlight_core_source_approvals_append_only "
        "ON townlight_core_source_approvals"
    )
    op.execute(
        """CREATE TRIGGER trg_townlight_core_source_approvals_append_only
        BEFORE UPDATE OR DELETE ON townlight_core_source_approvals
        FOR EACH ROW EXECUTE FUNCTION townlight_core_source_approvals_append_only()"""
    )


def downgrade() -> None:
    """Preserve source, approval and link receipts; recover through backup/restore."""
