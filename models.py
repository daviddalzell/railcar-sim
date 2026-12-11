# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

import os
from datetime import datetime, date as date_type
from typing import List, Optional
from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship
from database import Base

_is_sqlite = os.environ.get("DATABASE_URL", "sqlite:///./railcar.db").startswith("sqlite")


class Tenant(Base):
    """Registry of all tenants. Lives in the shared public schema."""
    __tablename__ = "tenants"
    __table_args__ = {} if _is_sqlite else {"schema": "public"}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    schema_name: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    subscription_status: Mapped[str] = mapped_column(String, default="active")
    subscription_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    gemini_api_key: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    anthropic_api_key: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    openai_api_key: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    vision_provider: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    patreon_member_id: Mapped[Optional[str]] = mapped_column(String, nullable=True, index=True)
    ai_notice_acknowledged_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[Optional[datetime]] = mapped_column(DateTime, default=datetime.utcnow)


class PageView(Base):
    """Daily page-view counter per tenant. Lives in the shared public schema."""
    __tablename__ = "page_views"
    __table_args__ = {} if _is_sqlite else {"schema": "public"}

    tenant_slug: Mapped[str] = mapped_column(String, primary_key=True)
    date: Mapped[date_type] = mapped_column(Date, primary_key=True)
    count: Mapped[int] = mapped_column(Integer, default=0)


class TenantMember(Base):
    """Per-tenant user membership. Lives in the shared public schema."""
    __tablename__ = "tenant_members"
    __table_args__ = {} if _is_sqlite else {"schema": "public"}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_slug: Mapped[str] = mapped_column(String, nullable=False)
    supabase_user_id: Mapped[str] = mapped_column(String, nullable=False)
    email: Mapped[str] = mapped_column(String, nullable=False)
    display_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    role: Mapped[str] = mapped_column(String, nullable=False, default="operator")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    invited_at: Mapped[Optional[datetime]] = mapped_column(DateTime, default=datetime.utcnow)
    joined_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class AccessKey(Base):
    """Single-use access codes for non-Patreon tenant provisioning."""
    __tablename__ = "access_keys"
    __table_args__ = {} if _is_sqlite else {"schema": "public"}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    tenant_slug: Mapped[str] = mapped_column(String, nullable=False)
    tenant_name: Mapped[str] = mapped_column(String, nullable=False)
    admin_email: Mapped[str] = mapped_column(String, nullable=False)
    duration_days: Mapped[int] = mapped_column(Integer, nullable=False, default=365)
    notes: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    created_at: Mapped[Optional[datetime]] = mapped_column(DateTime, default=datetime.utcnow)
    redeemed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    redeemed_by_email: Mapped[Optional[str]] = mapped_column(String, nullable=True)


class DemoLead(Base):
    """Email addresses captured from demo visitors, with marketing opt-in flag."""
    __tablename__ = "demo_leads"
    __table_args__ = {} if _is_sqlite else {"schema": "public"}

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    marketing_opt_in: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow)


class TrialSignup(Base):
    """One row per self-serve 60-day trial request from the landing page.
    Keyed by email (unique) so the same person can't request more than one
    free tenant. The tenant itself isn't provisioned until the confirmation
    link is clicked (confirmed_at set, tenant_slug filled in) — this keeps a
    typed-in, unverified email from immediately creating a real schema."""
    __tablename__ = "trial_signups"
    __table_args__ = {} if _is_sqlite else {"schema": "public"}

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    railway_name: Mapped[str] = mapped_column(String, nullable=False)
    confirm_token: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    tenant_slug: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    confirmed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow)
    # Separate from created_at (which also drives the 7-day pending-link
    # expiry and must not be bumped by a resend) — tracks the last time a
    # confirmation email actually went out, so repeated POSTs for the same
    # pending email can be cooled down without touching that expiry.
    last_sent_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow)


class DemoImageQuota(Base):
    """Per-email lifetime cap on demo-tenant AI image generation (stylize).
    Keyed by email, not a session/IP — an anonymous demo visitor types an
    email once (no confirm link; nothing is provisioned here) and it's
    reused from localStorage for the rest of their visits."""
    __tablename__ = "demo_image_quota"
    __table_args__ = {} if _is_sqlite else {"schema": "public"}

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    stylize_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow)


