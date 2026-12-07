# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

import json
import time

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import nullslast
from sqlalchemy.orm import Session
from starlette.requests import Request

from auth import require_admin
from database import get_db
from models import Car, DispatchPlan, DispatchPlanStop, Industry, Location, POWER_CAR_TYPES, Track
from converters import car_to_dict, dispatch_plan_to_dict, get_or_create_settings
from schemas import (
    DispatchBuildRequest, DispatchPlanIdentityUpdate, DispatchPowerUpdate,
    DispatchPlanStatusUpdate, DispatchRebuildRequest,
)

router = APIRouter(prefix="/api", tags=["dispatcher"])


def _get_active_waybill(car: Car):
    return next((w for w in car.waybills if w.slot_index == car.active_waybill_slot), None)


def _clear_dispatch_plan(db: Session):
    db.query(DispatchPlanStop).delete(synchronize_session=False)
    db.query(DispatchPlan).delete(synchronize_session=False)
    db.commit()


def _run_multi_stop_build(origin_id: int, location_ids: list, destination_id: int, db: Session,
                           excluded_car_ids=frozenset()) -> tuple:
    """Core build logic (issue #80 — multi-stop). Returns (stops, warnings).

    stops is a list of dicts, one per entry in location_ids (route order):
    {location_id, location_name, setouts, pickups, spots, available_spots} —
    setouts/pickups/spots are lists of Car objects (callers apply car_to_dict
    as needed, matching the pre-#80 convention).

    When location_ids has exactly one element, this is behavior-equivalent to
    the pre-#80 single-area algorithm for that one area.

    excluded_car_ids: cars a human removed from this specific preview before
    confirming — request-scoped only, never persisted. Deliberately NOT
    folded into eligible() below: doing so would let truncation (the origin
    boarding cap, each stop's setout-capacity cap, each stop's local-spot
    cap) reach one further into the candidate pool and backfill a different,
    never-previewed car into the freed slot. Selection, truncation, and
    carry-forward all run exactly as if nothing were excluded; exclusion is
    applied as a final filter on every stop's already-decided setouts/
    pickups/spots lists at the very end of this function instead — "remove
    one" shrinks a list by one, it never substitutes something the operator
    didn't review (same invariant the pre-#80 single-area algorithm had,
    now applied uniformly across every stop instead of just the one area).
    """
    dispatch_ids = {t.id for t in db.query(Track).filter(
        Track.location_type.in_(["staging", "yard"])
    ).all()}

    # Collect car IDs already claimed by other non-complete plans' stops.
    claimed_ids: set = set()
    for other in db.query(DispatchPlan).filter(DispatchPlan.status != "complete").all():
        for stop in other.stops:
            claimed_ids |= set(json.loads(stop.setout_ids_json or "[]"))
            claimed_ids |= set(json.loads(stop.pickup_ids_json or "[]"))
            claimed_ids |= set(json.loads(stop.spots_ids_json or "[]"))

    def eligible(car) -> bool:
        return car.car_type not in POWER_CAR_TYPES and car.id not in claimed_ids

    areas = {loc_id: db.get(Location, loc_id) for loc_id in location_ids}
    area_track_ids = {loc_id: {t.id for t in areas[loc_id].tracks} for loc_id in location_ids}
    all_stop_track_ids: set = set()
    for ids in area_track_ids.values():
        all_stop_track_ids |= ids

    settings = get_or_create_settings(db)
    destination_track = db.get(Track, destination_id)
    destination_name = destination_track.name if destination_track else "the selected destination"

    # Seed `carried` from the origin track — cars whose destination is
    # anywhere on this route board the train. max_train_length is the one
    # hard cap on how many NEW cars can board in total, applied once the
    # first stop's own pickups/spots are known (see `boarding_pending`
    # below) — mirrors the pre-#80 single-area formula, which bounded new
    # inbound cars against how much of the train the area's own existing
    # outbound/local-spot traffic already used. Each stop's own area
    # capacity (available_spots, below) is a separate, per-stop concern
    # handled uniformly for every stop including this first one.
    origin_cars = db.query(Car).filter(Car.current_location_id == origin_id).all()
    origin_eligible = [
        car for car in origin_cars
        if eligible(car)
        and (wb := _get_active_waybill(car)) and wb.destination_id in all_stop_track_ids
    ]
    carried: set = set()
    boarding_pending = True

    warnings: list = []
    passed_track_ids: set = set()
    stops: list = []

    for i, loc_id in enumerate(location_ids):
        area = areas[loc_id]
        this_track_ids = area_track_ids[loc_id]
        area_cars = db.query(Car).filter(
            Car.current_location_id.in_(this_track_ids)
        ).all() if this_track_ids else []

        # Local re-spot: a car already in this area moving to a different
        # track within the same area.
        spots = [
            car for car in area_cars
            if eligible(car)
            and (wb := _get_active_waybill(car))
            and wb.destination_id in this_track_ids
            and car.current_location_id != wb.destination_id
            and car.dwell_turns_elapsed >= car.dwell_turns_required
        ]
        spots = spots[:round(area.car_capacity * 0.375)]
        spot_ids = {c.id for c in spots}

        later_track_ids: set = set()
        for later_loc in location_ids[i + 1:]:
            later_track_ids |= area_track_ids[later_loc]

        # Pick up: a car at this area whose destination is a dispatch point
        # (truly leaving the route) or a later stop's area (ride the train
        # onward) — excluding anything already claimed as a `spots` car at
        # this same area, so a car never lands in both lists at once.
        pickups = [
            car for car in area_cars
            if eligible(car) and car.id not in spot_ids
            and (wb := _get_active_waybill(car))
            and wb.destination_id not in this_track_ids
            and (wb.destination_id in dispatch_ids or wb.destination_id in later_track_ids)
            and car.dwell_turns_elapsed >= car.dwell_turns_required
        ]
        pickup_ids = {c.id for c in pickups}

        if boarding_pending:
            boarding_pending = False
            boarding_cap = len(origin_eligible)
            if settings.max_train_length is not None:
                boarding_cap = min(boarding_cap, max(0, settings.max_train_length - len(pickups) - len(spots)))
            boarded = origin_eligible[:boarding_cap]
            carried |= {c.id for c in boarded}
            left_behind_length_only = len(origin_eligible) - len(boarded)
            if left_behind_length_only > 0:
                warnings.append(
                    f"{left_behind_length_only} car{'s' if left_behind_length_only != 1 else ''} at origin cannot "
                    f"be delivered — train is at its {settings.max_train_length}-car length limit."
                )

        carried |= {
            c.id for c in pickups
            if (wb := _get_active_waybill(c)) and wb.destination_id in later_track_ids
        }

        # Cars that would otherwise qualify for pickups/spots but haven't
        # finished dwelling at their industry yet.
        still_dwelling = sum(
            1 for car in area_cars
            if car.car_type not in POWER_CAR_TYPES and car.id not in claimed_ids
            and (wb := _get_active_waybill(car))
            and car.dwell_turns_elapsed < car.dwell_turns_required
            and (
                (wb.destination_id in this_track_ids and car.current_location_id != wb.destination_id)
                or (wb.destination_id not in this_track_ids
                    and (wb.destination_id in dispatch_ids or wb.destination_id in later_track_ids))
            )
        )

        current_count = len(area_cars)
        available_spots = max(0, area.car_capacity - current_count + len(pickups))

        # Set out: carried cars whose destination is THIS stop's area. Carried
        # cars are NOT physically at this area in the DB (nothing moves until
        # session-end) — fetch by id, independent of area_cars.
        carried_car_objs = db.query(Car).filter(Car.id.in_(carried)).order_by(Car.id).all() if carried else []
        setouts_all = [
            c for c in carried_car_objs
            if c.id not in spot_ids
            and (wb := _get_active_waybill(c)) and wb.destination_id in this_track_ids
        ]
        setouts = setouts_all[:available_spots]
        bumped = setouts_all[len(setouts):]
        if bumped:
            warnings.append(
                f"{len(bumped)} car{'s' if len(bumped) != 1 else ''} could not be set out at {area.name} — "
                f"at or near capacity ({current_count}/{area.car_capacity} spots used). Left for a future trip."
            )
        # Both delivered and bumped cars leave `carried` here — a bumped car
        # is left behind for a future trip, not carried forward silently past
        # every later stop (its destination was THIS stop's tracks, so it
        # would never match again).
        carried -= {c.id for c in setouts_all}

        # A car whose destination is an area already passed isn't reachable
        # by this forward-only pass — warn instead of dropping it silently.
        # Excludes cars already claimed as this stop's own pickups/spots: a
        # dispatch-point-type track (yard/staging) used as a route stop is
        # both in `passed_track_ids` once visited and in `dispatch_ids`
        # globally, so a car legitimately picked up here to go there would
        # otherwise double-flag as "not reachable" and "being dispatched".
        backward_cars = [
            car for car in area_cars
            if eligible(car) and car.id not in pickup_ids and car.id not in spot_ids
            and (wb := _get_active_waybill(car)) and wb.destination_id in passed_track_ids
        ]
        if backward_cars:
            warnings.append(
                f"{len(backward_cars)} car{'s' if len(backward_cars) != 1 else ''} at {area.name} have a "
                "destination earlier on this route — not reachable, left in place."
            )

        # Destination mismatch: pickups leaving to a dispatch point are matched
        # against any yard/staging track layout-wide (not just the chosen
        # destination) — see git history ce41f32/f0a150c for why that's broad
        # by design. Surface a warning instead of narrowing the match. Checked
        # at every stop, not just the last — a mismatch at any point still
        # rides the same train to the same single destination. Excludes
        # later_track_ids: a later stop's own track can itself be a
        # dispatch-point type (yard/staging) — a car correctly riding there
        # isn't a mismatch just because that stop's track is also globally
        # a dispatch point.
        mismatched = [
            car for car in pickups
            if (wb := _get_active_waybill(car))
            and wb.destination_id in dispatch_ids and wb.destination_id != destination_id
            and wb.destination_id not in later_track_ids
        ]
        if mismatched:
            warnings.append(
                f"{len(mismatched)} car{'s' if len(mismatched) != 1 else ''} picked up at {area.name} headed "
                f"for a different yard/staging track than {destination_name}."
            )

        if still_dwelling:
            warnings.append(
                f"{still_dwelling} car{'s' if still_dwelling != 1 else ''} still dwelling at their industry "
                "(not yet ready to move)."
            )

        # Pulls before puts: a siding isn't full if its occupant is leaving on
        # this same trip, so net out same-visit pulls before checking what fits.
        occupancy_by_track: dict = {}
        for car in area_cars:
            occupancy_by_track[car.current_location_id] = occupancy_by_track.get(car.current_location_id, 0) + 1
        pulled_from_track: dict = {}
        pulled_from_industry: dict = {}
        for car in pickups + spots:
            pulled_from_track[car.current_location_id] = pulled_from_track.get(car.current_location_id, 0) + 1
            wb = _get_active_waybill(car)
            if wb and wb.industry_id:
                pulled_from_industry[wb.industry_id] = pulled_from_industry.get(wb.industry_id, 0) + 1
        net_occupancy_by_track = {
            tid: max(0, n - pulled_from_track.get(tid, 0)) for tid, n in occupancy_by_track.items()
        }

        # Track capacity is a soft limit: it informs a "will need CP" warning
        # but never removes a car from the plan.
        track_baseline = dict(net_occupancy_by_track)
        track_overflow: dict = {}
        for car in setouts + spots:
            wb = _get_active_waybill(car)
            track = db.get(Track, wb.destination_id)
            if not track:
                continue
            net_occupancy_by_track[track.id] = net_occupancy_by_track.get(track.id, 0) + 1
            if track.car_capacity is not None and net_occupancy_by_track[track.id] > track.car_capacity:
                track_overflow[track.id] = track_overflow.get(track.id, 0) + 1
        for track_id, over in track_overflow.items():
            track = db.get(Track, track_id)
            in_use = track_baseline.get(track_id, 0)
            warnings.append(
                f"{track.name}: {over} car{'s' if over != 1 else ''} will need temporary CP "
                f"placement (track holds {track.car_capacity}, {in_use} already in use)."
            )

        # Industry spot capacity: same soft-limit treatment, pulls-netted the same way.
        by_industry: dict = {}
        for car in setouts + spots:
            wb = _get_active_waybill(car)
            if wb and wb.industry_id:
                by_industry.setdefault(wb.industry_id, []).append(car)
        for industry_id, incoming in by_industry.items():
            industry = db.get(Industry, industry_id)
            if not industry:
                continue
            spot_nums = [s for s in (industry.spot_numbers or "").split(",") if s.strip()]
            if not spot_nums:
                continue
            capacity = len(spot_nums)
            current_count_at_industry = sum(
                1 for c in area_cars
                if c.current_location_id == industry.location_id
                and (wb := _get_active_waybill(c)) and wb.industry_id == industry.id
            )
            net_current = max(0, current_count_at_industry - pulled_from_industry.get(industry.id, 0))
            if net_current + len(incoming) > capacity:
                over = net_current + len(incoming) - capacity
                warnings.append(
                    f"{industry.name}: {over} car{'s' if over != 1 else ''} will need temporary CP "
                    f"placement ({net_current} of {capacity} spot{'s' if capacity != 1 else ''} already in use)."
                )

        if not setouts and not pickups and not spots:
            warnings.append(f"No eligible cars found for {area.name}.")
        total_work = len(setouts) + len(pickups) + len(spots)
        work_threshold = round(area.car_capacity * 0.75)
        if total_work > work_threshold:
            warnings.append(
                f"Large switch list at {area.name} ({total_work} car moves, limit {work_threshold} for this area). "
                "Consider regenerating for a shorter session, or plan for two yard trips."
            )

        stops.append({
            "location_id": loc_id, "location_name": area.name,
            "setouts": setouts, "pickups": pickups, "spots": spots,
            "available_spots": available_spots,
        })
        passed_track_ids |= this_track_ids

    # Apply operator-requested removals last, after selection/truncation/
    # warnings are already decided for every stop — see the excluded_car_ids
    # note above for why this can't happen any earlier without risking a
    # backfill at any stop's capacity cap.
    if excluded_car_ids:
        for stop in stops:
            stop["setouts"] = [c for c in stop["setouts"] if c.id not in excluded_car_ids]
            stop["pickups"] = [c for c in stop["pickups"] if c.id not in excluded_car_ids]
            stop["spots"] = [c for c in stop["spots"] if c.id not in excluded_car_ids]

    return stops, warnings


