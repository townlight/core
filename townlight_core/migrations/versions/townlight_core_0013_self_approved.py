# SPDX-License-Identifier: Apache-2.0
"""Record on each approval whether its actor also authored the approved revision.

Additive only: existing approval rows keep their meaning and gain ``false``. Products that
allow self-approval may thus show that one person both wrote and approved the revision.
Downgrade drops the column; the approvals stay append-only receipts.
"""

from alembic import op

revision = "townlight_core_0013"
down_revision = "townlight_core_0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE townlight_core_source_approvals "
        "ADD COLUMN IF NOT EXISTS self_approved boolean NOT NULL DEFAULT false"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE townlight_core_source_approvals "
        "DROP COLUMN IF EXISTS self_approved"
    )
