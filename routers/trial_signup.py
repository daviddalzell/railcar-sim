# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: MIT

"""Self-serve 60-day trial signup from the public landing page — provisions
a real tenant immediately, no admin approval step (see access_keys/redeem
for the admin-issued alternative)."""

import logging
import os
import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from database import get_db
from models import TrialSignup

logger = logging.getLogger("waypoint")
router = APIRouter(prefix="/api", tags=["trial_signup"])

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
TRIAL_DAYS = 60
# Global cap on self-serve provisions per rolling 24h — the one gate standing
# between this public, unauthenticated endpoint and someone scripting it to
# spin up unlimited free Postgres schemas. No per-IP limiting (nothing here
# tracks IPs yet); this is a blunt circuit breaker, not abuse detection.
MAX_SIGNUPS_PER_DAY = 20


class TrialSignupCreate(BaseModel):
    railway_name: str
    email: str
    website: str = ""  # honeypot — hidden from real users, bots often fill every field


def _tenant_url(slug: str) -> str:
    app_url = os.environ.get("APP_URL", "https://waypoint-ops.com")
    base = app_url.split("://", 1)[-1].removeprefix("www.")
    return f"https://{slug}.{base}"


@router.post("/trial-signup", status_code=201)
def create_trial_signup(data: TrialSignupCreate, db: Session = Depends(get_db)):
    if data.website.strip():
        # Honeypot tripped — report success without doing anything, same as a
        # real signup from the bot's point of view, so it doesn't adapt.
        return {"ok": True, "tenant_url": None}

    email = data.email.strip().lower()
    railway_name = data.railway_name.strip()
    if not email or not _EMAIL_RE.match(email):
        raise HTTPException(422, "Please enter a valid email address.")
    if not railway_name or len(railway_name) > 80:
        raise HTTPException(422, "Please enter your railway's name (up to 80 characters).")

    existing = db.query(TrialSignup).filter_by(email=email).first()
    if existing:
        return {"ok": True, "tenant_url": _tenant_url(existing.tenant_slug), "already_requested": True}

    cutoff = datetime.now(timezone.utc) - timedelta(days=1)
    recent_count = db.query(TrialSignup).filter(TrialSignup.created_at >= cutoff).count()
    if recent_count >= MAX_SIGNUPS_PER_DAY:
        raise HTTPException(
            429,
            "We're seeing high demand for trial signups right now — please try again in a "
            "few hours, or email support@waypoint-ops.com and we'll set one up for you.",
        )

    from admin.provisioning import provision_tenant, send_welcome_email, slugify, unique_slug

    slug = unique_slug(slugify(railway_name), db)
    expires_at = datetime.now(timezone.utc) + timedelta(days=TRIAL_DAYS)

    try:
        provision_tenant(slug=slug, name=railway_name, admin_email=email, expires_at=expires_at)
    except ValueError as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        logger.error("Trial signup provisioning failed for %s: %s", email, e)
        raise HTTPException(
            500,
            "Something went wrong setting up your layout. Please email "
            "support@waypoint-ops.com and we'll get you sorted.",
        )

    send_welcome_email(email, slug, railway_name, expires_at)

    db.add(TrialSignup(email=email, railway_name=railway_name, tenant_slug=slug))
    db.commit()

    logger.info("Trial signup provisioned: %s → %s (%s)", railway_name, slug, email)
    return {"ok": True, "tenant_url": _tenant_url(slug)}