def _tenant_slug(request: Request) -> str:
    tenant = getattr(request.state, "tenant", None)
    return getattr(tenant, "slug", None) or "local"


def _resolve_location_ids(data: DispatchBuildRequest) -> list:
    """Dual request shape (issue #80): accepts the deprecated single
    location_id or the new location_ids list. Existing callers sending
    location_id alone keep working unchanged."""
    if data.location_ids:
        if len(set(data.location_ids)) != len(data.location_ids):
            # _run_multi_stop_build's passed_track_ids/backward_cars logic
            # assumes a stop's own tracks are never also an earlier stop's
            # tracks — a revisited location breaks that and produces
            # spurious "destination earlier on this route" warnings for
            # cars that stop is correctly handling on the second visit.
            raise HTTPException(400, "A route cannot visit the same location twice")
        return data.location_ids
    if data.location_id:
        return [data.location_id]
    raise HTTPException(400, "location_id or location_ids is required")


def _stops_to_dicts(stops: list) -> list:
    return [
        {**stop, "setouts": [car_to_dict(c) for c in stop["setouts"]],
         "pickups": [car_to_dict(c) for c in stop["pickups"]],
         "spots": [car_to_dict(c) for c in stop["spots"]]}
        for stop in stops
    ]


@router.post("/dispatcher/build-plan")
def build_dispatch_plan(request: Request, data: DispatchBuildRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin)):
    location_ids = _resolve_location_ids(data)
    for loc_id in location_ids:
        if not db.get(Location, loc_id):
            raise HTTPException(404, "Location not found")
    origin = db.get(Track, data.origin_location_id)
    if not origin:
        raise HTTPException(404, "Origin track not found")
    destination = db.get(Track, data.destination_location_id)
    if not destination:
        raise HTTPException(404, "Destination track not found")

    stops, warnings = _run_multi_stop_build(
        data.origin_location_id, location_ids, data.destination_location_id, db,
        excluded_car_ids=set(data.excluded_car_ids),
    )

    plan = DispatchPlan(
        plan_type="switching",
        origin_location_id=data.origin_location_id,
        destination_location_id=data.destination_location_id,
        built_at=time.time(),
        status="draft",
        warnings_json=json.dumps(warnings),
    )
    db.add(plan)
    db.flush()
    car_count = 0
    for position, stop in enumerate(stops):
        db.add(DispatchPlanStop(
            plan_id=plan.id,
            location_id=stop["location_id"],
            position=position,
            setout_ids_json=json.dumps([c.id for c in stop["setouts"]]),
            pickup_ids_json=json.dumps([c.id for c in stop["pickups"]]),
            spots_ids_json=json.dumps([c.id for c in stop["spots"]]),
            available_spots=stop["available_spots"],
        ))
        car_count += len(stop["setouts"]) + len(stop["pickups"]) + len(stop["spots"])
    db.commit()
    db.refresh(plan)

    result = dispatch_plan_to_dict(plan, db)

    from routers import ops_events
    ops_events.broadcast(
        _tenant_slug(request), "plan_created",
        {"plan_id": plan.id, "train_number": plan.train_number or "",
         "train_name": plan.train_name or "", "car_count": car_count},
        exclude_sid=request.headers.get("X-Subscriber-Id", ""),
    )
    return result


