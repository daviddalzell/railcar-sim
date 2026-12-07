# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

import logging
import os
from pathlib import Path
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from starlette.requests import Request

logger = logging.getLogger("waypoint")

DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///./railcar.db")

_is_sqlite = DATABASE_URL.startswith("sqlite")
_connect_args = {"check_same_thread": False} if _is_sqlite else {}
engine = create_engine(DATABASE_URL, connect_args=_connect_args)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


def get_db(request: Request = None):
    db = SessionLocal()
    if not _is_sqlite and request is not None:
        tenant = getattr(request.state, "tenant", None)
        schema = getattr(tenant, "schema_name", None) if tenant else None
        if schema and schema != "public":
            # Re-set search_path at the start of every transaction so it survives
            # PgBouncer transaction-mode pooling (which may reassign the server
            # connection between transactions, losing session-level SET settings).
            @event.listens_for(db, "after_begin")
            def _set_search_path(session, transaction, connection):
                connection.execute(text(f"SET LOCAL search_path TO {schema}, public"))
    try:
        yield db
    finally:
        db.close()


DEFAULT_CAR_TYPES = [
    "boxcar", "flatcar", "gondola", "tank car", "hopper",
    "covered hopper", "refrigerator car", "caboose", "passenger car", "locomotive", "other",
]


