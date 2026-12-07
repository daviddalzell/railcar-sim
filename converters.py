# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

import json
import time
from datetime import datetime

from sqlalchemy import DateTime as SADateTime
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

import storage
from models import Car, CommodityCarTypeMap, DispatchPlan, Industry, LayoutSettings, Location, SessionClock, Track, Waybill


def waybill_to_dict(w: Waybill) -> dict:
    return {
        "id": w.id,
        "name": w.name,
        "car_id": w.car_id,
        "car_name": (
            f"{w.car.reporting_marks or '—'} {w.car.car_number or ''}".strip()
            if w.car else None
        ),
        "slot_index": w.slot_index,
        "origin_id": w.origin_id,
        "origin_name": w.origin.name if w.origin else None,
        "destination_id": w.destination_id,
        "destination_name": w.destination.name if w.destination else None,
        "industry_id": w.industry_id,
        "industry_name": w.industry.name if w.industry else None,
        "commodity": w.commodity,
        "is_empty": w.is_empty,
        "required_car_type": w.required_car_type,
        "is_priority": w.is_priority or False,
    }


def car_to_dict(car: Car) -> dict:
    active = next((w for w in car.waybills if w.slot_index == car.active_waybill_slot), None)
    return {
        "id": car.id,
        "car_type": car.car_type,
        "color": car.color,
        "car_number": car.car_number,
        "reporting_marks": car.reporting_marks,
        "photo_path": car.photo_path,
        "photo_url": storage.photo_url(car.photo_path or ""),
        "current_location_id": car.current_location_id,
        "current_location_name": car.current_location.name if car.current_location else None,
        "active_waybill_slot": car.active_waybill_slot,
        "active_waybill": waybill_to_dict(active) if active else None,
        "waybill_count": len(car.waybills),
        "cp_session_count": car.cp_session_count or 0,
        "dwell_turns_required": car.dwell_turns_required or 0,
        "dwell_turns_elapsed": car.dwell_turns_elapsed or 0,
        "light_weight": car.light_weight,
        "load_limit": car.load_limit,
        "capacity": car.capacity,
        "built_date": car.built_date,
        "reweigh_date": car.reweigh_date,
        "reweigh_location": car.reweigh_location,
        "cots_date": car.cots_date,
        "cots_location": car.cots_location,
    }


def commodity_map_to_dict(m: CommodityCarTypeMap) -> dict:
    return {
        "id": m.id, "commodity": m.commodity, "car_type": m.car_type,
        "base_dwell_turns": m.base_dwell_turns or 1,
    }


def industry_to_dict(i: Industry) -> dict:
    return {
        "id": i.id,
        "name": i.name,
        "location_id": i.location_id,
        "location_name": i.location.name if i.location else None,
        "accepted_car_types": i.accepted_car_types,
        "commodities": i.commodities,
        "industry_role": i.industry_role,
        "inbound_car_types": i.inbound_car_types,
        "outbound_commodities": i.outbound_commodities,
        "outbound_car_types": i.outbound_car_types,
        "spot_numbers": i.spot_numbers or "",
        "spot_count": len([s for s in (i.spot_numbers or "").split(",") if s.strip()]),
        "position": i.position,
        "avg_monthly_carloads": i.avg_monthly_carloads,
        "dwell_multiplier": i.dwell_multiplier if i.dwell_multiplier is not None else 1.0,
    }


def track_to_dict(t: Track) -> dict:
    return {
        "id": t.id,
        "name": t.name,
        "location_type": t.location_type,
        "location_id": t.location_id,
        "car_capacity": t.car_capacity,
        "current_car_count": len(t.cars),
        "position": t.position,
    }


location_to_dict = track_to_dict


def location_group_to_dict(area: Location, db: Session) -> dict:
    track_ids = [t.id for t in area.tracks]
    current_count = db.query(Car).filter(Car.current_location_id.in_(track_ids)).count() if track_ids else 0
    dispatch_ids = {t.id for t in db.query(Track).filter(
        Track.location_type.in_(["staging", "yard"])
    ).all()}
    area_cars = db.query(Car).filter(Car.current_location_id.in_(track_ids)).all() if track_ids else []

    def _get_active_waybill(car: Car):
        return next((w for w in car.waybills if w.slot_index == car.active_waybill_slot), None)

    outbound_count = sum(
        1 for car in area_cars
        if (wb := _get_active_waybill(car)) and wb.destination_id in dispatch_ids
    )
    available_spots = max(0, area.car_capacity - current_count + outbound_count)
    return {
        "id": area.id,
        "name": area.name,
        "car_capacity": area.car_capacity,
        "current_car_count": current_count,
        "available_spots": available_spots,
        "position": area.position,
        "tracks": [{"id": t.id, "name": t.name, "location_type": t.location_type} for t in area.tracks],
    }


