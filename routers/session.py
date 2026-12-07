# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

import asyncio
import json
import random
import time
from typing import AsyncGenerator

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session, selectinload
from starlette.requests import Request

import sse_shared
from auth import get_current_user
from database import get_db
from models import Car, CommodityCarTypeMap, Location, MovementLog, POWER_CAR_TYPES, SessionClock, Track, Waybill
from converters import car_to_dict, clock_to_dict, start_session_clock as _start_session_clock, clear_session_clock
from schemas import LayoutSettingsUpdate, SessionEndRequest
from converters import get_or_create_settings, settings_to_dict

router = APIRouter(prefix="/api", tags=["session"])
# SSE events endpoint must be on a separate router so it can be registered
# without auth — browser EventSource cannot send Authorization headers.
sse_router = APIRouter(prefix="/api", tags=["session"])

# ── SSE broadcast ─────────────────────────────────────────────────────────────

_sse_subscribers: set[asyncio.Queue] = set()
_sse_loop: asyncio.AbstractEventLoop | None = None


def _register_loop(loop: asyncio.AbstractEventLoop):
    global _sse_loop
    _sse_loop = loop
    sse_shared.register_loop(loop)


def _broadcast_clock(payload: dict | None):
    """Called from sync route handlers to push clock state to all SSE clients."""
    if not _sse_loop:
        return
    data = json.dumps(payload)
    for q in list(_sse_subscribers):
        _sse_loop.call_soon_threadsafe(q.put_nowait, data)


async def _sse_generator(queue: asyncio.Queue) -> AsyncGenerator[str, None]:
    try:
        while True:
            data = await queue.get()
            yield f"data: {data}\n\n"
    except asyncio.CancelledError:
        pass
    finally:
        _sse_subscribers.discard(queue)


def _get_active_waybill(car: Car):
    return next((w for w in car.waybills if w.slot_index == car.active_waybill_slot), None)


def _advance_slot(car: Car) -> tuple[int, bool]:
    """Returns (new_slot, cycle_complete). cycle_complete is True when the car wraps back to slot 0."""
    assigned = sorted(w.slot_index for w in car.waybills if w.slot_index is not None)
    if not assigned:
        return car.active_waybill_slot, False
    try:
        idx = assigned.index(car.active_waybill_slot)
        wrapped = idx == len(assigned) - 1
        return assigned[(idx + 1) % len(assigned)], wrapped
    except ValueError:
        return assigned[0], False


def _build_session_plan(db: Session) -> dict:
    # staging + yard both act as dispatch points (trains originate/terminate there)
    dispatch_ids = {t.id for t in db.query(Track).filter(
        Track.location_type.in_(["staging", "yard"])
    ).all()}
    storage_ids = {t.id for t in db.query(Track).filter(
        Track.location_type == "storage"
    ).all()}
    arrivals, departures, spots, warnings = [], [], [], []
    still_dwelling = 0

    for car in db.query(Car).all():
        if car.car_type in POWER_CAR_TYPES:
            continue
        wb = _get_active_waybill(car)
        if not wb or wb.destination_id is None:
            continue
        if car.current_location_id != wb.destination_id:
            if car.current_location_id in dispatch_ids:
                arrivals.append(car)
            elif car.dwell_turns_elapsed < car.dwell_turns_required:
                still_dwelling += 1
            elif wb.destination_id in dispatch_ids:
                departures.append(car)
            elif car.current_location_id in storage_ids:
                spots.append(car)
            else:
                departures.append(car)

    # Cap arrivals by actual location capacity; store raw capacities for work threshold
    area_spots: dict[int, int] = {}
    area_capacity: dict[int, int] = {}
    for area in db.query(Location).all():
        track_ids = [t.id for t in area.tracks]
        if not track_ids:
            continue
        current = db.query(Car).filter(Car.current_location_id.in_(track_ids)).count()
        area_cars_local = db.query(Car).filter(Car.current_location_id.in_(track_ids)).all()
        outbound_count = sum(
            1 for c in area_cars_local
            if (w := _get_active_waybill(c)) and w.destination_id in dispatch_ids
        )
        area_spots[area.id] = max(0, area.car_capacity - current + outbound_count)
        area_capacity[area.id] = area.car_capacity

    random.shuffle(arrivals)
    capacity_filtered = []
    used: dict[int, int] = {}
    for car in arrivals:
        wb = _get_active_waybill(car)
        dest_loc = db.get(Track, wb.destination_id) if wb and wb.destination_id else None
        area_id = getattr(dest_loc, "location_id", None) if dest_loc else None
        if area_id is None:
            capacity_filtered.append(car)
            continue
        limit = area_spots.get(area_id, 0)
        if used.get(area_id, 0) < limit:
            capacity_filtered.append(car)
            used[area_id] = used.get(area_id, 0) + 1
    arrivals = capacity_filtered[:5]

    random.shuffle(departures)
    departures = departures[:min(5, max(len(arrivals), len(departures)))]
    random.shuffle(spots)
    spots = spots[:5]

    # Per-area work count: arrivals go to destination area; departures and spots come from current area
    area_work: dict[int, int] = {}
    for car in arrivals:
        wb = _get_active_waybill(car)
        dest_loc = db.get(Track, wb.destination_id) if wb and wb.destination_id else None
        aid = getattr(dest_loc, "location_id", None) if dest_loc else None
        if aid:
            area_work[aid] = area_work.get(aid, 0) + 1
    for car in departures + spots:
        curr_loc = db.get(Track, car.current_location_id) if car.current_location_id else None
        aid = getattr(curr_loc, "location_id", None) if curr_loc else None
        if aid:
            area_work[aid] = area_work.get(aid, 0) + 1
    for aid, work_count in area_work.items():
        cap = area_capacity.get(aid, 0)
        threshold = round(cap * 0.75) if cap else 6
        if work_count > threshold:
            warnings.append(
                f"Large switch list ({work_count} moves in this area, limit {threshold}). "
                "Consider regenerating for a shorter session, or plan for two yard trips."
            )

    if len(departures) < len(arrivals):
        warnings.append(
            f"Only {len(departures)} outbound car(s) available but {len(arrivals)} arrival(s) planned."
        )
    if not arrivals:
        warnings.append("No inbound cars (cars at yard/staging needing a move) available.")
    if not departures:
        warnings.append("No outbound cars (cars at industries needing a move) available.")
    if still_dwelling:
        warnings.append(
            f"{still_dwelling} car(s) still dwelling at their industry (not yet ready to move)."
        )

    def _enrich(car):
        d = car_to_dict(car)
        wb = _get_active_waybill(car)
        d["session_from_location_name"] = car.current_location.name if car.current_location else None
        d["session_to_location_name"]   = wb.destination.name if wb and wb.destination else None
        return d

    return {
        "arrivals":   [_enrich(c) for c in arrivals],
        "departures": [_enrich(c) for c in departures],
        "spots":      [_enrich(c) for c in spots],
        "warnings":   warnings,
    }


