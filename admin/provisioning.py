# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

"""Tenant provisioning: create schema, tables, and Supabase auth user."""
import os
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.schema import CreateTable

RESERVED_SLUGS = frozenset([
    "www", "api", "waypoint", "static", "health", "demo",
    "admin", "app", "signup", "webhook", "webhooks",
])
def _get_alembic_head() -> str:
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    cfg = Config("alembic.ini")
    script = ScriptDirectory.from_config(cfg)
    return script.get_current_head()


# ── Slug helpers ──────────────────────────────────────────────────────────────

def slugify(text_input: str) -> str:
    slug = text_input.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    slug = slug.strip("-")
    return slug or "tenant"


def validate_slug(slug: str) -> None:
    if len(slug) < 3:
        raise ValueError(f"Slug must be at least 3 characters: {slug!r}")
    if len(slug) > 30:
        raise ValueError(f"Slug must be at most 30 characters: {slug!r}")
    if not re.match(r"^[a-z0-9][a-z0-9-]*[a-z0-9]$", slug):
        raise ValueError(f"Slug must be lowercase alphanumeric with hyphens (not at start/end): {slug!r}")
    if slug in RESERVED_SLUGS:
        raise ValueError(f"Slug {slug!r} is reserved")


def unique_slug(base: str, db) -> str:
    """Return base slug, or base2, base3, ... until unique."""
    from models import Tenant
    slug = base
    i = 2
    while db.query(Tenant).filter(Tenant.slug == slug).first():
        slug = f"{base}{i}"
        i += 1
    return slug


# ── Core provisioning ─────────────────────────────────────────────────────────

def _seed_car_types(schema_name: str) -> None:
    """Seed default car types into a tenant schema if the table is empty."""
    from database import SessionLocal, DEFAULT_CAR_TYPES
    from models import CarType
    from pathlib import Path
    from sqlalchemy import text

    db = SessionLocal()
    try:
        db.execute(text(f'SET search_path TO "{schema_name}", public'))
        if db.query(CarType).count() > 0:
            return
        for name in DEFAULT_CAR_TYPES:
            db.add(CarType(name=name))
        db.flush()
        static_dir = Path("static/images/car-types")
        if static_dir.exists():
            for ct in db.query(CarType).all():
                slug = ct.name.replace(" ", "-")
                for ext in (".svg", ".png", ".jpg", ".jpeg", ".webp"):
                    if (static_dir / f"{slug}{ext}").exists():
                        ct.default_photo_path = str(static_dir / f"{slug}{ext}")
                        break
        db.commit()
        print(f"[provision] Seeded {db.query(CarType).count()} car types into {schema_name}")
    finally:
        db.close()


def _seed_commodity_map(schema_name: str) -> None:
    """Seed default commodity → car type mappings into a tenant schema if empty."""
    from database import SessionLocal
    from models import CommodityCarTypeMap
    from sqlalchemy import text
    from routers.commodity_map import _DEFAULT_COMMODITY_MAP

    db = SessionLocal()
    try:
        db.execute(text(f'SET search_path TO "{schema_name}", public'))
        if db.query(CommodityCarTypeMap).count() > 0:
            return
        for commodity, car_type in _DEFAULT_COMMODITY_MAP:
            db.add(CommodityCarTypeMap(commodity=commodity, car_type=car_type))
        db.commit()
        print(f"[provision] Seeded {len(_DEFAULT_COMMODITY_MAP)} commodity mappings into {schema_name}")
    finally:
        db.close()


