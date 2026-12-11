# SPDX-FileCopyrightText: 2026 David Dalzell
# SPDX-License-Identifier: Elastic-2.0

"""Demo-tenant AI image-generation cost guardrails (issue #104): a per-email
lifetime cap on /api/cars/stylize, on top of demo_limits.py's existing
hourly bucket and the new daily global ceiling alongside it."""

from pathlib import Path

import pytest

import auth
import demo_limits
import vision
from models import DemoImageQuota


@pytest.fixture(autouse=True)
def _reset_demo_limits():
    demo_limits._counts.clear()
    yield
    demo_limits._counts.clear()


class _FakePart:
    def __init__(self, data):
        self.inline_data = type("Inline", (), {"data": data})()


class _FakeResponse:
    def __init__(self):
        content = type("Content", (), {"parts": [_FakePart(b"fake-png-bytes")]})()
        self.candidates = [type("Candidate", (), {"content": content})()]


class _FakeModels:
    def generate_content(self, **kwargs):
        return _FakeResponse()


class _FakeGenaiClient:
    last_api_key = None

    def __init__(self, api_key=None):
        _FakeGenaiClient.last_api_key = api_key
        self.models = _FakeModels()


def _seed_photo(tmp_path) -> str:
    p = tmp_path / "car.jpg"
    p.write_bytes(b"not-a-real-jpeg-but-bytes")
    return str(p)


def _make_demo(monkeypatch):
    """Makes the request look like it's on the demo tenant, and stubs out the
    real Gemini call so no network/API key is needed."""
    monkeypatch.setattr(auth, "is_demo", lambda request: True)
    monkeypatch.setattr("google.genai.Client", _FakeGenaiClient)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-test-key")


def test_stylize_requires_email_on_demo(client, db_session, monkeypatch, tmp_path):
    _make_demo(monkeypatch)
    photo_path = _seed_photo(tmp_path)
    r = client.post("/api/cars/stylize", json={"photo_path": photo_path})
    assert r.status_code == 401
    assert db_session.query(DemoImageQuota).count() == 0


def test_stylize_with_email_succeeds_and_creates_quota_row(client, db_session, monkeypatch, tmp_path):
    _make_demo(monkeypatch)
    photo_path = _seed_photo(tmp_path)
    r = client.post("/api/cars/stylize", json={"photo_path": photo_path, "email": "Engineer@Example.com"})
    assert r.status_code == 200
    row = db_session.query(DemoImageQuota).filter_by(email="engineer@example.com").first()
    assert row is not None
    assert row.stylize_count == 1


def test_stylize_email_lifetime_cap_enforced(client, db_session, monkeypatch, tmp_path):
    _make_demo(monkeypatch)
    photo_path = _seed_photo(tmp_path)
    for _ in range(demo_limits.STYLIZE_EMAIL_LIMIT):
        r = client.post("/api/cars/stylize", json={"photo_path": photo_path, "email": "capped@example.com"})
        assert r.status_code == 200

    r = client.post("/api/cars/stylize", json={"photo_path": photo_path, "email": "capped@example.com"})
    assert r.status_code == 403
    row = db_session.query(DemoImageQuota).filter_by(email="capped@example.com").first()
    assert row.stylize_count == demo_limits.STYLIZE_EMAIL_LIMIT


def test_stylize_lifetime_cap_is_per_email_not_global(client, db_session, monkeypatch, tmp_path):
    _make_demo(monkeypatch)
    photo_path = _seed_photo(tmp_path)
    for _ in range(demo_limits.STYLIZE_EMAIL_LIMIT):
        client.post("/api/cars/stylize", json={"photo_path": photo_path, "email": "first@example.com"})

    r = client.post("/api/cars/stylize", json={"photo_path": photo_path, "email": "second@example.com"})
    assert r.status_code == 200


def test_demo_limits_daily_cap_blocks_once_reached(monkeypatch):
    monkeypatch.setitem(demo_limits.DAILY_LIMITS, "stylize", 2)
    assert demo_limits.check_and_increment("stylize") is True
    assert demo_limits.check_and_increment("stylize") is True
    assert demo_limits.check_and_increment("stylize") is False


def test_demo_limits_daily_cap_independent_of_hourly_bucket(monkeypatch):
    # Hourly limit wide open, daily limit tight — daily should still bind.
    monkeypatch.setitem(demo_limits.LIMITS, "stylize", 1000)
    monkeypatch.setitem(demo_limits.DAILY_LIMITS, "stylize", 1)
    assert demo_limits.check_and_increment("stylize") is True
    assert demo_limits.check_and_increment("stylize") is False