# ── Layout settings ───────────────────────────────────────────────────────────

@router.get("/settings")
def get_settings(db: Session = Depends(get_db)):
    return settings_to_dict(get_or_create_settings(db))


@router.put("/settings")
def update_settings(data: LayoutSettingsUpdate, db: Session = Depends(get_db)):
    s = get_or_create_settings(db)
    s.clock_start_time = data.clock_start_time
    s.clock_speed = data.clock_speed
    s.ops_mode = data.ops_mode
    s.max_train_length = data.max_train_length
    db.commit()
    return settings_to_dict(s)


# ── Session clock ─────────────────────────────────────────────────────────────

@sse_router.get("/session/clock/events")
async def clock_events():
    queue: asyncio.Queue = asyncio.Queue()
    _sse_subscribers.add(queue)
    return StreamingResponse(
        _sse_generator(queue),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/session/clock")
def get_session_clock(db: Session = Depends(get_db)):
    c = db.get(SessionClock, 1)
    if not c or c.started_at is None:
        return None
    return clock_to_dict(c)


@router.post("/session/clock/pause")
def pause_session_clock(db: Session = Depends(get_db)):
    c = db.get(SessionClock, 1)
    if not c or c.paused_at is not None:
        return {"status": "already paused or no clock"}
    c.paused_at = time.time()
    db.commit()
    result = clock_to_dict(c)
    _broadcast_clock(result)
    return result


@router.post("/session/clock/resume")
def resume_session_clock(db: Session = Depends(get_db)):
    c = db.get(SessionClock, 1)
    if not c or c.paused_at is None:
        return {"status": "not paused"}
    c.paused_accum_s += time.time() - c.paused_at
    c.paused_at = None
    db.commit()
    result = clock_to_dict(c)
    _broadcast_clock(result)
    return result


@router.post("/session/clock/start")
def start_session_clock(db: Session = Depends(get_db)):
    _start_session_clock(db, force=True)
    c = db.get(SessionClock, 1)
    result = clock_to_dict(c)
    _broadcast_clock(result)
    return result


@router.post("/session/clock/ensure")
def ensure_session_clock(db: Session = Depends(get_db)):
    """Start the clock only if it isn't already running. Used when launching sessions so all operators share the same clock."""
    _start_session_clock(db, force=False)
    c = db.get(SessionClock, 1)
    result = clock_to_dict(c) if c else None
    _broadcast_clock(result)
    return result


# ── Session plan / end ────────────────────────────────────────────────────────

@router.post("/session/plan")
def session_plan(request: Request, db: Session = Depends(get_db),
                 user: dict = Depends(get_current_user)):
    from routers import ops_events
    plan = _build_session_plan(db)
    _start_session_clock(db, force=False)
    tenant = getattr(request.state, "tenant", None)
    slug = getattr(tenant, "slug", None) or "local"
    sid = request.headers.get("X-Subscriber-Id", "")
    car_count = len(plan["arrivals"]) + len(plan["departures"]) + len(plan["spots"])
    ops_events.broadcast(slug, "session_started", {"car_count": car_count}, exclude_sid=sid)
    return plan


@router.post("/session/end")
def session_end(request: Request, req: SessionEndRequest, db: Session = Depends(get_db),
                user: dict = Depends(get_current_user)):
    from routers import ops_events
    from routers.automation import auto_assign_one_car, weighted_shuffle
    clock = db.get(SessionClock, 1)
    if not clock:
        # Already ended (e.g. a duplicate/retried request) — nothing left to process,
        # and re-running the dwell increment below would double-count every car.
        return {"updated": []}
    operator_email = (user or {}).get("email", "local")
    staging_ids = {l.id for l in db.query(Track).filter(
        Track.location_type.in_(["staging", "yard"])
    ).all()}
    commodity_dwell = {m.commodity: m.base_dwell_turns for m in db.query(CommodityCarTypeMap).all()}

    updated = []
    moves_completed = 0
    touched_ids = set()
    for item in req.cars:
        car = db.get(Car, item.car_id)
        if not car:
            continue
        wb = _get_active_waybill(car)
        old_loc = car.current_location_id
        if item.status == "done" and wb and wb.destination_id:
            car.current_location_id = wb.destination_id
            db.add(MovementLog(car_id=car.id, from_location_id=old_loc,
                               to_location_id=wb.destination_id, note="Session move",
                               operator_email=operator_email))
            moves_completed += 1
            new_slot, cycle_complete = _advance_slot(car)
            car.active_waybill_slot = new_slot
            car.cp_session_count = 0
            base_turns = commodity_dwell.get((wb.commodity or "").strip().lower(), 1)
            multiplier = wb.industry.dwell_multiplier if wb.industry_id and wb.industry else 1.0
            car.dwell_turns_required = max(0, round(base_turns * multiplier) + random.choice([-1, 0, 0, 1]))
            car.dwell_turns_elapsed = 0
            touched_ids.add(car.id)
            if cycle_complete:
                # Full cycle done — clear all waybills and assign a fresh random route
                for w in list(car.waybills):
                    w.car_id = None
                    w.slot_index = None
                db.flush()
                db.expire(car, ["waybills"])  # stale in-memory refs remain after flush; force reload
                unassigned = db.query(Waybill).options(selectinload(Waybill.industry)).filter(
                    Waybill.car_id.is_(None)
                ).all()
                weighted_shuffle(unassigned)
                auto_assign_one_car(car, unassigned, staging_ids, db,
                                    starting_loc=car.current_location_id)
                car.active_waybill_slot = 0
        elif item.status == "cp" and item.location_id:
            car.current_location_id = item.location_id
            db.add(MovementLog(car_id=car.id, from_location_id=old_loc,
                               to_location_id=item.location_id, note="Session CP",
                               operator_email=operator_email))
            # waybill NOT advanced for CP cars — it hasn't really arrived anywhere yet,
            # so its dwell counters are deliberately left untouched (see touched_ids below)
            car.cp_session_count = (car.cp_session_count or 0) + 1
            touched_ids.add(car.id)
        db.commit()
        db.refresh(car)
        updated.append(car_to_dict(car))

    # Accumulate touched ids across every /session/end call in this session
    # (issue #80 partial completion calls this once per stop) — the final
    # call's dwell-advance pass below must exclude cars touched at EARLIER
    # stops too, not just this call's own req.cars, or a car moved at an
    # earlier stop gets wrongly aged a turn when the trip wraps up.
    session_touched_ids = set(json.loads(clock.touched_car_ids_json or "[]")) | touched_ids
    clock.touched_car_ids_json = json.dumps(list(session_touched_ids))
    db.commit()

    if req.final:
        # Every other non-power car dwelled through this session unmoved — advance its clock.
        db.query(Car).filter(
            Car.car_type.notin_(POWER_CAR_TYPES), Car.id.notin_(session_touched_ids)
        ).update({Car.dwell_turns_elapsed: Car.dwell_turns_elapsed + 1}, synchronize_session=False)
        db.commit()
        clear_session_clock(db)
        tenant = getattr(request.state, "tenant", None)
        slug = getattr(tenant, "slug", None) or "local"
        sid = request.headers.get("X-Subscriber-Id", "")
        ops_events.broadcast(slug, "session_ended", {"moves_completed": moves_completed}, exclude_sid=sid)
    return {"updated": updated}
