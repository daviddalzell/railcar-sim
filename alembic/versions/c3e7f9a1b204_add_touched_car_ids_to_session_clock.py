# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

"""add touched_car_ids_json to session_clock

Revision ID: c3e7f9a1b204
Revises: 1a265c1c3fd9
Create Date: 2026-12-05
"""

import sqlalchemy as sa
from alembic import op

revision = "c3e7f9a1b204"
down_revision = "1a265c1c3fd9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sa.text(
        "ALTER TABLE session_clock ADD COLUMN IF NOT EXISTS touched_car_ids_json VARCHAR DEFAULT '[]'"
    ))


def downgrade() -> None:
    op.execute(sa.text("ALTER TABLE session_clock DROP COLUMN IF EXISTS touched_car_ids_json"))