@router.post("/dispatcher/preview-plan")
def preview_dispatch_plan(data: DispatchBuildRequest, db: Session = Depends(get_db), _: dict = Depends(require_admin)):
    """Read-only dry run of the build algorithm — no DispatchPlan row is created."""
    location_ids = _resolve_location_ids(data)
    for loc_id in location_ids:
        if not db.get(Location, loc_id):
            raise HTTPException(404, "Location not found")
    origin = db.get(Track, data.origin_location_id)
    if not origin:
        raise HTTPException(404, "Origin track not found")
    destination = db.get(Track, data.destination_location_id)
    if not destination:
        raise HTTPException(404, "Destination track not found")

    # Note: excluded_car_ids is deliberately NOT applied here, matching pre-#80
    # behavior — "remove car from preview" is purely client-side filtering on
    # the rendered preview; it's only sent to the server at confirm (build-plan)
    # or rebuild time, never on the initial/regenerate preview call.
    stops, warnings = _run_multi_stop_build(
        data.origin_location_id, location_ids, data.destination_location_id, db,
    )
    stop_dicts = _stops_to_dicts(stops)
    first = stop_dicts[0] if stop_dicts else None
    return {
        # Back-compat (issue #80): old callers read these flat, stop-0 fields.
        "inbound": first["setouts"] if first else [],
        "outbound": first["pickups"] if first else [],
        "local_spots": first["spots"] if first else [],
        "available_spots": first["available_spots"] if first else 0,
        "warnings": warnings,
        "stops": stop_dicts,
    }


