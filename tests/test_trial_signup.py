# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: MIT

"""Self-serve 60-day trial signup from the landing page (/api/trial-signup)."""

from datetime import datetime, timedelta, timezone

import admin.provisioning as provisioning
from models import TrialSignup


def _patch_provisioning(monkeypatch, calls):
    def fake_provision_tenant(slug, name, admin_email, patreon_member_id=None, expires_at=None):
        calls.append({"slug": slug, "name": name, "email": admin_email, "expires_at": expires_at})
        return {"slug": slug}

    def fake_send_welcome_email(*args, **kwargs):
        pass

    monkeypatch.setattr(provisioning, "provision_tenant", fake_provision_tenant)
    monkeypatch.setattr(provisioning, "send_welcome_email", fake_send_welcome_email)


def test_trial_signup_provisions_tenant_and_records_signup(client, db_session, monkeypatch):
    calls = []
    _patch_provisioning(monkeypatch, calls)

    r = client.post("/api/trial-signup", json={
        "railway_name": "Blue Ridge & Western",
        "email": "Engineer@Example.com",
    })
    assert r.status_code == 201
    body = r.json()
    assert body["ok"] is True
    assert body["tenant_url"].startswith("https://blue-ridge")

    assert len(calls) == 1
    assert calls[0]["email"] == "engineer@example.com"  # normalized lowercase
    assert calls[0]["name"] == "Blue Ridge & Western"

    rows = db_session.query(TrialSignup).all()
    assert len(rows) == 1
    assert rows[0].email == "engineer@example.com"
    assert rows[0].railway_name == "Blue Ridge & Western"


def test_trial_signup_honeypot_silently_skips_provisioning(client, db_session, monkeypatch):
    calls = []
    _patch_provisioning(monkeypatch, calls)

    r = client.post("/api/trial-signup", json={
        "railway_name": "Bot Railway",
        "email": "bot@example.com",
        "website": "http://spam.example.com",
    })
    assert r.status_code == 201
    assert r.json()["tenant_url"] is None
    assert calls == []
    assert db_session.query(TrialSignup).count() == 0


def test_trial_signup_rejects_invalid_email(client, db_session, monkeypatch):
    calls = []
    _patch_provisioning(monkeypatch, calls)
    r = client.post("/api/trial-signup", json={"railway_name": "Test RR", "email": "not-an-email"})
    assert r.status_code == 422
    assert calls == []


def test_trial_signup_rejects_blank_railway_name(client, db_session, monkeypatch):
    calls = []
    _patch_provisioning(monkeypatch, calls)
    r = client.post("/api/trial-signup", json={"railway_name": "   ", "email": "a@b.com"})
    assert r.status_code == 422
    assert calls == []


def test_trial_signup_duplicate_email_reuses_existing_tenant(client, db_session, monkeypatch):
    calls = []
    _patch_provisioning(monkeypatch, calls)

    r1 = client.post("/api/trial-signup", json={"railway_name": "First RR", "email": "same@example.com"})
    assert r1.status_code == 201
    first_url = r1.json()["tenant_url"]

    r2 = client.post("/api/trial-signup", json={"railway_name": "Second Attempt RR", "email": "same@example.com"})
    assert r2.status_code == 201
    assert r2.json()["tenant_url"] == first_url
    assert r2.json()["already_requested"] is True

    # Only the first submission actually provisioned anything.
    assert len(calls) == 1
    assert db_session.query(TrialSignup).count() == 1


def test_trial_signup_rate_limited_after_daily_cap(client, db_session, monkeypatch):
    calls = []
    _patch_provisioning(monkeypatch, calls)

    now = datetime.now(timezone.utc)
    for i in range(20):
        db_session.add(TrialSignup(
            email=f"user{i}@example.com", railway_name=f"RR {i}",
            tenant_slug=f"rr-{i}", created_at=now - timedelta(hours=1),
        ))
    db_session.commit()

    r = client.post("/api/trial-signup", json={"railway_name": "Too Late RR", "email": "toolate@example.com"})
    assert r.status_code == 429
    assert calls == []


def test_trial_signup_provisioning_failure_returns_500_and_no_row_persisted(client, db_session, monkeypatch):
    def failing_provision_tenant(*args, **kwargs):
        raise RuntimeError("schema creation failed")
    monkeypatch.setattr(provisioning, "provision_tenant", failing_provision_tenant)

    r = client.post("/api/trial-signup", json={"railway_name": "Doomed RR", "email": "doomed@example.com"})
    assert r.status_code == 500
    assert db_session.query(TrialSignup).count() == 0
