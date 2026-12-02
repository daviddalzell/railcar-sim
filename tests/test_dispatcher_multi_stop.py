# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: MIT

"""Multi-stop dispatch route tests (issue #80): carry-forward between stops,
per-stop capacity, backward-move detection, excluded_car_ids correctness,
claimed_ids across stops, and the end-to-end build-plan/DispatchPlanStop path."""

import json

import pytest
from fastapi.testclient import TestClient

from auth import get_current_user
from database import get_db
from main import app
from models import DispatchPlan, Location
from routers.dispatcher import _run_multi_stop_build
from tests.conftest import make_car, make_dispatch_plan_stop, make_location, make_waybill

_ADMIN = {"id": "adm1", "email": "admin@test.com", "role": "admin"}


@pytest.fixture()
def admin_client(db_session):
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_current_user] = lambda: _ADMIN
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def test_car_picked_up_at_stop_one_rides_through_to_stop_two(db_session):
    """A car already sitting in stop 1's area, destined for stop 2's area,
    is picked up at stop 1 (not set out there) and delivered at stop 2 —
    the whole point of `carried` threading between stops."""
    area1 = Location(name="Area One", car_capacity=20)
    area2 = Location(name="Area Two", car_capacity=20)
    db_session.add_all([area1, area2])
    db_session.flush()
    origin = make_location(db_session, "Staging", "staging")
    dest = make_location(db_session, "Yard", "yard")
    track1 = make_location(db_session, "Track One", "industry")
    track1.location_id = area1.id
    track2 = make_location(db_session, "Track Two", "industry")
    track2.location_id = area2.id
    db_session.flush()

    car = make_car(db_session, "boxcar", track1.id)
    make_waybill(db_session, track1.id, track2.id, car_id=car.id, slot_index=0)
    db_session.commit()

    stops, warnings = _run_multi_stop_build(origin.id, [area1.id, area2.id], dest.id, db_session)
    assert car.id in {c.id for c in stops[0]["pickups"]}
    assert car.id not in {c.id for c in stops[0]["setouts"]}
    assert car.id in {c.id for c in stops[1]["setouts"]}
    assert car.id not in {c.id for c in stops[1]["pickups"]}


def test_mismatch_warning_fires_at_a_middle_stop_not_just_the_last(db_session):
    area1 = Location(name="Area One", car_capacity=20)
    area2 = Location(name="Area Two", car_capacity=20)
    db_session.add_all([area1, area2])
    db_session.flush()
    origin = make_location(db_session, "Staging", "staging")
    chosen_dest = make_location(db_session, "North Yard", "yard")
    other_dest = make_location(db_session, "South Yard", "yard")
    track1 = make_location(db_session, "Track One", "yard")
    track1.location_id = area1.id
    track2 = make_location(db_session, "Track Two", "yard")
    track2.location_id = area2.id
    db_session.flush()

    # Sits in stop 1's area, destined for a yard/staging track OTHER than the
    # chosen final destination — a mismatch at the FIRST stop, not the last.
    car = make_car(db_session, "boxcar", track1.id)
    make_waybill(db_session, track1.id, other_dest.id, car_id=car.id, slot_index=0)
    db_session.commit()

    stops, warnings = _run_multi_stop_build(origin.id, [area1.id, area2.id], chosen_dest.id, db_session)
    assert car.id in {c.id for c in stops[0]["pickups"]}
    assert any("Area One" in w and "North Yard" in w for w in warnings)


def test_backward_destination_is_excluded_with_a_warning_not_silently_dropped(db_session):
    """A car whose destination is an area already passed isn't reachable by
    this forward-only pass — it must be excluded with an explicit warning,
    not just vanish with no explanation."""
    area1 = Location(name="Area One", car_capacity=20)
    area2 = Location(name="Area Two", car_capacity=20)
    db_session.add_all([area1, area2])
    db_session.flush()
    origin = make_location(db_session, "Staging", "staging")
    dest = make_location(db_session, "Yard", "yard")
    track1 = make_location(db_session, "Track One", "industry")
    track1.location_id = area1.id
    track2 = make_location(db_session, "Track Two", "industry")
    track2.location_id = area2.id
    db_session.flush()

    # Sits in stop 2's area, destined for stop 1's area — already passed.
    car = make_car(db_session, "boxcar", track2.id)
    make_waybill(db_session, track2.id, track1.id, car_id=car.id, slot_index=0)
    db_session.commit()

    stops, warnings = _run_multi_stop_build(origin.id, [area1.id, area2.id], dest.id, db_session)
    all_car_ids = {c.id for stop in stops for role in ("setouts", "pickups", "spots") for c in stop[role]}
    assert car.id not in all_car_ids
    assert any("Area Two" in w and "earlier on this route" in w for w in warnings)