def init_db():
    from models import Car, CarType, Location, Track, Industry, Waybill, MovementLog, CommodityCarTypeMap, LayoutSettings, SessionClock, DispatchPlan, DispatchPlanStop, Tenant  # noqa: F401
    if not _is_sqlite:
        # Postgres schema is managed by Alembic; never call create_all() here.
        _seed_defaults()
        return
    Base.metadata.create_all(bind=engine)
    # SQLite only: run column migrations so older local databases stay compatible.
    with engine.connect() as conn:
        try:
            conn.execute(text("ALTER TABLE waybills ADD COLUMN required_car_type TEXT"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE industries ADD COLUMN industry_role TEXT DEFAULT 'consumer'"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE industries ADD COLUMN inbound_car_types TEXT DEFAULT ''"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE industries ADD COLUMN outbound_commodities TEXT DEFAULT ''"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE industries ADD COLUMN outbound_car_types TEXT DEFAULT ''"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE car_types ADD COLUMN default_photo_path TEXT"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE tracks ADD COLUMN location_id INTEGER REFERENCES locations(id)"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE locations ADD COLUMN position INTEGER"))
            conn.execute(text("UPDATE locations SET position = id WHERE position IS NULL"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE tracks ADD COLUMN position INTEGER"))
            conn.execute(text("UPDATE tracks SET position = id WHERE position IS NULL"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE industries ADD COLUMN position INTEGER"))
            conn.execute(text("UPDATE industries SET position = id WHERE position IS NULL"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE dispatch_plan ADD COLUMN power_ids_json TEXT DEFAULT '[]'"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE dispatch_plan ADD COLUMN caboose_id INTEGER REFERENCES cars(id)"))
            conn.commit()
        except Exception:
            pass
        for col, defn in [
            ("train_number",          "TEXT"),
            ("train_name",            "TEXT"),
            ("departure_time",        "TEXT"),
            ("engineer",              "TEXT"),
            ("conductor",             "TEXT"),
            ("special_instructions",  "TEXT"),
            ("status",                "TEXT DEFAULT 'draft'"),
        ]:
            try:
                conn.execute(text(f"ALTER TABLE dispatch_plan ADD COLUMN {col} {defn}"))
                conn.commit()
            except Exception:
                pass
        try:
            conn.execute(text("ALTER TABLE layout_settings ADD COLUMN ops_mode TEXT DEFAULT 'free'"))
            conn.commit()
        except Exception:
            pass
        for col, table, defn in [
            ("car_capacity",     "locations",     "INTEGER"),
            ("spot_numbers",     "industries",    "TEXT DEFAULT ''"),
            ("cp_session_count", "cars",          "INTEGER DEFAULT 0"),
            ("operator_email",   "movement_logs", "TEXT"),
            ("warnings_json",    "dispatch_plan", "TEXT DEFAULT '[]'"),
            ("max_train_length", "layout_settings", "INTEGER"),
            ("light_weight",     "cars",          "INTEGER"),
            ("load_limit",       "cars",          "INTEGER"),
            ("capacity",         "cars",          "INTEGER"),
            ("built_date",       "cars",          "TEXT"),
            ("reweigh_date",     "cars",          "TEXT"),
            ("reweigh_location", "cars",          "TEXT"),
            ("cots_date",        "cars",          "TEXT"),
            ("cots_location",    "cars",          "TEXT"),
            ("avg_monthly_carloads", "industries", "INTEGER"),
            ("dwell_multiplier", "industries",    "REAL DEFAULT 1.0"),
            ("base_dwell_turns", "commodity_car_type_map", "INTEGER DEFAULT 1"),
            ("dwell_turns_required", "cars",      "INTEGER DEFAULT 0"),
            ("dwell_turns_elapsed",  "cars",      "INTEGER DEFAULT 0"),
        ]:
            try:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {defn}"))
                conn.commit()
            except Exception:
                pass
        # Issue #80: dispatch_plan's location_id/setout_ids_json/pickup_ids_json/
        # spots_ids_json/available_spots moved to dispatch_plan_stop (one row
        # per route stop). Backfill any pre-existing single-area plans into a
        # stop-0 row, then drop the old columns — guarded by an explicit
        # column-existence check (not try/except) since SQLite can't DROP
        # COLUMN on location_id while it's still referenced by its own FK
        # clause, so this needs a full table-rebuild, and a half-finished
        # multi-statement DDL sequence is worse than skipping it outright.
        try:
            old_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(dispatch_plan)")).fetchall()}
        except Exception:
            old_cols = set()
        if "location_id" in old_cols:
            try:
                conn.execute(text("""
                    INSERT INTO dispatch_plan_stop (plan_id, location_id, position, setout_ids_json, pickup_ids_json, spots_ids_json, available_spots)
                    SELECT id, location_id, 0, setout_ids_json, pickup_ids_json, spots_ids_json, available_spots
                    FROM dispatch_plan
                    WHERE location_id IS NOT NULL
                      AND NOT EXISTS (SELECT 1 FROM dispatch_plan_stop WHERE dispatch_plan_stop.plan_id = dispatch_plan.id)
                """))
                conn.commit()
                conn.execute(text("ALTER TABLE dispatch_plan RENAME TO dispatch_plan_old"))
                conn.execute(text("""
                    CREATE TABLE dispatch_plan (
                        id INTEGER PRIMARY KEY,
                        plan_type VARCHAR,
                        origin_location_id INTEGER REFERENCES tracks(id),
                        destination_location_id INTEGER REFERENCES tracks(id),
                        power_ids_json VARCHAR,
                        caboose_id INTEGER REFERENCES cars(id),
                        built_at FLOAT,
                        status VARCHAR,
                        train_number VARCHAR,
                        train_name VARCHAR,
                        departure_time VARCHAR,
                        engineer VARCHAR,
                        conductor VARCHAR,
                        special_instructions VARCHAR,
                        warnings_json VARCHAR
                    )
                """))
                conn.execute(text("""
                    INSERT INTO dispatch_plan (id, plan_type, origin_location_id, destination_location_id,
                        power_ids_json, caboose_id, built_at, status, train_number, train_name,
                        departure_time, engineer, conductor, special_instructions, warnings_json)
                    SELECT id, plan_type, origin_location_id, destination_location_id,
                        power_ids_json, caboose_id, built_at, status, train_number, train_name,
                        departure_time, engineer, conductor, special_instructions, warnings_json
                    FROM dispatch_plan_old
                """))
                conn.execute(text("DROP TABLE dispatch_plan_old"))
                conn.commit()
            except Exception:
                conn.rollback()
                logger.warning(
                    "SQLite dispatch_plan -> dispatch_plan_stop migration failed and was "
                    "rolled back — existing plans still have their legacy columns and will "
                    "retry on next startup.", exc_info=True,
                )
        try:
            conn.execute(text("ALTER TABLE dispatch_plan_stop ADD COLUMN special_instructions TEXT"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE dispatch_plan_stop ADD COLUMN status TEXT DEFAULT 'pending'"))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text("ALTER TABLE session_clock ADD COLUMN touched_car_ids_json TEXT DEFAULT '[]'"))
            conn.commit()
        except Exception:
            pass
        # One-time migration: move producer industries' data to outbound fields
        conn.execute(text("""
            UPDATE industries
            SET outbound_commodities = commodities,
                outbound_car_types   = accepted_car_types,
                commodities          = '',
                accepted_car_types   = ''
            WHERE industry_role = 'producer'
              AND (outbound_commodities IS NULL OR outbound_commodities = '')
        """))
        conn.commit()
    _seed_defaults()


def _seed_defaults():
    from models import CarType  # noqa: F401 — local import avoids circular dep
    db = SessionLocal()
    try:
        if db.query(CarType).count() == 0:
            for name in DEFAULT_CAR_TYPES:
                db.add(CarType(name=name))
            db.commit()
        else:
            existing = {ct.name for ct in db.query(CarType).all()}
            for name in DEFAULT_CAR_TYPES:
                if name not in existing:
                    db.add(CarType(name=name))
            db.commit()
        # Auto-assign bundled default images for car types that have none set
        static_dir = Path("static/images/car-types")
        if static_dir.exists():
            for ct in db.query(CarType).all():
                if ct.default_photo_path:
                    continue
                slug = ct.name.replace(" ", "-")
                for ext in (".svg", ".png", ".jpg", ".jpeg", ".webp"):
                    candidate = static_dir / f"{slug}{ext}"
                    if candidate.exists():
                        ct.default_photo_path = str(candidate)
                        break
            db.commit()
    finally:
        db.close()
