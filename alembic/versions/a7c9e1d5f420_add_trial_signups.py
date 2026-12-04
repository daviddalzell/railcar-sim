"""add trial_signups table

Revision ID: a7c9e1d5f420
Revises: 1a265c1c3fd9
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op

revision = "a7c9e1d5f420"
down_revision = "a33a51517aea"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sa.text("""
        CREATE TABLE IF NOT EXISTS public.trial_signups (
            id SERIAL PRIMARY KEY,
            email VARCHAR NOT NULL UNIQUE,
            railway_name VARCHAR NOT NULL,
            tenant_slug VARCHAR NOT NULL,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now()
        )
    """))


def downgrade() -> None:
    op.drop_table("trial_signups", schema="public")
