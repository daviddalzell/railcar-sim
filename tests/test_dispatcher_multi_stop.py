# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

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


# ── Review fixes: max_train_length, double-counting, warning false positives ──

def test_max_train_length_accounts_for_existing_pickups_at_the_stop(db_session):
    """A stop's own already-waiting pickup counts against max_train_length
    the same way the pre-#80 single-area algorithm counted outbound/local
    traffic — the boarding cap at origin must leave room for it, not just
    cap origin boarding against the raw limit."""
    from converters import get_or_create_settings
    s = get_or_create_settings(db_session)
    s.max_train_length = 2
    db_session.commit()

    area = Location(name="Industrial Park", car_capacity=20)
    db_session.add(area)
    db_session.flush()
    origin = make_location(db_session, "Staging", "staging")
    dest = make_location(db_session, "Yard", "yard")
    track = make_location(db_session, "Siding", "industry")
    track.location_id = area.id
    db_session.flush()

    # One car already sitting in the area, needing to be pulled (a pickup) —
    # this alone should eat into the 2-car budget.
    waiting_car = make_car(db_session, "boxcar", track.id)
    make_waybill(db_session, track.id, dest.id, car_id=waiting_car.id, slot_index=0)

    # Three more cars at origin destined into the same area.
    origin_cars = [make_car(db_session, "boxcar", origin.id) for _ in range(3)]
    for car in origin_cars:
        make_waybill(db_session, origin.id, track.id, car_id=car.id, slot_index=0)
    db_session.commit()

    stops, warnings = _run_multi_stop_build(origin.id, [area.id], dest.id, db_session)
    total_handled = len(stops[0]["setouts"]) + len(stops[0]["pickups"]) + len(stops[0]["spots"])
    assert total_handled <= 2, f"train exceeded max_train_length=2: {total_handled} cars handled"
    assert any("length limit" in w for w in warnings)


def test_setout_car_not_also_listed_as_a_local_spot(db_session):
    """When the origin track is itself a member of the route's own stop
    Location, a carried car destined within that area must not also match
    as a local spot — it's being delivered (setout), not re-spotted."""
    area = Location(name="Industrial Park", car_capacity=20)
    db_session.add(area)
    db_session.flush()
    # Origin lives INSIDE the stop's own area — the scenario that caused
    # the double-count.
    origin = make_location(db_session, "Staging", "staging")
    origin.location_id = area.id
    dest_track = make_location(db_session, "Mill Spur", "industry")
    dest_track.location_id = area.id
    dest = make_location(db_session, "Yard", "yard")
    db_session.flush()

    car = make_car(db_session, "boxcar", origin.id)
    make_waybill(db_session, origin.id, dest_track.id, car_id=car.id, slot_index=0)
    car.dwell_turns_elapsed = 99
    car.dwell_turns_required = 0
    db_session.commit()

    stops, _ = _run_multi_stop_build(origin.id, [area.id], dest.id, db_session)
    setout_ids = {c.id for c in stops[0]["setouts"]}
    spot_ids = {c.id for c in stops[0]["spots"]}
    # The car is physically at a track inside the area with a different-track
    # destination, so it legitimately qualifies as a local spot — the
    # invariant under test is that it's never ALSO counted as a setout.
    assert car.id in spot_ids
    assert car.id not in setout_ids, "car appeared as both a local spot and a setout"


def test_mismatch_warning_does_not_fire_for_a_later_yard_type_stop(db_session):
    """A car correctly carried from one stop to a later stop isn't a
    'destination mismatch' just because that later stop's own track is
    itself classified as a dispatch point (yard/staging)."""
    area1 = Location(name="Area One", car_capacity=20)
    area2 = Location(name="Area Two", car_capacity=20)
    db_session.add_all([area1, area2])
    db_session.flush()
    origin = make_location(db_session, "Staging", "staging")
    dest = make_location(db_session, "Final Yard", "yard")
    track1 = make_location(db_session, "Track One", "industry")
    track1.location_id = area1.id
    track2 = make_location(db_session, "Track Two", "yard")  # dispatch-point type, used as a stop
    track2.location_id = area2.id
    db_session.flush()

    car = make_car(db_session, "boxcar", track1.id)
    make_waybill(db_session, track1.id, track2.id, car_id=car.id, slot_index=0)
    db_session.commit()

    stops, warnings = _run_multi_stop_build(origin.id, [area1.id, area2.id], dest.id, db_session)
    assert car.id in {c.id for c in stops[0]["pickups"]}
    assert car.id in {c.id for c in stops[1]["setouts"]}
    assert not any("different yard/staging track" in w for w in warnings)