@router.get("/dispatcher/plans")
def list_dispatch_plans(db: Session = Depends(get_db)):
    plans = db.query(DispatchPlan).order_by(nullslast(DispatchPlan.departure_time), DispatchPlan.id).all()
    return [dispatch_plan_to_dict(p, db) for p in plans]


@router.get("/dispatcher/plan/{plan_id}")
def get_dispatch_plan(plan_id: int, db: Session = Depends(get_db)):
    plan = db.get(DispatchPlan, plan_id)
    if not plan:
        raise HTTPException(404, "Dispatch plan not found")
    return dispatch_plan_to_dict(plan, db)


@router.delete("/dispatcher/plan/{plan_id}", status_code=204)
def delete_dispatch_plan(plan_id: int, db: Session = Depends(get_db), _: dict = Depends(require_admin)):
    plan = db.get(DispatchPlan, plan_id)
    if not plan:
        raise HTTPException(404, "Dispatch plan not found")
    db.delete(plan)
    db.commit()


@router.delete("/dispatcher/plans", status_code=204)
def clear_all_dispatch_plans(db: Session = Depends(get_db), _: dict = Depends(require_admin)):
    _clear_dispatch_plan(db)


@router.patch("/dispatcher/plan/{plan_id}/power")
def update_dispatch_power(plan_id: int, data: DispatchPowerUpdate, db: Session = Depends(get_db), _: dict = Depends(require_admin)):
    plan = db.get(DispatchPlan, plan_id)
    if not plan:
        raise HTTPException(404, "Dispatch plan not found")
    # Only power actually sitting at this plan's origin track can be assigned to it —
    # a locomotive elsewhere in the layout can't physically couple onto this train.
    if plan.origin_location_id is not None:
        car_ids = list(data.power_ids) + ([data.caboose_id] if data.caboose_id else [])
        for car in db.query(Car).filter(Car.id.in_(car_ids)).all():
            if car.current_location_id != plan.origin_location_id:
                raise HTTPException(400, f"{car.reporting_marks} {car.car_number} is not at this consist's origin")
    # Exclusivity check — a completed plan no longer holds its power/caboose, same as
    # _run_multi_stop_build's claimed_ids already treats completed plans' cargo cars.
    other_plans = db.query(DispatchPlan).filter(
        DispatchPlan.id != plan_id, DispatchPlan.status != "complete"
    ).all()
    for other in other_plans:
        other_power = set(json.loads(other.power_ids_json or "[]"))
        conflicts = set(data.power_ids) & other_power
        if conflicts:
            raise HTTPException(409, "Locomotive(s) already assigned to another consist")
        if data.caboose_id and data.caboose_id == other.caboose_id:
            raise HTTPException(409, "Caboose already assigned to another consist")
    plan.power_ids_json = json.dumps(data.power_ids)
    plan.caboose_id = data.caboose_id
    db.commit()
    return dispatch_plan_to_dict(plan, db)


