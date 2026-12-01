"""Regression tests for per-key rolling request budgets."""
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families
from pydantic import ValidationError

from vsem_fms.app.config import Settings, settings
from vsem_fms.app.core.api_keys import APIKeyConfig, APIScope, hash_api_key
from vsem_fms.app.core.rate_limit import SlidingWindowRateLimiter
from vsem_fms.app.server.server import Server


FILES = "/api/v1/files"
LIST = f"{FILES}/customer/project"


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


def key(id, secret, limit=None, *, enabled=True, scopes=None, folder_prefix=None):
    return APIKeyConfig(
        id=id, name=id, secret_hash=hash_api_key(secret), enabled=enabled,
        scopes=scopes if scopes is not None else {APIScope.ADMIN},
        folder_prefix=folder_prefix, rate_limit_requests_per_minute=limit,
    )


@pytest.fixture
def rate_app(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path / "storage"))
    monkeypatch.setattr(settings, "MIN_FREE_DISK_SPACE_MB", 0)
    monkeypatch.setattr(settings, "RATE_LIMIT_REQUESTS_PER_MINUTE", 2)
    monkeypatch.setattr(settings, "METRICS_ENABLED", True)
    monkeypatch.setattr(settings, "API_KEYS", [])
    app = Server().server
    clock = Clock()
    app.state.rate_limiter = SlidingWindowRateLimiter(clock)
    return app, clock


def upload(client, headers, filename="file.bin"):
    return client.post(FILES, headers=headers, data={"folder": "customer", "subfolder": "project", "overwrite": "true"}, files={"file": (filename, b"payload", "application/octet-stream")})


def test_rolling_window_and_retry_after():
    clock = Clock()
    limiter = SlidingWindowRateLimiter(clock)
    identity = (False, "client")
    assert limiter.check(identity, 2) is None
    clock.now += 10
    assert limiter.check(identity, 2) is None
    assert limiter.check(identity, 2) == 50
    clock.now = 159.9
    assert limiter.check(identity, 2) == 1
    clock.now = 160
    assert limiter.check(identity, 2) is None
    assert limiter.check(identity, 2) == 10
    clock.now = 170
    assert limiter.check(identity, 2) is None


def test_admission_is_atomic_across_threads():
    limiter = SlidingWindowRateLimiter(Clock())
    with ThreadPoolExecutor(max_workers=16) as pool:
        decisions = list(pool.map(lambda _: limiter.check((False, "client"), 7), range(100)))
    assert decisions.count(None) == 7
    assert decisions.count(60) == 93


def test_limit_reduction_calculates_actual_next_slot():
    clock = Clock()
    limiter = SlidingWindowRateLimiter(clock)
    identity = (False, "client")
    for _ in range(3):
        assert limiter.check(identity, 3) is None
        clock.now += 10
    assert limiter.check(identity, 1) == 50


def test_unlimited_does_not_allocate_state():
    limiter = SlidingWindowRateLimiter(Clock())
    assert all(limiter.check((False, str(i)), 0) is None for i in range(100))
    assert not limiter._windows


def test_http_budget_shared_across_operations(rate_app, api_key):
    app, clock = rate_app
    headers = {"X-API-Key": api_key}
    with TestClient(app) as client:
        assert upload(client, headers).status_code == 201
        assert client.get(LIST, headers=headers).status_code == 200
        rejected = client.delete(f"{LIST}/file.bin", headers=headers)
        assert rejected.status_code == 429
        assert rejected.json() == {"detail": "API key rate limit exceeded"}
        assert rejected.headers["Retry-After"] == "60"
        assert rejected.headers["Cache-Control"] == "no-store"
        assert rejected.headers["X-Request-ID"]
        clock.now += 59.1
        assert client.head(f"{LIST}/file.bin", headers=headers).headers["Retry-After"] == "1"
        clock.now = 160
        assert client.get(f"{LIST}/file.bin", headers=headers).content == b"payload"
        assert client.delete(f"{LIST}/file.bin", headers=headers).status_code == 204