def test_demo_limits_bucket_without_daily_limit_unaffected():
    # "analysis" has no entry in DAILY_LIMITS — only the hourly bucket applies.
    for _ in range(demo_limits.LIMITS["analysis"]):
        assert demo_limits.check_and_increment("analysis") is True
    assert demo_limits.check_and_increment("analysis") is False


def test_stylize_failed_generation_does_not_consume_quota(client, db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "is_demo", lambda request: True)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-test-key")

    class _BrokenModels:
        def generate_content(self, **kwargs):
            raise RuntimeError("upstream exploded")

    class _BrokenClient:
        def __init__(self, api_key=None):
            self.models = _BrokenModels()

    monkeypatch.setattr("google.genai.Client", _BrokenClient)
    photo_path = _seed_photo(tmp_path)

    r = client.post("/api/cars/stylize", json={"photo_path": photo_path, "email": "unlucky@example.com"})
    assert r.status_code == 500
    row = db_session.query(DemoImageQuota).filter_by(email="unlucky@example.com").first()
    # Row may or may not exist depending on whether the failure rolled back
    # the flush, but either way it must not have counted a successful image.
    assert row is None or row.stylize_count == 0


def test_stylize_uses_dedicated_demo_key_when_set(client, db_session, monkeypatch, tmp_path):
    _make_demo(monkeypatch)
    monkeypatch.setenv("DEMO_GEMINI_API_KEY", "demo-paid-key")
    photo_path = _seed_photo(tmp_path)

    r = client.post("/api/cars/stylize", json={"photo_path": photo_path, "email": "keyed@example.com"})
    assert r.status_code == 200
    assert _FakeGenaiClient.last_api_key == "demo-paid-key"


def test_stylize_falls_back_to_shared_key_when_demo_key_unset(client, db_session, monkeypatch, tmp_path):
    _make_demo(monkeypatch)
    monkeypatch.delenv("DEMO_GEMINI_API_KEY", raising=False)
    photo_path = _seed_photo(tmp_path)

    r = client.post("/api/cars/stylize", json={"photo_path": photo_path, "email": "unkeyed@example.com"})
    assert r.status_code == 200
    assert _FakeGenaiClient.last_api_key == "fake-test-key"  # the GEMINI_API_KEY _make_demo sets


def test_non_demo_tenant_never_uses_demo_key(client, db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "is_demo", lambda request: False)
    monkeypatch.setattr("google.genai.Client", _FakeGenaiClient)
    monkeypatch.setenv("GEMINI_API_KEY", "shared-free-key")
    monkeypatch.setenv("DEMO_GEMINI_API_KEY", "demo-paid-key")
    photo_path = _seed_photo(tmp_path)

    r = client.post("/api/cars/stylize", json={"photo_path": photo_path})
    assert r.status_code == 200
    assert _FakeGenaiClient.last_api_key == "shared-free-key"


def test_get_provider_uses_demo_key_for_demo_tenant():
    tenant = type("Tenant", (), {"slug": "demo", "vision_provider": "gemini", "gemini_api_key": None})()
    import os
    os.environ["DEMO_GEMINI_API_KEY"] = "demo-paid-key"
    try:
        provider = vision.get_provider(tenant)
        assert provider._api_key == "demo-paid-key"
    finally:
        del os.environ["DEMO_GEMINI_API_KEY"]


def test_get_provider_ignores_demo_key_for_other_tenants():
    tenant = type("Tenant", (), {"slug": "some-club", "vision_provider": "gemini", "gemini_api_key": "club-own-key"})()
    import os
    os.environ["DEMO_GEMINI_API_KEY"] = "demo-paid-key"
    try:
        provider = vision.get_provider(tenant)
        assert provider._api_key == "club-own-key"
    finally:
        del os.environ["DEMO_GEMINI_API_KEY"]


def test_stylize_quota_status_for_unknown_email(client, db_session):
    r = client.get("/api/cars/stylize-quota", params={"email": "never-seen@example.com"})
    assert r.status_code == 200
    body = r.json()
    assert body["used"] == 0
    assert body["remaining"] == demo_limits.STYLIZE_EMAIL_LIMIT


def test_stylize_quota_status_reflects_usage(client, db_session, monkeypatch, tmp_path):
    _make_demo(monkeypatch)
    photo_path = _seed_photo(tmp_path)
    client.post("/api/cars/stylize", json={"photo_path": photo_path, "email": "partial@example.com"})

    r = client.get("/api/cars/stylize-quota", params={"email": "Partial@Example.com"})
    assert r.status_code == 200
    body = r.json()
    assert body["used"] == 1
    assert body["remaining"] == demo_limits.STYLIZE_EMAIL_LIMIT - 1