def provision_tenant(
    slug: str,
    name: str,
    admin_email: str,
    patreon_member_id: str | None = None,
    expires_at: datetime | None = None,
) -> dict:
    """
    Provision a new tenant:
    1. Validate slug uniqueness
    2. Create Postgres schema t_{slug}
    3. Create all tenant tables + alembic_version in new schema
    4. Insert Tenant row in public.tenants
    5. Create Supabase Auth admin user (if Supabase configured)
    """
    from database import engine, Base, _is_sqlite, SessionLocal
    from models import Tenant

    if _is_sqlite:
        raise RuntimeError(
            "provision_tenant() requires Postgres — set DATABASE_URL to the Supabase DSN"
        )

    validate_slug(slug)
    schema_name = "t_" + slug.replace("-", "_")

    db = SessionLocal()
    try:
        if db.query(Tenant).filter(Tenant.slug == slug).first():
            raise ValueError(f"Tenant with slug {slug!r} already exists")

        # 1+2. Create schema and all tenant tables
        _create_tenant_schema(engine, Base, schema_name)
        _seed_car_types(schema_name)
        _seed_commodity_map(schema_name)

        # 3. Insert tenant row
        tenant = Tenant(
            slug=slug,
            name=name,
            schema_name=schema_name,
            subscription_status="active",
            patreon_member_id=patreon_member_id,
            subscription_expires_at=expires_at,
        )
        db.add(tenant)
        db.commit()
        db.refresh(tenant)

        # 4. Create Supabase Auth admin user
        user_id = _create_supabase_user(admin_email, slug, "admin", tenant_name=name)

        result = {
            "tenant_id": tenant.id,
            "slug": slug,
            "name": name,
            "schema_name": schema_name,
            "admin_email": admin_email,
            "supabase_user_id": user_id,
            "url": f"https://{slug}.waypoint.app",
        }
        print(f"[provision] Tenant {slug!r} provisioned → schema={schema_name}")
        return result

    finally:
        db.close()