switching_area_to_dict = location_group_to_dict


def dispatch_plan_stop_to_dict(stop, db: Session) -> dict:
    setout_ids = json.loads(stop.setout_ids_json or "[]")
    pickup_ids = json.loads(stop.pickup_ids_json or "[]")
    spots_ids  = json.loads(stop.spots_ids_json or "[]")

    def _enrich(car_id, role):
        car = db.get(Car, car_id)
        if not car:
            return None
        d = car_to_dict(car)
        d["role"] = role
        return d

    return {
        "id": stop.id,
        "location_id": stop.location_id,
        "location_name": stop.location.name if stop.location else None,
        "position": stop.position,
        "setouts": [d for cid in setout_ids if (d := _enrich(cid, "setout"))],
        "pickups": [d for cid in pickup_ids if (d := _enrich(cid, "pickup"))],
        "spots":   [d for cid in spots_ids  if (d := _enrich(cid, "spot"))],
        "available_spots": stop.available_spots,
        "special_instructions": stop.special_instructions,
        "status": stop.status or "pending",
    }


def dispatch_plan_to_dict(plan: DispatchPlan, db: Session) -> dict:
    power_ids = json.loads(plan.power_ids_json or "[]")

    def _enrich(car_id, role):
        car = db.get(Car, car_id)
        if not car:
            return None
        d = car_to_dict(car)
        d["role"] = role
        return d

    power_cars  = [d for cid in power_ids  if (d := _enrich(cid, "power"))]
    caboose_car = _enrich(plan.caboose_id, "caboose") if plan.caboose_id else None

    origin = db.get(Track, plan.origin_location_id) if plan.origin_location_id else None
    destination = db.get(Track, plan.destination_location_id) if plan.destination_location_id else None

    # plan.stops is already ordered by position (relationship order_by).
    stops = [dispatch_plan_stop_to_dict(s, db) for s in plan.stops]
    first = stops[0] if stops else None

    return {
        "id": plan.id,
        "plan_type": plan.plan_type,
        "status": plan.status or "draft",
        "origin_location_id": plan.origin_location_id,
        "origin_name": origin.name if origin else None,
        # Back-compat (issue #80): old callers read these flat, stop-0 fields.
        "location_id": first["location_id"] if first else None,
        "location_name": first["location_name"] if first else None,
        "setouts": first["setouts"] if first else [],
        "pickups": first["pickups"] if first else [],
        "spots": first["spots"] if first else [],
        "available_spots": first["available_spots"] if first else 0,
        "stops": stops,
        "destination_location_id": plan.destination_location_id,
        "destination_name": destination.name if destination else None,
        "power": power_cars,
        "caboose": caboose_car,
        "built_at": plan.built_at,
        "train_number": plan.train_number,
        "train_name": plan.train_name,
        "departure_time": plan.departure_time,
        "engineer": plan.engineer,
        "conductor": plan.conductor,
        "special_instructions": plan.special_instructions,
        "warnings": json.loads(plan.warnings_json or "[]"),
    }


def row_to_dict(obj) -> dict:
    result = {}
    for col in sa_inspect(type(obj)).columns:
        val = getattr(obj, col.key)
        if isinstance(val, datetime):
            val = val.isoformat()
        result[col.key] = val
    return result


def get_or_create_settings(db: Session) -> LayoutSettings:
    s = db.get(LayoutSettings, 1)
    if not s:
        s = LayoutSettings(id=1)
        db.add(s)
        db.commit()
        db.refresh(s)
    return s


def settings_to_dict(s: LayoutSettings) -> dict:
    return {
        "clock_start_time": s.clock_start_time,
        "clock_speed": s.clock_speed,
        "ops_mode": s.ops_mode or "free",
        "max_train_length": s.max_train_length,
    }


def clock_to_dict(c: SessionClock) -> dict:
    return {
        "started_at": c.started_at,
        "paused_at": c.paused_at,
        "paused_accum_s": c.paused_accum_s,
        "start_time": c.start_time,
        "speed": c.speed,
    }


def start_session_clock(db: Session, force: bool = False):
    c = db.get(SessionClock, 1)
    if not force and c and c.started_at is not None:
        return  # clock already running — leave it alone
    s = get_or_create_settings(db)
    if not c:
        c = SessionClock(id=1)
        db.add(c)
    c.started_at = time.time()
    c.paused_at = None
    c.paused_accum_s = 0.0
    c.start_time = s.clock_start_time
    c.speed = s.clock_speed
    c.touched_car_ids_json = "[]"
    db.commit()


def clear_session_clock(db: Session):
    c = db.get(SessionClock, 1)
    if c:
        db.delete(c)
        db.commit()
