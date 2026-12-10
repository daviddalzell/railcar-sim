# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

"""Self-serve 60-day trial signup from the public landing page.

Two-step flow: submitting the form only records a pending request and
emails a confirmation link — the tenant (a real Postgres schema) isn't
provisioned until that link is clicked. This keeps a typed-in, unverified
email address from immediately creating a real schema (see /redeem for
the admin-issued-code alternative, which has no such gap since David
issues the code himself)."""

import logging
import os
import re
import secrets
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
PENDING_EXPIRY_DAYS = 7  # an unconfirmed signup's link goes stale after this long
# Minimum gap between resent confirmation emails for the same pending signup —
# the only thing stopping this public, unauthenticated endpoint from being
# scripted to email-bomb an arbitrary address (MAX_SIGNUPS_PER_DAY only caps
# brand-new signups, not resends to an email that's already pending).
RESEND_COOLDOWN_SECONDS = 60
# Global cap on signup *requests* per rolling 24h — the one gate standing
# between this public, unauthenticated endpoint and someone scripting it to
# flood pending rows / confirmation emails. No per-IP limiting (nothing here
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


def _confirm_url(token: str) -> str:
    app_url = os.environ.get("APP_URL", "https://waypoint-ops.com")
    return f"{app_url}/trial/confirm?token={token}"


def _send_confirm_email(email: str, railway_name: str, token: str) -> None:
    import smtplib
    from email import policy
    from email.message import EmailMessage

    smtp_user = os.environ.get("SMTP_USER")
    smtp_pass = os.environ.get("SMTP_PASS", "")
    smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_from = os.environ.get("SMTP_FROM", smtp_user)

    if not smtp_user:
        logger.warning("SMTP_USER not set — skipping trial confirmation email to %s", email)
        return

    smtp_pass = "".join(c for c in smtp_pass if 32 < ord(c) < 127)
    confirm_url = _confirm_url(token)
    subject = f"Confirm your Waypoint trial — {railway_name}"
    body = (
        f"<p>Almost there! Click below to create your <strong>{railway_name}</strong> "
        f"layout and start your 60-day free trial.</p>"
        f'<p><a href="{confirm_url}">Confirm and create my layout</a></p>'
        f"<p style='color:#999;font-size:12px'>Or copy this link: {confirm_url}</p>"
        f"<p style='color:#999;font-size:12px'>This link expires in {PENDING_EXPIRY_DAYS} days. "
        f"If you didn't request this, you can ignore this email.</p>"
    )

    try:
        msg = EmailMessage(policy=policy.SMTP)
        msg["Subject"] = subject
        msg["From"] = smtp_from
        msg["To"] = email
        msg.set_content(body, subtype="html", charset="utf-8")
        with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as srv:
            srv.starttls()
            srv.login(smtp_user, smtp_pass)
            srv.send_message(msg)
        logger.info("Trial confirmation email sent to %s", email)
    except Exception as e:
        logger.warning("Failed to send trial confirmation email to %s: %s", email, e)


@router.post("/trial-signup", status_code=201)
def create_trial_signup(data: TrialSignupCreate, db: Session = Depends(get_db)):
    if data.website.strip():
        # Honeypot tripped — report success without doing anything, same as a
        # real signup from the bot's point of view, so it doesn't adapt.
        return {"ok": True, "pending": True}

    email = data.email.strip().lower()
    railway_name = data.railway_name.strip()
    if not email or not _EMAIL_RE.match(email):
        raise HTTPException(422, "Please enter a valid email address.")
    if not railway_name or len(railway_name) > 80:
        raise HTTPException(422, "Please enter your railway's name (up to 80 characters).")

    existing = db.query(TrialSignup).filter_by(email=email).first()
    if existing and existing.confirmed_at:
        return {"ok": True, "tenant_url": _tenant_url(existing.tenant_slug), "already_requested": True}

    if existing:
        # Unconfirmed — resend using the same token rather than erroring out,
        # unless it's gone stale, in which case refresh it in place.
        stale_cutoff = datetime.utcnow() - timedelta(days=PENDING_EXPIRY_DAYS)
        if existing.created_at < stale_cutoff:
            existing.railway_name = railway_name
            existing.confirm_token = secrets.token_urlsafe(24)
            existing.created_at = datetime.utcnow()
            existing.last_sent_at = datetime.utcnow()
            db.commit()
            _send_confirm_email(email, railway_name, existing.confirm_token)
        elif datetime.utcnow() - existing.last_sent_at >= timedelta(seconds=RESEND_COOLDOWN_SECONDS):
            existing.last_sent_at = datetime.utcnow()
            db.commit()
            _send_confirm_email(email, railway_name, existing.confirm_token)
        # else: still in cooldown — report success without actually re-sending,
        # same response shape either way so this isn't a usable timing oracle.
        return {"ok": True, "pending": True}

    cutoff = datetime.now(timezone.utc) - timedelta(days=1)
    recent_count = db.query(TrialSignup).filter(TrialSignup.created_at >= cutoff).count()
    if recent_count >= MAX_SIGNUPS_PER_DAY:
        raise HTTPException(
            429,
            "We're seeing high demand for trial signups right now — please try again in a "
            "few hours, or email support@waypoint-ops.com and we'll set one up for you.",
        )

    token = secrets.token_urlsafe(24)
    db.add(TrialSignup(email=email, railway_name=railway_name, confirm_token=token))
    db.commit()

    _send_confirm_email(email, railway_name, token)
    logger.info("Trial signup pending confirmation: %s (%s)", railway_name, email)
    return {"ok": True, "pending": True}


@router.get("/trial-confirm/{token}")
def confirm_trial_signup(token: str, db: Session = Depends(get_db)):
    # Locks the row until this request commits or raises, so a second request
    # for the same token (double-click, two devices, a link-scanner bot
    # followed by the real click) blocks here instead of also reading
    # confirmed_at as None and racing into provision_tenant a second time.
    signup = db.query(TrialSignup).filter_by(confirm_token=token).with_for_update().first()
    if not signup:
        raise HTTPException(404, "This confirmation link is invalid. Please request a new trial.")

    if signup.confirmed_at:
        # Already confirmed — re-clicking the email link is harmless, just
        # hand back the same tenant rather than trying to provision again.
        return {"ok": True, "tenant_url": _tenant_url(signup.tenant_slug)}

    stale_cutoff = datetime.utcnow() - timedelta(days=PENDING_EXPIRY_DAYS)
    if signup.created_at < stale_cutoff:
        raise HTTPException(410, "This confirmation link has expired. Please request a new trial.")

    from admin.provisioning import provision_tenant, send_welcome_email, slugify, unique_slug

    slug = unique_slug(slugify(signup.railway_name), db)
    expires_at = datetime.now(timezone.utc) + timedelta(days=TRIAL_DAYS)

    try:
        provision_tenant(slug=slug, name=signup.railway_name, admin_email=signup.email, expires_at=expires_at)
    except ValueError as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        logger.error("Trial confirmation provisioning failed for %s: %s", signup.email, e)
        raise HTTPException(
            500,
            "Something went wrong setting up your layout. Please email "
            "support@waypoint-ops.com and we'll get you sorted.",
        )

    send_welcome_email(signup.email, slug, signup.railway_name, expires_at)

    signup.tenant_slug = slug
    signup.confirmed_at = datetime.utcnow()
    db.commit()

    logger.info("Trial signup confirmed and provisioned: %s → %s (%s)", signup.railway_name, slug, signup.email)
    return {"ok": True, "tenant_url": _tenant_url(slug)}
