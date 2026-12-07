# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

import importlib.util
import os
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault("AUTH_DISABLED", "true")

# The e2e suite imports Playwright. Skip collecting it entirely when Playwright
# is not installed (the unit-test CI job and the local pre-commit hook install
# only requirements.txt), so `pytest tests/` never fails on an import error.
# The e2e CI job installs requirements-dev.txt, so Playwright is present there.
if importlib.util.find_spec("playwright") is None:
    collect_ignore_glob = ["e2e/*"]

from database import Base, get_db
from main import app
from models import Car, CommodityCarTypeMap, DispatchPlanStop, Industry, Track, Waybill


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = Session()
    yield session
    session.close()
    engine.dispose()


@pytest.fixture()
def client(db_session):
    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


# ── Factory helpers ────────────────────────────────────────────────────────────

def make_location(db, name, loc_type="staging"):
    loc = Track(name=name, location_type=loc_type)
    db.add(loc)
    db.flush()
    return loc


def make_industry(db, name, location_id, role="consumer",
                  inbound_commodities="", inbound_car_types="",
                  outbound_commodities="", outbound_car_types=""):
    ind = Industry(
        name=name,
        location_id=location_id,
        industry_role=role,
        commodities=inbound_commodities,
        inbound_car_types=inbound_car_types,
        outbound_commodities=outbound_commodities,
        outbound_car_types=outbound_car_types,
        accepted_car_types="",
    )
    db.add(ind)
    db.flush()
    return ind


def make_car(db, car_type="boxcar", location_id=None):
    car = Car(car_type=car_type, current_location_id=location_id)
    db.add(car)
    db.flush()
    return car


def make_waybill(db, origin_id, destination_id, is_empty=False,
                 required_car_type=None, industry_id=None,
                 car_id=None, slot_index=None, name=""):
    wb = Waybill(
        name=name,
        origin_id=origin_id,
        destination_id=destination_id,
        is_empty=is_empty,
        required_car_type=required_car_type,
        industry_id=industry_id,
        car_id=car_id,
        slot_index=slot_index,
        commodity="",
    )
    db.add(wb)
    db.flush()
    return wb


def make_commodity_map(db, commodity, car_type):
    entry = CommodityCarTypeMap(commodity=commodity, car_type=car_type)
    db.add(entry)
    db.flush()
    return entry


def make_dispatch_plan_stop(db, plan_id, location_id, position=0,
                            setout_ids=None, pickup_ids=None, spots_ids=None,
                            available_spots=0):
    import json as _json
    stop = DispatchPlanStop(
        plan_id=plan_id,
        location_id=location_id,
        position=position,
        setout_ids_json=_json.dumps(setout_ids or []),
        pickup_ids_json=_json.dumps(pickup_ids or []),
        spots_ids_json=_json.dumps(spots_ids or []),
        available_spots=available_spots,
    )
    db.add(stop)
    db.flush()
    return stop