def _create_tenant_schema(engine, Base, schema_name: str) -> None:
    """Create schema and all tenant tables within it."""
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema_name}"'))
        conn.execute(text(f'SET search_path TO "{schema_name}"'))

        for table in Base.metadata.sorted_tables:
            if table.schema is None:  # skip public.tenants
                conn.execute(CreateTable(table, if_not_exists=True))

        # Reset all sequences to 1 so new tenant PKs start clean
        for table in Base.metadata.sorted_tables:
            if table.schema is not None:
                continue
            for col in table.columns:
                if col.autoincrement and col.primary_key:
                    seq = f"{table.name}_id_seq"
                    conn.execute(text(f"ALTER SEQUENCE IF EXISTS {seq} RESTART WITH 1"))

        # Create alembic_version table and mark as fully migrated
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS alembic_version (
                version_num VARCHAR(32) NOT NULL,
                CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)
            )
        """))
        conn.execute(
            text("INSERT INTO alembic_version (version_num) VALUES (:v) ON CONFLICT DO NOTHING"),
            {"v": _get_alembic_head()},
        )


def _create_supabase_user(email: str, tenant_slug: str, role: str, tenant_name: str = "") -> str | None:
    """Invite a user via Supabase Auth. Returns user ID, or None if not configured.

    Uses generate_link() rather than invite_user_by_email() — the latter has
    Supabase send its own invite email, whose confirmation link redirect is
    checked against the project's "Redirect URLs" allowlist. That allowlist
    can't realistically list every tenant's dynamic subdomain, so Supabase
    rejects the redirect and the member sees an "invalid link" error (this is
    exactly what happened to a Patreon member's first invite). generate_link
    sidesteps the allowlist entirely — we build our own confirm URL through
    /auth/confirm (which JS-redirects to the right tenant subdomain) and send
    it via our own SMTP, same pattern routers/settings.py's invite_operator()
    already uses for inviting additional operators to an existing tenant.
    """
    supabase_url = os.environ.get("SUPABASE_URL")
    supabase_key = os.environ.get("SUPABASE_KEY")
    if not (supabase_url and supabase_key):
        print(f"[provision] SUPABASE_URL not set — skipping auth user creation for {email}")
        return None
    try:
        import httpx
        from supabase import create_client, ClientOptions
        client = create_client(supabase_url, supabase_key, options=ClientOptions(httpx_client=httpx.Client(timeout=15)))

        link_type = "invite"
        try:
            link_resp = client.auth.admin.generate_link({
                "type": "invite",
                "email": email,
                "options": {"data": {"tenant_slug": tenant_slug, "role": role}},
            })
        except Exception as gen_err:
            # Email already has a Supabase user (e.g. a prior invite_user_by_email
            # call already created one) — fall back to a magic link, same as
            # invite_operator()'s identical fallback.
            if "registered" in str(gen_err).lower() or "exists" in str(gen_err).lower():
                link_type = "magiclink"
                link_resp = client.auth.admin.generate_link({
                    "type": "magiclink",
                    "email": email,
                    "options": {"data": {"tenant_slug": tenant_slug, "role": role}},
                })
                client.auth.admin.update_user_by_id(
                    str(link_resp.user.id),
                    {"user_metadata": {"tenant_slug": tenant_slug, "role": role}},
                )
            else:
                raise

        hashed_token = link_resp.properties.hashed_token
        user_id = getattr(link_resp.user, "id", None)

        app_url = os.environ.get("APP_URL", "https://waypoint-ops.com")
        base = app_url.split("://", 1)[-1].removeprefix("www.")
        tenant_url = f"https://{tenant_slug}.{base}"

        from urllib.parse import quote
        confirm_url = (
            f"{app_url}/auth/confirm"
            f"?token_hash={hashed_token}"
            f"&type={link_type}"
            f"&next={quote(tenant_url, safe='')}"
        )

        _send_invite_email(email, tenant_name or tenant_slug, confirm_url)
        print(f"[provision] Invite link generated and emailed to {email} (id={user_id})")
        return user_id
    except Exception as e:
        print(f"[provision] Warning: failed to create Supabase user for {email}: {e}")
        return None


def _send_invite_email(admin_email: str, tenant_name: str, confirm_url: str) -> None:
    """Send the initial invite — the app-hosted confirm link, not Supabase's own
    invite email. Non-fatal: provisioning still succeeds if SMTP isn't configured
    or the send fails, matching _create_supabase_user's existing tolerance."""
    import smtplib
    from email.message import EmailMessage
    from email import policy

    smtp_user = os.environ.get("SMTP_USER")
    smtp_pass = os.environ.get("SMTP_PASS", "")
    smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_from = os.environ.get("SMTP_FROM", smtp_user)

    if not smtp_user:
        print(f"[provision] SMTP_USER not set — skipping invite email to {admin_email}")
        return

    smtp_pass = "".join(c for c in smtp_pass if ord(c) > 32 and ord(c) < 127)
    subject = f"Your Waypoint layout is ready — {tenant_name}"
    body = (
        f"<p>Your Waypoint layout <strong>{tenant_name}</strong> is live!</p>"
        f'<p><a href="{confirm_url}">Accept invitation &amp; set your password</a></p>'
        f"<p style='color:#999;font-size:12px'>Or copy this link: {confirm_url}</p>"
    )

    try:
        msg = EmailMessage(policy=policy.SMTP)
        msg["Subject"] = subject
        msg["From"] = smtp_from
        msg["To"] = admin_email
        msg.set_content(body, subtype="html", charset="utf-8")
        with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as srv:
            srv.starttls()
            srv.login(smtp_user, smtp_pass)
            srv.send_message(msg)
        print(f"[provision] Invite email sent to {admin_email}")
    except Exception as e:
        print(f"[provision] Warning: failed to send invite email to {admin_email}: {e}")


# ── Subscription helpers ──────────────────────────────────────────────────────

def suspend_tenant(slug: str, grace_days: int = 30) -> bool:
    from database import SessionLocal
    from models import Tenant
    from middleware.tenant import invalidate_tenant_cache

    db = SessionLocal()
    try:
        tenant = db.query(Tenant).filter(Tenant.slug == slug).first()
        if not tenant:
            return False
        tenant.subscription_status = "suspended"
        tenant.subscription_expires_at = datetime.now(timezone.utc) + timedelta(days=grace_days)
        db.commit()
        invalidate_tenant_cache(slug)
        print(f"[provision] Tenant {slug!r} suspended (grace until {tenant.subscription_expires_at.date()})")
        return True
    finally:
        db.close()


def extend_tenant_lease(slug: str, days: int) -> bool:
    from database import SessionLocal
    from models import Tenant
    from middleware.tenant import invalidate_tenant_cache

    db = SessionLocal()
    try:
        tenant = db.query(Tenant).filter(Tenant.slug == slug).first()
        if not tenant:
            return False
        base = tenant.subscription_expires_at or datetime.now(timezone.utc)
        if base.tzinfo is None:
            base = base.replace(tzinfo=timezone.utc)
        tenant.subscription_expires_at = base + timedelta(days=days)
        if tenant.subscription_status != "active":
            tenant.subscription_status = "active"
        db.commit()
        invalidate_tenant_cache(slug)
        print(f"[provision] Tenant {slug!r} lease extended by {days}d → {tenant.subscription_expires_at.date()}")
        return True
    finally:
        db.close()


def delete_tenant(slug: str) -> bool:
    from database import SessionLocal
    from models import Tenant
    from middleware.tenant import invalidate_tenant_cache

    db = SessionLocal()
    try:
        tenant = db.query(Tenant).filter(Tenant.slug == slug).first()
        if not tenant:
            return False
        tenant.subscription_status = "deleted"
        db.commit()
        invalidate_tenant_cache(slug)
        print(f"[provision] Tenant {slug!r} marked deleted")
        return True
    finally:
        db.close()


def send_welcome_email(admin_email: str, slug: str, tenant_name: str, expires_at: datetime | None) -> None:
    """Send a welcome email to a newly provisioned tenant admin via SMTP."""
    import smtplib
    from email.message import EmailMessage
    from email import policy

    smtp_user = os.environ.get("SMTP_USER")
    smtp_pass = os.environ.get("SMTP_PASS", "")
    smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_from = os.environ.get("SMTP_FROM", smtp_user)
    app_url = os.environ.get("APP_URL", "https://waypoint-ops.com")
    base = app_url.split("://", 1)[-1].removeprefix("www.")

    if not smtp_user:
        print(f"[provision] SMTP_USER not set — skipping welcome email to {admin_email}")
        return

    smtp_pass = "".join(c for c in smtp_pass if ord(c) > 32 and ord(c) < 127)
    tenant_url = f"https://{slug}.{base}"
    expiry_str = expires_at.strftime("%B %d, %Y") if expires_at else "no fixed expiry"

    subject = f"Your Waypoint layout is ready — {tenant_name}"
    body = (
        f"<p>Your Waypoint layout <strong>{tenant_name}</strong> is live!</p>"
        f'<p><a href="{tenant_url}">Visit your layout: {tenant_url}</a></p>'
        f"<p>You'll be prompted to set a password on your first visit.</p>"
        f"<p>Your access expires on <strong>{expiry_str}</strong>. "
        f"Reply to this email to renew.</p>"
    )

    try:
        msg = EmailMessage(policy=policy.SMTP)
        msg["Subject"] = subject
        msg["From"] = smtp_from
        msg["To"] = admin_email
        msg.set_content(body, subtype="html", charset="utf-8")
        with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as srv:
            srv.starttls()
            srv.login(smtp_user, smtp_pass)
            srv.send_message(msg)
        print(f"[provision] Welcome email sent to {admin_email}")
    except Exception as e:
        print(f"[provision] Warning: failed to send welcome email to {admin_email}: {e}")


def reactivate_tenant(slug: str) -> bool:
    from database import SessionLocal
    from models import Tenant
    from middleware.tenant import invalidate_tenant_cache

    db = SessionLocal()
    try:
        tenant = db.query(Tenant).filter(Tenant.slug == slug).first()
        if not tenant:
            return False
        tenant.subscription_status = "active"
        tenant.subscription_expires_at = None
        db.commit()
        invalidate_tenant_cache(slug)
        print(f"[provision] Tenant {slug!r} reactivated")
        return True
    finally:
        db.close()
