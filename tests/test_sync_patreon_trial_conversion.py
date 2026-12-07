# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

"""Trial-to-Patreon conversion and 60-day trial expiry sweep in
admin/sync_patreon.py. These are the pieces of sync() extracted to take a
db session directly, since sync() itself requires Postgres and manages its
own SessionLocal() — not reachable from the SQLite test fixtures."""

from datetime import datetime, timedelta, timezone

from admin.sync_patreon import convert_trial_to_patreon, find_convertible_trial, sweep_expired_trials
from models import Tenant, TrialSignup


def _make_confirmed_trial(db, email, slug, railway_name="Test RR"):
    tenant = Tenant(slug=slug, name=railway_name, schema_name=f"t_{slug}", subscription_status="active",
                     subscription_expires_at=datetime.now(timezone.utc) + timedelta(days=60))
    db.add(tenant)
    db.add(TrialSignup(
        email=email, railway_name=railway_name, confirm_token=f"token-{slug}",
        tenant_slug=slug, confirmed_at=datetime.utcnow(),
    ))
    db.commit()
    return tenant


def test_find_convertible_trial_matches_confirmed_unlinked_tenant(db_session):
    _make_confirmed_trial(db_session, "owner@example.com", "cascade-rr")
    tenant = find_convertible_trial(db_session, "owner@example.com")
    assert tenant is not None
    assert tenant.slug == "cascade-rr"


def test_find_convertible_trial_is_case_insensitive(db_session):
    _make_confirmed_trial(db_session, "owner@example.com", "cascade-rr")
    tenant = find_convertible_trial(db_session, "Owner@Example.com")
    assert tenant is not None


def test_find_convertible_trial_ignores_already_linked_tenant(db_session):
    tenant = _make_confirmed_trial(db_session, "owner@example.com", "cascade-rr")
    tenant.patreon_member_id = "existing-member-id"
    db_session.commit()
    assert find_convertible_trial(db_session, "owner@example.com") is None


def test_find_convertible_trial_ignores_unconfirmed_signup(db_session):
    tenant = Tenant(slug="pending-rr", name="Pending RR", schema_name="t_pending_rr", subscription_status="active")
    db_session.add(tenant)
    db_session.add(TrialSignup(
        email="pending@example.com", railway_name="Pending RR",
        confirm_token="tok", tenant_slug=None, confirmed_at=None,
    ))
    db_session.commit()
    assert find_convertible_trial(db_session, "pending@example.com") is None


def test_find_convertible_trial_returns_none_for_unknown_email(db_session):
    assert find_convertible_trial(db_session, "nobody@example.com") is None


def test_convert_trial_to_patreon_links_and_clears_expiry(db_session):
    tenant = _make_confirmed_trial(db_session, "owner@example.com", "cascade-rr")
    convert_trial_to_patreon(db_session, tenant, "patreon-member-123")

    db_session.refresh(tenant)
    assert tenant.patreon_member_id == "patreon-member-123"
    assert tenant.subscription_status == "active"
    assert tenant.subscription_expires_at is None


def test_convert_trial_to_patreon_reactivates_a_suspended_tenant(db_session):
    tenant = _make_confirmed_trial(db_session, "owner@example.com", "cascade-rr")
    tenant.subscription_status = "suspended"
    db_session.commit()

    convert_trial_to_patreon(db_session, tenant, "patreon-member-123")
    db_session.refresh(tenant)
    assert tenant.subscription_status == "active"


def test_sweep_expired_trials_flags_and_suspends_past_due_tenant(db_session, monkeypatch):
    tenant = _make_confirmed_trial(db_session, "expired@example.com", "expired-rr")
    tenant.subscription_expires_at = datetime.now(timezone.utc) - timedelta(days=1)
    db_session.commit()

    def fake_suspend_tenant(slug):
        t = db_session.query(Tenant).filter_by(slug=slug).first()
        t.subscription_status = "suspended"
        t.subscription_expires_at = datetime.now(timezone.utc) + timedelta(days=30)
        db_session.commit()

    import admin.provisioning as provisioning
    monkeypatch.setattr(provisioning, "suspend_tenant", fake_suspend_tenant)

    slugs = sweep_expired_trials(db_session)
    assert slugs == ["expired-rr"]

    db_session.refresh(tenant)
    assert tenant.subscription_status == "suspended"
    # 30-day grace, not an immediate hard cutoff
    expires = tenant.subscription_expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    assert expires > datetime.now(timezone.utc) + timedelta(days=29)


def test_sweep_expired_trials_leaves_unexpired_tenant_alone(db_session, monkeypatch):
    _make_confirmed_trial(db_session, "fresh@example.com", "fresh-rr")  # expires in 60 days

    calls = []
    import admin.provisioning as provisioning
    monkeypatch.setattr(provisioning, "suspend_tenant", lambda slug: calls.append(slug))

    slugs = sweep_expired_trials(db_session)
    assert slugs == []
    assert calls == []


def test_sweep_expired_trials_ignores_already_patreon_linked_tenant(db_session, monkeypatch):
    tenant = _make_confirmed_trial(db_session, "owner@example.com", "cascade-rr")
    tenant.patreon_member_id = "already-a-patron"
    tenant.subscription_expires_at = datetime.now(timezone.utc) - timedelta(days=1)
    db_session.commit()

    calls = []
    import admin.provisioning as provisioning
    monkeypatch.setattr(provisioning, "suspend_tenant", lambda slug: calls.append(slug))

    slugs = sweep_expired_trials(db_session)
    assert slugs == []
    assert calls == []


def test_sweep_expired_trials_dry_run_reports_without_suspending(db_session, monkeypatch):
    tenant = _make_confirmed_trial(db_session, "expired@example.com", "expired-rr")
    tenant.subscription_expires_at = datetime.now(timezone.utc) - timedelta(days=1)
    db_session.commit()

    calls = []
    import admin.provisioning as provisioning
    monkeypatch.setattr(provisioning, "suspend_tenant", lambda slug: calls.append(slug))

    slugs = sweep_expired_trials(db_session, dry_run=True)
    assert slugs == ["expired-rr"]
    assert calls == []  # dry run never actually suspends

    db_session.refresh(tenant)
    assert tenant.subscription_status == "active"  # untouched