@router.patch("/dispatcher/plan/{plan_id}/identity")
def update_dispatch_identity(request: Request, plan_id: int, data: DispatchPlanIdentityUpdate,
                              db: Session = Depends(get_db), _: dict = Depends(require_admin)):
    plan = db.get(DispatchPlan, plan_id)
    if not plan:
        raise HTTPException(404, "Dispatch plan not found")
    for field, value in data.model_dump(exclude_none=False).items():
        setattr(plan, field, value)
    db.commit()
    result = dispatch_plan_to_dict(plan, db)
    # Only broadcast when engineer or conductor was set (not just train number/name changes)
    if data.engineer or data.conductor:
        from routers import ops_events
        ops_events.broadcast(
            _tenant_slug(request), "plan_crew_changed",
            {"plan_id": plan.id, "train_number": plan.train_number or "",
             "engineer": plan.engineer or "", "conductor": plan.conductor or ""},
            exclude_sid=request.headers.get("X-Subscriber-Id", ""),
        )
    return result


@router.patch("/dispatcher/plan/{plan_id}/status")
def update_dispatch_status(request: Request, plan_id: int, data: DispatchPlanStatusUpdate,
                            db: Session = Depends(get_db)):
    plan = db.get(DispatchPlan, plan_id)
    if not plan:
        raise HTTPException(404, "Dispatch plan not found")
    if data.status not in ("draft", "active", "complete"):
        raise HTTPException(400, "status must be draft, active, or complete")
    plan.status = data.status
    db.commit()
    result = dispatch_plan_to_dict(plan, db)
    if data.status in ("active", "complete"):
        from routers import ops_events
        ops_events.broadcast(
            _tenant_slug(request), "plan_status_changed",
            {"plan_id": plan.id, "train_number": plan.train_number or "",
             "train_name": plan.train_name or "", "status": data.status},
            exclude_sid=request.headers.get("X-Subscriber-Id", ""),
        )
    return result