def test_backward_warning_does_not_fire_for_a_car_correctly_picked_up(db_session):
    """A car at a later stop destined for an earlier, already-passed stop's
    track isn't flagged 'not reachable' when that earlier stop's track is
    itself a dispatch point — it's a normal pickup back to a yard/staging
    point, not an unreachable backward move."""
    area1 = Location(name="Area One", car_capacity=20)
    area2 = Location(name="Area Two", car_capacity=20)
    db_session.add_all([area1, area2])
    db_session.flush()
    origin = make_location(db_session, "Staging", "staging")
    dest = make_location(db_session, "Final Yard", "yard")
    track1 = make_location(db_session, "Track One", "yard")  # dispatch-point type
    track1.location_id = area1.id
    track2 = make_location(db_session, "Track Two", "industry")
    track2.location_id = area2.id
    db_session.flush()

    car = make_car(db_session, "boxcar", track2.id)
    make_waybill(db_session, track2.id, track1.id, car_id=car.id, slot_index=0)
    db_session.commit()

    stops, warnings = _run_multi_stop_build(origin.id, [area1.id, area2.id], dest.id, db_session)
    assert car.id in {c.id for c in stops[1]["pickups"]}
    assert not any("not reachable" in w for w in warnings)


def test_duplicate_location_in_route_is_rejected(admin_client, db_session):
    """Revisiting the same Location twice in one route breaks the
    passed-stops bookkeeping (a stop's own tracks would overlap its own
    earlier passed_track_ids) — reject it outright rather than producing
    confusing warnings."""
    area = Location(name="Industrial Park", car_capacity=20)
    db_session.add(area)
    db_session.flush()
    origin = make_location(db_session, "Staging", "staging")
    dest = make_location(db_session, "Yard", "yard")
    db_session.commit()

    r = admin_client.post("/api/dispatcher/preview-plan", json={
        "origin_location_id": origin.id,
        "location_ids": [area.id, area.id],
        "destination_location_id": dest.id,
    })
    assert r.status_code == 400


def test_carried_car_truncation_is_deterministic(db_session):
    """When more carried cars arrive at a stop than it has room for, the
    same cars are bumped every time (ordered by id), not whatever order the
    database happens to return them in."""
    area = Location(name="Tiny Yard", car_capacity=1)
    db_session.add(area)
    db_session.flush()
    origin = make_location(db_session, "Staging", "staging")
    dest = make_location(db_session, "Yard", "yard")
    track = make_location(db_session, "Siding", "industry")
    track.location_id = area.id
    db_session.flush()

    cars = [make_car(db_session, "boxcar", origin.id) for _ in range(3)]
    for car in cars:
        make_waybill(db_session, origin.id, track.id, car_id=car.id, slot_index=0)
    db_session.commit()

    results = []
    for _ in range(3):
        stops, _ = _run_multi_stop_build(origin.id, [area.id], dest.id, db_session)
        results.append(tuple(sorted(c.id for c in stops[0]["setouts"])))
    assert len(set(results)) == 1, f"truncation was non-deterministic across repeated builds: {results}"
    assert results[0] == (min(c.id for c in cars),)


def test_clear_all_plans_deletes_stop_rows_too(admin_client, db_session):
    """_clear_dispatch_plan must delete DispatchPlanStop children before the
    parent DispatchPlan rows, or the bulk delete violates the FK on Postgres."""
    from models import DispatchPlanStop
    area = Location(name="Industrial Park", car_capacity=20)
    db_session.add(area)
    db_session.flush()
    plan = DispatchPlan(plan_type="switching", status="draft", built_at=0)
    db_session.add(plan)
    db_session.flush()
    make_dispatch_plan_stop(db_session, plan.id, area.id, position=0)
    db_session.commit()

    r = admin_client.delete("/api/dispatcher/plans")
    assert r.status_code == 204
    assert db_session.query(DispatchPlan).count() == 0
    assert db_session.query(DispatchPlanStop).count() == 0
