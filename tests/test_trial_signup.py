# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

"""Self-serve 60-day trial signup from the landing page: request
(/api/trial-signup) and confirm (/api/trial-confirm/{token})."""

from datetime import datetime, timedelta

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


def test_trial_signup_creates_pending_row_without_provisioning(client, db_session, monkeypatch):
    calls = []
    _patch_provisioning(monkeypatch, calls)

    r = client.post("/api/trial-signup", json={
        "railway_name": "Blue Ridge & Western",
        "email": "Engineer@Example.com",
    })
    assert r.status_code == 201
    body = r.json()
    assert body["ok"] is True
    assert body["pending"] is True
    assert "tenant_url" not in body

    assert calls == []  # nothing provisioned yet
    rows = db_session.query(TrialSignup).all()
    assert len(rows) == 1
    assert rows[0].email == "engineer@example.com"
    assert rows[0].confirmed_at is None
    assert rows[0].tenant_slug is None
    assert rows[0].confirm_token


def test_confirm_provisions_tenant_and_marks_confirmed(client, db_session, monkeypatch):
    calls = []
    _patch_provisioning(monkeypatch, calls)

    client.post("/api/trial-signup", json={"railway_name": "Blue Ridge & Western", "email": "a@example.com"})
    token = db_session.query(TrialSignup).filter_by(email="a@example.com").first().confirm_token

    r = client.get(f"/api/trial-confirm/{token}")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["tenant_url"].startswith("https://blue-ridge")

    assert len(calls) == 1
    assert calls[0]["email"] == "a@example.com"
    assert calls[0]["name"] == "Blue Ridge & Western"

    row = db_session.query(TrialSignup).filter_by(email="a@example.com").first()
    assert row.confirmed_at is not None
    assert row.tenant_slug.startswith("blue-ridge")


def test_confirm_unknown_token_404s(client, db_session, monkeypatch):
    calls = []
    _patch_provisioning(monkeypatch, calls)
    r = client.get("/api/trial-confirm/not-a-real-token")
    assert r.status_code == 404
    assert calls == []


def test_confirm_twice_is_idempotent(client, db_session, monkeypatch):
    calls = []
    _patch_provisioning(monkeypatch, calls)

    client.post("/api/trial-signup", json={"railway_name": "Twice RR", "email": "twice@example.com"})
    token = db_session.query(TrialSignup).filter_by(email="twice@example.com").first().confirm_token

    r1 = client.get(f"/api/trial-confirm/{token}")
    r2 = client.get(f"/api/trial-confirm/{token}")
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["tenant_url"] == r2.json()["tenant_url"]
    assert len(calls) == 1  # provisioned exactly once, not twice


def test_confirm_expired_pending_token_returns_410(client, db_session, monkeypatch):
    calls = []
    _patch_provisioning(monkeypatch, calls)

    db_session.add(TrialSignup(
        email="stale@example.com", railway_name="Stale RR", confirm_token="stale-token-123",
        created_at=datetime.utcnow() - timedelta(days=8),
    ))
    db_session.commit()

    r = client.get("/api/trial-confirm/stale-token-123")
    assert r.status_code == 410
    assert calls == []


def test_trial_signup_honeypot_silently_skips(client, db_session, monkeypatch):
    calls = []
    _patch_provisioning(monkeypatch, calls)

    r = client.post("/api/trial-signup", json={
        "railway_name": "Bot Railway",
        "email": "bot@example.com",
        "website": "http://spam.example.com",
    })
    assert r.status_code == 201
    assert r.json()["pending"] is True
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


def test_duplicate_pending_signup_resends_without_new_row(client, db_session, monkeypatch):
    calls = []
    _patch_provisioning(monkeypatch, calls)

    r1 = client.post("/api/trial-signup", json={"railway_name": "First RR", "email": "same@example.com"})
    token1 = db_session.query(TrialSignup).filter_by(email="same@example.com").first().confirm_token

    r2 = client.post("/api/trial-signup", json={"railway_name": "Second Attempt RR", "email": "same@example.com"})
    assert r2.status_code == 201
    assert r2.json()["pending"] is True

    rows = db_session.query(TrialSignup).filter_by(email="same@example.com").all()
    assert len(rows) == 1  # still just one pending row, not two
    assert rows[0].confirm_token == token1  # same token re-sent, not rotated
    assert calls == []  # never provisioned


