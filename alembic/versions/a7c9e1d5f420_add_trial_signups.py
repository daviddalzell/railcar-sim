# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

"""add trial_signups table

Revision ID: a7c9e1d5f420
Revises: a33a51517aea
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
            confirm_token VARCHAR NOT NULL UNIQUE,
            tenant_slug VARCHAR,
            confirmed_at TIMESTAMP WITHOUT TIME ZONE,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now(),
            last_sent_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now()
        )
    """))


def downgrade() -> None:
    op.drop_table("trial_signups", schema="public")