@router.post("/dispatcher/plan/{plan_id}/preview-rebuild")
def preview_rebuild_dispatch_plan(plan_id: int, db: Session = Depends(get_db), _: dict = Depends(require_admin)):
    """Read-only dry run of a rebuild — the plan's stored car lists are never overwritten."""
    plan = db.get(DispatchPlan, plan_id)
    if not plan:
        raise HTTPException(404, "Dispatch plan not found")
    if not plan.origin_location_id or not plan.stops or not plan.destination_location_id:
        raise HTTPException(400, "Plan has no origin, destination, or stops to rebuild from")

    for stop in plan.stops:
        if not db.get(Location, stop.location_id):
            raise HTTPException(404, "Location not found")
    origin = db.get(Track, plan.origin_location_id)
    if not origin:
        raise HTTPException(404, "Origin track not found")
    destination = db.get(Track, plan.destination_location_id)
    if not destination:
        raise HTTPException(404, "Destination track not found")

    # Temporarily exclude this plan's own cars from "claimed" so it previews its own
    # rebuild correctly. Never committed — the request's session is closed without a
    # commit, so this never persists (mirrors rebuild_dispatch_plan's own clear-before-
    # rebuild step, minus the final commit).
    for stop in plan.stops:
        stop.setout_ids_json = "[]"
        stop.pickup_ids_json = "[]"
        stop.spots_ids_json = "[]"
    db.flush()

    location_ids = [s.location_id for s in plan.stops]
    stops, warnings = _run_multi_stop_build(
        plan.origin_location_id, location_ids, plan.destination_location_id, db
    )
    stop_dicts = _stops_to_dicts(stops)
    first = stop_dicts[0] if stop_dicts else None
    return {
        "inbound": first["setouts"] if first else [],
        "outbound": first["pickups"] if first else [],
        "local_spots": first["spots"] if first else [],
        "available_spots": first["available_spots"] if first else 0,
        "warnings": warnings,
        "stops": stop_dicts,
    }