class Location(Base):
    """Top-level grouping of tracks (e.g. a town, yard complex, or staging area).
    Formerly named SwitchingArea."""
    __tablename__ = "locations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    car_capacity: Mapped[int] = mapped_column(Integer, default=10)
    position: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # manual order among Locations

    tracks: Mapped[List["Track"]] = relationship("Track", back_populates="location")


class Track(Base):
    """An individual track within a Location (e.g. an industry siding, yard track, or staging track).
    Formerly named Location."""
    __tablename__ = "tracks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    location_type: Mapped[str] = mapped_column(String, default="yard")  # yard / industry / staging
    location_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("locations.id"), nullable=True)
    car_capacity: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    position: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # manual order within its Location

    location: Mapped[Optional["Location"]] = relationship("Location", back_populates="tracks")
    cars: Mapped[List["Car"]] = relationship("Car", back_populates="current_location")
    industries: Mapped[List["Industry"]] = relationship("Industry", back_populates="location")
    origin_waybills: Mapped[List["Waybill"]] = relationship("Waybill", foreign_keys="Waybill.origin_id", back_populates="origin")
    destination_waybills: Mapped[List["Waybill"]] = relationship("Waybill", foreign_keys="Waybill.destination_id", back_populates="destination")


class Industry(Base):
    __tablename__ = "industries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    location_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("tracks.id"), nullable=True)
    accepted_car_types: Mapped[str] = mapped_column(String, default="")
    commodities: Mapped[str] = mapped_column(String, default="")
    industry_role: Mapped[str] = mapped_column(String, default="consumer")
    inbound_car_types: Mapped[str] = mapped_column(String, default="")
    outbound_commodities: Mapped[str] = mapped_column(String, default="")
    outbound_car_types: Mapped[str] = mapped_column(String, default="")
    spot_numbers: Mapped[str] = mapped_column(String, default="")
    position: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # manual order within its Track
    avg_monthly_carloads: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    dwell_multiplier: Mapped[float] = mapped_column(Float, default=1.0, server_default="1.0")

    location: Mapped[Optional["Track"]] = relationship("Track", back_populates="industries")
    waybills: Mapped[List["Waybill"]] = relationship("Waybill", back_populates="industry")


POWER_CAR_TYPES = {"locomotive", "caboose"}  # matches the string convention already used
# client-side (static/js/operations.js's power/caboose selects) and in converters.py's
# "caboose" role tag — no CarType.is_power flag exists to reuse instead. Cars of these
# types should never be selected as cargo by routers/dispatcher.py or routers/session.py's
# automatic car-selection algorithms, only ever assigned explicitly as power.


class Car(Base):
    __tablename__ = "cars"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    car_type: Mapped[str] = mapped_column(String, nullable=False)
    color: Mapped[str] = mapped_column(String, default="")
    car_number: Mapped[str] = mapped_column(String, default="")
    reporting_marks: Mapped[str] = mapped_column(String, default="")
    photo_path: Mapped[str] = mapped_column(String, default="")
    current_location_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("tracks.id"), nullable=True)
    active_waybill_slot: Mapped[int] = mapped_column(Integer, default=0)
    cp_session_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    dwell_turns_required: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    dwell_turns_elapsed: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    # Prototype data plate — informational only, no simulation logic reads these.
    light_weight: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    load_limit: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    capacity: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    built_date: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    reweigh_date: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    reweigh_location: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    cots_date: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    cots_location: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    current_location: Mapped[Optional["Track"]] = relationship("Track", back_populates="cars")
    waybills: Mapped[List["Waybill"]] = relationship("Waybill", back_populates="car", order_by="Waybill.slot_index", foreign_keys="Waybill.car_id")
    movement_logs: Mapped[List["MovementLog"]] = relationship("MovementLog", back_populates="car")


class Waybill(Base):
    __tablename__ = "waybills"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String, default="")
    car_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("cars.id"), nullable=True)
    slot_index: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    origin_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("tracks.id"), nullable=True)
    destination_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("tracks.id"), nullable=True)
    industry_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("industries.id"), nullable=True)
    commodity: Mapped[str] = mapped_column(String, default="")
    is_empty: Mapped[bool] = mapped_column(Boolean, default=False)
    required_car_type: Mapped[Optional[str]] = mapped_column(String, nullable=True, default=None)
    is_priority: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    car: Mapped[Optional["Car"]] = relationship("Car", back_populates="waybills", foreign_keys=[car_id])
    origin: Mapped[Optional["Track"]] = relationship("Track", foreign_keys=[origin_id], back_populates="origin_waybills")
    destination: Mapped[Optional["Track"]] = relationship("Track", foreign_keys=[destination_id], back_populates="destination_waybills")
    industry: Mapped[Optional["Industry"]] = relationship("Industry", back_populates="waybills")