def test_excluded_car_id_removed_even_when_it_is_a_stop_one_pickup_not_an_origin_car(db_session):
    """Review fix: excluded_car_ids must exclude a car at ANY stop, not just
    origin-boarded cars — this is the actual bug the multi-stop rewrite
    could have reintroduced if exclusion were only checked once."""
    area1 = Location(name="Area One", car_capacity=20)
    area2 = Location(name="Area Two", car_capacity=20)
    db_session.add_all([area1, area2])
    db_session.flush()
    origin = make_location(db_session, "Staging", "staging")
    dest = make_location(db_session, "Yard", "yard")
    track1 = make_location(db_session, "Track One", "yard")
    track1.location_id = area1.id
    db_session.flush()

    car = make_car(db_session, "boxcar", track1.id)
    make_waybill(db_session, track1.id, dest.id, car_id=car.id, slot_index=0)
    db_session.commit()

    stops, _ = _run_multi_stop_build(
        origin.id, [area1.id, area2.id], dest.id, db_session, excluded_car_ids={car.id}
    )
    assert car.id not in {c.id for c in stops[0]["pickups"]}


def test_excluded_car_ids_does_not_backfill_across_a_stop_capacity_cap(db_session):
    """The pre-#80 invariant, now checked for a non-origin stop: removing an
    excluded car must shrink that stop's setouts by one — it must never let
    a different, bumped car backfill the freed slot."""
    area1 = Location(name="Area One", car_capacity=2)
    db_session.add(area1)
    db_session.flush()
    origin = make_location(db_session, "Staging", "staging")
    dest = make_location(db_session, "Yard", "yard")
    track1 = make_location(db_session, "Track One", "industry")
    track1.location_id = area1.id
    db_session.flush()

    cars = [make_car(db_session, "boxcar", origin.id) for _ in range(3)]
    for car in cars:
        make_waybill(db_session, origin.id, track1.id, car_id=car.id, slot_index=0)
    db_session.commit()

    preview_stops, _ = _run_multi_stop_build(origin.id, [area1.id], dest.id, db_session)
    assert [c.id for c in preview_stops[0]["setouts"]] == [cars[0].id, cars[1].id]  # cars[2] bumped by capacity

    built_stops, _ = _run_multi_stop_build(
        origin.id, [area1.id], dest.id, db_session, excluded_car_ids={cars[0].id}
    )
    assert [c.id for c in built_stops[0]["setouts"]] == [cars[1].id]  # not [cars[1], cars[2]]


def test_locomotive_never_appears_as_a_pickup_at_a_later_stop(db_session):
    area1 = Location(name="Area One", car_capacity=20)
    area2 = Location(name="Area Two", car_capacity=20)
    db_session.add_all([area1, area2])
    db_session.flush()
    origin = make_location(db_session, "Staging", "staging")
    dest = make_location(db_session, "Yard", "yard")
    track2 = make_location(db_session, "Track Two", "yard")
    track2.location_id = area2.id
    db_session.flush()

    loco = make_car(db_session, "locomotive", track2.id)
    make_waybill(db_session, track2.id, dest.id, car_id=loco.id, slot_index=0)
    db_session.commit()

    stops, _ = _run_multi_stop_build(origin.id, [area1.id, area2.id], dest.id, db_session)
    all_car_ids = {c.id for stop in stops for role in ("setouts", "pickups", "spots") for c in stop[role]}
    assert loco.id not in all_car_ids


def test_car_with_no_active_waybill_does_not_crash_the_build(db_session):
    area1 = Location(name="Area One", car_capacity=20)
    db_session.add(area1)
    db_session.flush()
    origin = make_location(db_session, "Staging", "staging")
    dest = make_location(db_session, "Yard", "yard")
    track1 = make_location(db_session, "Track One", "yard")
    track1.location_id = area1.id
    db_session.flush()

    make_car(db_session, "boxcar", track1.id)  # no waybill at all
    db_session.commit()

    stops, warnings = _run_multi_stop_build(origin.id, [area1.id], dest.id, db_session)
    assert stops[0]["setouts"] == []
    assert stops[0]["pickups"] == []
    assert stops[0]["spots"] == []


