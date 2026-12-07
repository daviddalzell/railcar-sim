# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

"""Add dispatch_plan_stop for multi-stop dispatch routes

Revision ID: 1a265c1c3fd9
Revises: a33a51517aea
Create Date: 2026-12-01
"""
from alembic import op

revision = "1a265c1c3fd9"
down_revision = "a33a51517aea"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE IF NOT EXISTS dispatch_plan_stop (
        id SERIAL PRIMARY KEY,
        plan_id INTEGER NOT NULL REFERENCES dispatch_plan(id),
        location_id INTEGER NOT NULL REFERENCES locations(id),
        position INTEGER NOT NULL,
        setout_ids_json TEXT DEFAULT '[]',
        pickup_ids_json TEXT DEFAULT '[]',
        spots_ids_json TEXT DEFAULT '[]',
        available_spots INTEGER DEFAULT 0,
        special_instructions TEXT,
        status TEXT DEFAULT 'pending'
    )""")
    op.execute("""
        INSERT INTO dispatch_plan_stop (plan_id, location_id, position, setout_ids_json, pickup_ids_json, spots_ids_json, available_spots)
        SELECT id, location_id, 0, setout_ids_json, pickup_ids_json, spots_ids_json, available_spots
        FROM dispatch_plan WHERE location_id IS NOT NULL
    """)
    op.execute("ALTER TABLE dispatch_plan DROP COLUMN IF EXISTS location_id")
    op.execute("ALTER TABLE dispatch_plan DROP COLUMN IF EXISTS setout_ids_json")
    op.execute("ALTER TABLE dispatch_plan DROP COLUMN IF EXISTS pickup_ids_json")
    op.execute("ALTER TABLE dispatch_plan DROP COLUMN IF EXISTS spots_ids_json")
    op.execute("ALTER TABLE dispatch_plan DROP COLUMN IF EXISTS available_spots")


def downgrade() -> None:
    op.execute("ALTER TABLE dispatch_plan ADD COLUMN IF NOT EXISTS location_id INTEGER REFERENCES locations(id)")
    op.execute("ALTER TABLE dispatch_plan ADD COLUMN IF NOT EXISTS setout_ids_json TEXT DEFAULT '[]'")
    op.execute("ALTER TABLE dispatch_plan ADD COLUMN IF NOT EXISTS pickup_ids_json TEXT DEFAULT '[]'")
    op.execute("ALTER TABLE dispatch_plan ADD COLUMN IF NOT EXISTS spots_ids_json TEXT DEFAULT '[]'")
    op.execute("ALTER TABLE dispatch_plan ADD COLUMN IF NOT EXISTS available_spots INTEGER DEFAULT 0")
    op.execute("""
        UPDATE dispatch_plan dp
        SET location_id = s.location_id,
            setout_ids_json = s.setout_ids_json,
            pickup_ids_json = s.pickup_ids_json,
            spots_ids_json = s.spots_ids_json,
            available_spots = s.available_spots
        FROM dispatch_plan_stop s
        WHERE s.plan_id = dp.id AND s.position = 0
    """)
    op.execute("DROP TABLE IF EXISTS dispatch_plan_stop")