@router.post("/dispatcher/plan/{plan_id}/rebuild")
def rebuild_dispatch_plan(plan_id: int, data: DispatchRebuildRequest = DispatchRebuildRequest(),
                           db: Session = Depends(get_db), _: dict = Depends(require_admin)):
    plan = db.get(DispatchPlan, plan_id)
    if not plan:
        raise HTTPException(404, "Dispatch plan not found")
    if not plan.origin_location_id or not plan.stops or not plan.destination_location_id:
        raise HTTPException(400, "Plan has no origin, destination, or stops to rebuild from")

    for stop in plan.stops:
        if not db.get(Location, stop.location_id):
            raise HTTPException(404, "Location not found")
    origin = db.get(Track, plan.origin_location_id)
    if not origin:
        raise HTTPException(404, "Origin track not found")
    destination = db.get(Track, plan.destination_location_id)
    if not destination:
        raise HTTPException(404, "Destination track not found")

    # Temporarily exclude this plan from claimed IDs so it can rebuild freely
    ordered_stops = sorted(plan.stops, key=lambda s: s.position)
    for stop in ordered_stops:
        stop.setout_ids_json = "[]"
        stop.pickup_ids_json = "[]"
        stop.spots_ids_json = "[]"
    db.flush()

    location_ids = [s.location_id for s in ordered_stops]
    stops, warnings = _run_multi_stop_build(
        plan.origin_location_id, location_ids, plan.destination_location_id, db,
        excluded_car_ids=set(data.excluded_car_ids),
    )

    # Overwrite each DispatchPlanStop's fields in place, in position order —
    # same row count/id/position, just refreshed contents. special_instructions
    # and status are untouched: operator-authored/execution state, not
    # algorithm-computed.
    for row, computed in zip(ordered_stops, stops):
        row.setout_ids_json = json.dumps([c.id for c in computed["setouts"]])
        row.pickup_ids_json = json.dumps([c.id for c in computed["pickups"]])
        row.spots_ids_json = json.dumps([c.id for c in computed["spots"]])
        row.available_spots = computed["available_spots"]
    plan.built_at = time.time()
    plan.warnings_json = json.dumps(warnings)
    db.commit()

    result = dispatch_plan_to_dict(plan, db)
    return result