def test_low_capacity_earlier_stop_bumps_cars_without_affecting_a_later_higher_capacity_stop(db_session):
    """Mirrors the exact scenario worked through during planning: stop 1 has
    lower capacity than stop 2. Overflow destined for stop 1 is bumped THERE
    specifically (with a warning naming it), removed from `carried` so it
    doesn't silently reappear or vanish elsewhere, and stop 2's own capacity
    is entirely unaffected by stop 1 being the bottleneck."""
    area1 = Location(name="Area One", car_capacity=2)
    area2 = Location(name="Area Two", car_capacity=20)
    db_session.add_all([area1, area2])
    db_session.flush()
    origin = make_location(db_session, "Staging", "staging")
    dest = make_location(db_session, "Yard", "yard")
    track1 = make_location(db_session, "Track One", "industry")
    track1.location_id = area1.id
    track2 = make_location(db_session, "Track Two", "industry")
    track2.location_id = area2.id
    db_session.flush()

    # 3 cars at origin, all destined for area1 (the low-capacity stop) —
    # none destined for area2 at all.
    cars = [make_car(db_session, "boxcar", origin.id) for _ in range(3)]
    for car in cars:
        make_waybill(db_session, origin.id, track1.id, car_id=car.id, slot_index=0)
    db_session.commit()

    stops, warnings = _run_multi_stop_build(origin.id, [area1.id, area2.id], dest.id, db_session)
    assert len(stops[0]["setouts"]) == 2  # capacity 2 — only 2 of 3 fit
    assert any("Area One" in w and "capacity" in w for w in warnings)
    # The bumped car must not resurface anywhere at stop 2 (or vanish unexplained
    # from the overall car count — it simply isn't part of this build at all).
    assert stops[1]["setouts"] == [] and stops[1]["pickups"] == [] and stops[1]["spots"] == []
    all_car_ids = {c.id for stop in stops for role in ("setouts", "pickups", "spots") for c in stop[role]}
    assert len(all_car_ids) == 2  # exactly the 2 that fit at stop 1 — the 3rd is left for a future trip


def test_claimed_by_another_plans_second_stop_is_excluded(db_session):
    """claimed_ids must traverse every stop of every other non-complete plan,
    not just a flat field on DispatchPlan — a car claimed by another plan's
    SECOND stop must still be excluded from a fresh build."""
    area1 = Location(name="Area One", car_capacity=20)
    db_session.add(area1)
    db_session.flush()
    origin = make_location(db_session, "Staging", "staging")
    dest = make_location(db_session, "Yard", "yard")
    track1 = make_location(db_session, "Track One", "yard")
    track1.location_id = area1.id
    db_session.flush()

    claimed_car = make_car(db_session, "boxcar", track1.id)
    make_waybill(db_session, track1.id, dest.id, car_id=claimed_car.id, slot_index=0)
    db_session.commit()

    other_plan = DispatchPlan(plan_type="switching", status="draft", built_at=0)
    db_session.add(other_plan)
    db_session.flush()
    make_dispatch_plan_stop(db_session, other_plan.id, area1.id, position=0)  # empty first stop
    make_dispatch_plan_stop(
        db_session, other_plan.id, area1.id, position=1,
        pickup_ids=[claimed_car.id],  # claimed by the SECOND stop specifically
    )
    db_session.commit()

    stops, _ = _run_multi_stop_build(origin.id, [area1.id], dest.id, db_session)
    assert claimed_car.id not in {c.id for c in stops[0]["pickups"]}


def test_build_plan_endpoint_creates_one_dispatch_plan_stop_per_location(admin_client, db_session):
    """End-to-end: the new location_ids request field creates exactly one
    DispatchPlanStop row per entry, in order, and the response carries both
    the back-compat flat fields (stop 0) and the new stops array."""
    area1 = Location(name="Area One", car_capacity=20)
    area2 = Location(name="Area Two", car_capacity=20)
    db_session.add_all([area1, area2])
    db_session.flush()
    origin = make_location(db_session, "Staging", "staging")
    dest = make_location(db_session, "Yard", "yard")
    track1 = make_location(db_session, "Track One", "yard")
    track1.location_id = area1.id
    db_session.flush()

    car = make_car(db_session, "boxcar", track1.id)
    make_waybill(db_session, track1.id, dest.id, car_id=car.id, slot_index=0)
    db_session.commit()

    r = admin_client.post("/api/dispatcher/build-plan", json={
        "origin_location_id": origin.id,
        "location_ids": [area1.id, area2.id],
        "destination_location_id": dest.id,
    })
    assert r.status_code == 200
    data = r.json()
    assert len(data["stops"]) == 2
    assert data["stops"][0]["location_id"] == area1.id
    assert data["stops"][1]["location_id"] == area2.id
    assert data["location_id"] == area1.id  # back-compat: stop-0 fields
    assert [c["id"] for c in data["pickups"]] == [car.id]

    plan = db_session.get(DispatchPlan, data["id"])
    assert len(plan.stops) == 2
    assert [s.position for s in sorted(plan.stops, key=lambda s: s.position)] == [0, 1]