class MovementLog(Base):
    __tablename__ = "movement_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    car_id: Mapped[int] = mapped_column(Integer, ForeignKey("cars.id"), nullable=False)
    timestamp: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    from_location_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("tracks.id"), nullable=True)
    to_location_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("tracks.id"), nullable=True)
    note: Mapped[str] = mapped_column(String, default="")
    operator_email: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    car: Mapped["Car"] = relationship("Car", back_populates="movement_logs")


class CommodityCarTypeMap(Base):
    __tablename__ = "commodity_car_type_map"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    commodity: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    car_type: Mapped[str] = mapped_column(String, nullable=False)
    base_dwell_turns: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


class CarType(Base):
    __tablename__ = "car_types"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    default_photo_path: Mapped[Optional[str]] = mapped_column(String, nullable=True)


class LayoutSettings(Base):
    __tablename__ = "layout_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    clock_start_time: Mapped[str] = mapped_column(String, default="08:00")
    clock_speed: Mapped[int] = mapped_column(Integer, default=4)
    ops_mode: Mapped[str] = mapped_column(String, default="free")  # "free" | "timetable_train_order" | "track_warrant"
    max_train_length: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)


class SessionClock(Base):
    __tablename__ = "session_clock"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    started_at: Mapped[Optional[float]] = mapped_column(nullable=True)
    paused_at: Mapped[Optional[float]] = mapped_column(nullable=True)
    paused_accum_s: Mapped[float] = mapped_column(default=0.0)
    start_time: Mapped[str] = mapped_column(String, default="08:00")
    speed: Mapped[int] = mapped_column(Integer, default=4)
    # Car ids touched by ANY /session/end call so far this session (issue #80
    # partial completion) — accumulated across non-final calls so the final
    # call's dwell-advance-for-untouched-cars pass doesn't re-penalize a car
    # that was already moved at an earlier stop in this same session.
    touched_car_ids_json: Mapped[str] = mapped_column(String, default="[]", server_default="[]")


class DispatchPlan(Base):
    __tablename__ = "dispatch_plan"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    plan_type: Mapped[str] = mapped_column(String, default="switching")  # "switching" | "transfer" (future)
    origin_location_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("tracks.id"), nullable=True)
    destination_location_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("tracks.id"), nullable=True)
    power_ids_json:  Mapped[str]           = mapped_column(String, default="[]")
    caboose_id:      Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("cars.id"), nullable=True)
    built_at: Mapped[Optional[float]] = mapped_column(nullable=True)
    status: Mapped[str] = mapped_column(String, default="draft")  # "draft" | "active" | "complete"
    train_number: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    train_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    departure_time: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    engineer: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    conductor: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    special_instructions: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    warnings_json: Mapped[str] = mapped_column(String, default="[]")

    stops: Mapped[List["DispatchPlanStop"]] = relationship(
        "DispatchPlanStop", back_populates="plan",
        order_by="DispatchPlanStop.position", cascade="all, delete-orphan",
    )


class DispatchPlanStop(Base):
    """One switching-area stop along a DispatchPlan's route, in route order
    (`position`). location_id/setout_ids_json/pickup_ids_json/spots_ids_json/
    available_spots used to live directly on DispatchPlan (single-area only);
    issue #80 moved them here to allow multiple stops per plan."""
    __tablename__ = "dispatch_plan_stop"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    plan_id: Mapped[int] = mapped_column(Integer, ForeignKey("dispatch_plan.id"), nullable=False)
    location_id: Mapped[int] = mapped_column(Integer, ForeignKey("locations.id"), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)  # 0-indexed route order
    setout_ids_json: Mapped[str] = mapped_column(String, default="[]")
    pickup_ids_json: Mapped[str] = mapped_column(String, default="[]")
    spots_ids_json: Mapped[str] = mapped_column(String, default="[]")
    available_spots: Mapped[int] = mapped_column(Integer, default=0)
    special_instructions: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    status: Mapped[str] = mapped_column(String, default="pending", server_default="pending")  # "pending" | "done"

    plan: Mapped["DispatchPlan"] = relationship("DispatchPlan", back_populates="stops")
    location: Mapped["Location"] = relationship("Location")