def test_key_overrides_and_legacy_identity_isolation(rate_app, monkeypatch, api_key):
    app, _ = rate_app
    monkeypatch.setattr(settings, "API_KEYS", [
        key("legacy-admin", "client-one-secret", 1),
        key("client-two", "client-two-secret"),
        key("unlimited", "unlimited-secret", 0),
    ])
    with TestClient(app) as client:
        for secret, limit in [("client-one-secret", 1), ("client-two-secret", 2), (api_key, 2)]:
            headers = {"X-API-Key": secret}
            for _ in range(limit):
                assert client.get(LIST, headers=headers).status_code == 404
            assert client.get(LIST, headers=headers).status_code == 429
        for _ in range(4):
            assert client.get(LIST, headers={"X-API-Key": "unlimited-secret"}).status_code == 404


def test_invalid_credentials_do_not_allocate_budget(rate_app, monkeypatch, api_key):
    app, _ = rate_app
    monkeypatch.setattr(settings, "API_KEYS", [key("disabled", "disabled-secret", enabled=False)])
    with TestClient(app) as client:
        for headers in ({}, {"X-API-Key": "wrong"}, {"X-API-Key": "disabled-secret"}):
            assert client.get(LIST, headers=headers).status_code == 401
        assert not app.state.rate_limiter._windows
        assert client.get(LIST, headers={"X-API-Key": api_key}).status_code == 404


def test_authenticated_denials_consume_budget(rate_app, monkeypatch):
    app, _ = rate_app
    monkeypatch.setattr(settings, "API_KEYS", [key("reader", "reader-secret", scopes={APIScope.FILES_LIST}, folder_prefix="allowed")])
    headers = {"X-API-Key": "reader-secret"}
    with TestClient(app) as client:
        assert client.get(f"{LIST}/file.bin", headers=headers).status_code == 403
        assert client.get(LIST, headers=headers).status_code == 403
        assert client.get(f"{FILES}/allowed/project", headers=headers).status_code == 429


def test_health_metrics_and_docs_exempt_and_429_is_measured(rate_app, api_key):
    app, _ = rate_app
    headers = {"X-API-Key": api_key}
    with TestClient(app) as client:
        assert client.get(LIST, headers=headers).status_code == 404
        assert client.get(LIST, headers=headers).status_code == 404
        assert client.get(LIST, headers=headers).status_code == 429
        assert client.get("/api/v1/ping").status_code == 200
        assert client.get("/api/v1/health/live").status_code == 200
        assert client.get("/api/v1/health/ready").status_code == 200
        schema = client.get("/api/v1/openapi.json").json()
        response = schema["paths"]["/api/v1/files/{folder}/{subfolder}"]["get"]["responses"]["429"]
        assert "Retry-After" in response["headers"]
        assert client.get("/metrics").status_code == 401
        for _ in range(3):
            metrics = client.get("/metrics", headers=headers)
            assert metrics.status_code == 200
        samples = [sample for family in text_string_to_metric_families(metrics.text) for sample in family.samples]
        assert any(s.name == "fms_http_requests_total" and s.labels.get("status") == "429" and s.value == 1 for s in samples)


def test_default_off_and_independent_application_budgets(rate_app, monkeypatch, api_key):
    app, _ = rate_app
    headers = {"X-API-Key": api_key}
    monkeypatch.setattr(settings, "RATE_LIMIT_REQUESTS_PER_MINUTE", 0)
    with TestClient(app) as client:
        for _ in range(4):
            assert client.get(LIST, headers=headers).status_code == 404
        monkeypatch.setattr(settings, "RATE_LIMIT_REQUESTS_PER_MINUTE", 1)
        assert client.get(LIST, headers=headers).status_code == 404
        assert client.get(LIST, headers=headers).status_code == 429
        with TestClient(Server().server) as other:
            assert other.get(LIST, headers=headers).status_code == 404


@pytest.mark.parametrize("value", [-1, 100_001])
def test_rate_limit_config_validation(value, api_key):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, API_KEY=api_key, RATE_LIMIT_REQUESTS_PER_MINUTE=value)
    with pytest.raises(ValidationError):
        key("client", "secret", value)