def test_resend_within_cooldown_is_not_actually_emailed(client, db_session, monkeypatch):
    """A public, unauthenticated endpoint that resends on every call with no
    throttle is an email bomb waiting to happen — repeated POSTs within the
    cooldown must not trigger a second outbound email."""
    import routers.trial_signup as trial_signup_module
    sent = []
    monkeypatch.setattr(trial_signup_module, "_send_confirm_email",
                         lambda email, name, token: sent.append(email))

    client.post("/api/trial-signup", json={"railway_name": "First RR", "email": "spam@example.com"})
    assert len(sent) == 1

    for _ in range(5):
        r = client.post("/api/trial-signup", json={"railway_name": "First RR", "email": "spam@example.com"})
        assert r.status_code == 201  # still reports success — no timing oracle
    assert len(sent) == 1  # none of the rapid repeats actually sent anything


def test_resend_after_cooldown_sends_again(client, db_session, monkeypatch):
    import routers.trial_signup as trial_signup_module
    sent = []
    monkeypatch.setattr(trial_signup_module, "_send_confirm_email",
                         lambda email, name, token: sent.append(email))

    client.post("/api/trial-signup", json={"railway_name": "First RR", "email": "patient@example.com"})
    assert len(sent) == 1

    row = db_session.query(TrialSignup).filter_by(email="patient@example.com").first()
    row.last_sent_at = datetime.utcnow() - timedelta(seconds=trial_signup_module.RESEND_COOLDOWN_SECONDS + 1)
    db_session.commit()

    client.post("/api/trial-signup", json={"railway_name": "First RR", "email": "patient@example.com"})
    assert len(sent) == 2


def test_duplicate_confirmed_signup_returns_existing_tenant(client, db_session, monkeypatch):
    calls = []
    _patch_provisioning(monkeypatch, calls)

    client.post("/api/trial-signup", json={"railway_name": "First RR", "email": "confirmed@example.com"})
    token = db_session.query(TrialSignup).filter_by(email="confirmed@example.com").first().confirm_token
    confirm_resp = client.get(f"/api/trial-confirm/{token}")
    first_url = confirm_resp.json()["tenant_url"]

    r = client.post("/api/trial-signup", json={"railway_name": "Second Attempt RR", "email": "confirmed@example.com"})
    assert r.status_code == 201
    assert r.json()["tenant_url"] == first_url
    assert r.json()["already_requested"] is True
    assert len(calls) == 1  # only the original confirm provisioned anything


def test_trial_signup_rate_limited_after_daily_cap(client, db_session, monkeypatch):
    calls = []
    _patch_provisioning(monkeypatch, calls)

    now = datetime.utcnow()
    for i in range(20):
        db_session.add(TrialSignup(
            email=f"user{i}@example.com", railway_name=f"RR {i}",
            confirm_token=f"token-{i}", created_at=now - timedelta(hours=1),
        ))
    db_session.commit()

    r = client.post("/api/trial-signup", json={"railway_name": "Too Late RR", "email": "toolate@example.com"})
    assert r.status_code == 429
    assert calls == []


def test_confirm_provisioning_failure_leaves_row_unconfirmed_for_retry(client, db_session, monkeypatch):
    client.post("/api/trial-signup", json={"railway_name": "Doomed RR", "email": "doomed@example.com"})
    token = db_session.query(TrialSignup).filter_by(email="doomed@example.com").first().confirm_token

    def failing_provision_tenant(*args, **kwargs):
        raise RuntimeError("schema creation failed")
    monkeypatch.setattr(provisioning, "provision_tenant", failing_provision_tenant)

    r = client.get(f"/api/trial-confirm/{token}")
    assert r.status_code == 500

    row = db_session.query(TrialSignup).filter_by(email="doomed@example.com").first()
    assert row.confirmed_at is None
    assert row.tenant_slug is None
