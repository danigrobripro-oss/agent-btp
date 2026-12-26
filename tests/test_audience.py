"""Tests for POST /api/audience on the real agent-btp Flask app."""
import json
import os
import time
from pathlib import Path

os.environ.setdefault("FLASK_ENV", "development")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("RATELIMIT_STORAGE_URI", "memory://")

import agent as backend  # noqa: E402
import audience_routes  # noqa: E402


def _client():
    backend.app.config["TESTING"] = True
    backend.limiter.reset()
    with audience_routes._audience_lock:
        audience_routes._audience_counters.clear()
        audience_routes._audience_window_started = time.time()
    return backend.app.test_client()


def _post_json(client, payload, headers=None):
    return client.post(
        "/api/audience",
        data=json.dumps(payload),
        content_type="application/json",
        headers=headers or {},
    )


def test_audience_accepts_valid_batch_and_aggregates_anonymously():
    client = _client()
    now = time.time()
    resp = _post_json(
        client,
        {
            "ts": now,
            "events": [
                {"t": "pageview", "p": "/index.html", "ts": now},
                {"t": "event", "en": "click_cta", "ts": now},
                {"t": "session", "p": "/tarifs.html", "d": 1200, "ts": now},
            ],
        },
    )
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True, "received": 3}
    counters = audience_routes.get_audience_counters_snapshot()
    assert counters == {"pageview": 1, "click_cta": 1, "session": 1}
    assert all(isinstance(v, int) for v in counters.values())


def test_audience_rejects_personal_unexpected_and_invalid_events():
    client = _client()
    now = time.time()
    invalid_events = [
        {"t": "pageview", "p": "/index.html", "r": "https://example.test", "ts": now},
        {"t": "pageview", "p": "/index.html", "ua": "Mozilla/5.0", "ts": now},
        {"t": "event", "en": "click_cta", "email": "alice@example.test", "ts": now},
        {"t": "event", "en": "click_cta", "p": "/tarifs.html", "ts": now},
        {"t": "pageview", "p": "/index.html?token=secret", "ts": now},
        {"t": "pageview", "p": "/index.html#fragment", "ts": now},
        {"t": "pageview", "p": "https://example.test/index.html", "ts": now},
        {"t": "event", "en": "unknown_event", "ts": now},
        {"t": "pageview", "p": "/index.html", "consent": True, "ts": now},
        {"t": "pageview", "ts": True},
        {"t": "session", "d": -1, "ts": now},
        {"t": "session", "d": 86400001, "ts": now},
    ]
    for event in invalid_events:
        resp = _post_json(client, {"ts": now, "events": [event]})
        assert resp.status_code == 400, event
    assert audience_routes.get_audience_counters_snapshot() == {}


def test_audience_rejects_duplicate_keys_non_finite_and_top_level_consent():
    client = _client()
    assert _post_json(client, {"ts": time.time(), "events": [], "consent": True}).status_code == 400
    for raw in (
        '{"ts": 1, "ts": 2, "events": []}',
        '{"ts": 1, "events": [{"t": "pageview", "t": "event", "ts": 1}]}',
        '{"ts": NaN, "events": []}',
        '{"ts": Infinity, "events": []}',
        '{not-json',
    ):
        resp = client.post("/api/audience", data=raw, content_type="application/json")
        assert resp.status_code == 400, raw


def test_audience_batch_rejection_is_atomic():
    client = _client()
    now = time.time()
    assert _post_json(client, {"ts": now, "events": [{"t": "pageview", "ts": now}]}).status_code == 200
    mixed = _post_json(
        client,
        {
            "ts": now,
            "events": [
                {"t": "pageview", "p": "/index.html", "ts": now},
                {"t": "event", "en": "click_cta", "extra": "interdit", "ts": now},
            ],
        },
    )
    assert mixed.status_code == 400
    assert audience_routes.get_audience_counters_snapshot() == {"pageview": 1}


def test_audience_content_type_body_size_and_batch_limits():
    client = _client()
    now = time.time()
    assert client.post("/api/audience", data="{}", content_type="text/plain").status_code == 415
    assert (
        client.post(
            "/api/audience",
            data=b" " * (audience_routes.AUDIENCE_MAX_BODY_BYTES + 1),
            content_type="application/json",
        ).status_code
        == 413
    )
    exact_max = [{"t": "pageview", "ts": now} for _ in range(audience_routes.AUDIENCE_MAX_EVENTS)]
    assert _post_json(client, {"ts": now, "events": exact_max}).status_code == 200
    too_many = [{"t": "pageview", "ts": now} for _ in range(audience_routes.AUDIENCE_MAX_EVENTS + 1)]
    assert _post_json(client, {"ts": now, "events": too_many}).status_code == 400


def test_audience_rate_limit_ignores_spoofed_proxy_headers():
    client = _client()
    now = time.time()
    for i in range(30):
        resp = _post_json(
            client,
            {"ts": now, "events": []},
            headers={
                "X-Forwarded-For": f"198.51.100.{i + 1}",
                "X-Real-IP": f"192.0.2.{i + 1}",
            },
        )
        assert resp.status_code == 200, f"request {i + 1} failed with {resp.status_code}"
    blocked = _post_json(
        client,
        {"ts": now, "events": []},
        headers={"X-Forwarded-For": "203.0.113.250", "X-Real-IP": "192.0.2.250"},
    )
    assert blocked.status_code == 429


def test_audience_counters_expire():
    client = _client()
    now = time.time()
    assert _post_json(client, {"ts": now, "events": [{"t": "pageview", "ts": now}]}).status_code == 200
    with audience_routes._audience_lock:
        audience_routes._audience_window_started = now - (audience_routes.AUDIENCE_RETENTION_SECONDS + 1)
    assert audience_routes.get_audience_counters_snapshot() == {}


def test_audience_cors_allows_real_frontend_origins_only():
    client = _client()
    for origin in ("https://batiswift.com", "https://www.batiswift.com", "https://batiswift.onrender.com"):
        preflight = client.options(
            "/api/audience",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type",
            },
        )
        assert preflight.status_code in (200, 204)
        assert preflight.headers.get("Access-Control-Allow-Origin") == origin

        post_resp = _post_json(client, {"ts": time.time(), "events": []}, headers={"Origin": origin})
        assert post_resp.status_code == 200
        assert post_resp.headers.get("Access-Control-Allow-Origin") == origin
        assert post_resp.headers.get("Vary") == "Origin"

    unknown = _post_json(
        client,
        {"ts": time.time(), "events": []},
        headers={"Origin": "https://evil.example.test"},
    )
    assert unknown.headers.get("Access-Control-Allow-Origin") is None
