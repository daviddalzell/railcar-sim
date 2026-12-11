# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

"""add demo_image_quota table

Revision ID: 9d4b7a2f1c63
Revises: 77ab828ed45e
Create Date: 2026-12-11
"""

import sqlalchemy as sa
from alembic import op

revision = "9d4b7a2f1c63"
down_revision = "77ab828ed45e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sa.text("""
        CREATE TABLE IF NOT EXISTS public.demo_image_quota (
            id SERIAL PRIMARY KEY,
            email VARCHAR NOT NULL UNIQUE,
            stylize_count INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now()
        )
    """))


def downgrade() -> None:
    op.drop_table("demo_image_quota", schema="public")
