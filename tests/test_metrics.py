"""Regression coverage for opt-in, low-cardinality HTTP metrics."""
import asyncio

import pytest
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from vsem_fms.app.config import settings
from vsem_fms.app.core.api_keys import APIKeyConfig, APIScope, hash_api_key
from vsem_fms.app.core.metrics import HTTPMetrics
from vsem_fms.app.exceptions.file_exceptions import StorageUnavailableError
from vsem_fms.app.middlewares.metrics_middleware import MetricsMiddleware
from vsem_fms.app.server.server import Server
from vsem_fms.app.storage.local import LocalStorageBackend


@pytest.fixture
def metrics_app(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "METRICS_ENABLED", True)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path / "storage"))
    monkeypatch.setattr(settings, "MIN_FREE_DISK_SPACE_MB", 0)
    return Server().server


def sample(text, name, **labels):
    for family in text_string_to_metric_families(text):
        for metric in family.samples:
            if metric.name == name and metric.labels == labels:
                return metric.value
    raise AssertionError(f"Missing sample {name} {labels}")


def test_metrics_disabled_by_default(monkeypatch):
    monkeypatch.setattr(settings, "METRICS_ENABLED", False)
    app = Server().server
    with TestClient(app) as client:
        assert client.get("/metrics").status_code == 404
    assert not hasattr(app.state, "http_metrics")


def test_metrics_requires_admin_and_excludes_scrapes(metrics_app, monkeypatch, api_key):
    secret = "file-reader-test-secret-0123"
    monkeypatch.setattr(settings, "API_KEYS", [APIKeyConfig(
        id="reader", name="Reader", secret_hash=hash_api_key(secret), scopes={APIScope.FILES_READ},
    )])
    with TestClient(metrics_app) as client:
        assert client.get("/metrics").status_code == 401
        assert client.get("/metrics", headers={"X-API-Key": secret}).status_code == 403
        result = client.get("/metrics", headers={"X-API-Key": api_key})
        assert result.status_code == 200
        assert result.headers["content-type"].startswith("text/plain")
        assert result.headers["cache-control"] == "no-store"
        assert not any(s.name == "fms_http_requests_total" for f in text_string_to_metric_families(result.text) for s in f.samples)
        assert sample(result.text, "fms_http_requests_in_progress") == 0
        assert "/metrics" not in client.get("/api/v1/openapi.json").json()["paths"]


def test_http_metrics_use_templates_and_count_bodies(metrics_app, api_key):
    headers = {"X-API-Key": api_key}
    payload = b"\x00binary payload\xff"
    with TestClient(metrics_app) as client:
        upload = client.post("/api/v1/files", headers=headers, data={"folder": "private-customer", "subfolder": "private-project", "overwrite": "true"}, files={"file": ("secret.bin", payload, "application/octet-stream")})
        assert upload.status_code == 201, upload.text
        download = client.get("/api/v1/files/private-customer/private-project/secret.bin", headers=headers)
        assert download.status_code == 200
        assert download.content == payload
        missing = client.get("/api/v1/files/private-customer/private-project/missing.bin", headers=headers)
        assert missing.status_code == 404
        assert client.get("/random-secret-path?api_key=never-a-label").status_code == 404
        assert client.get("/another-secret-path").status_code == 404
        assert client.request("UNUSUAL", "/random-secret-path").status_code == 404
        exposition = client.get("/metrics", headers=headers).text
    route = "/api/v1/files/{folder}/{subfolder}/{filename}"
    assert sample(exposition, "fms_http_requests_total", method="GET", route=route, status="200", outcome="completed") == 1
    assert sample(exposition, "fms_http_requests_total", method="GET", route=route, status="404", outcome="completed") == 1
    assert sample(exposition, "fms_http_request_duration_seconds_count", method="GET", route=route) == 2
    assert sample(exposition, "fms_http_request_body_bytes_total", method="POST", route="/api/v1/files") >= len(payload)
    assert sample(exposition, "fms_http_response_body_bytes_total", method="GET", route=route) == len(payload) + len(missing.content)
    assert sample(exposition, "fms_http_requests_total", method="GET", route="__unmatched__", status="404", outcome="completed") == 2
    assert sample(exposition, "fms_http_requests_total", method="OTHER", route="__unmatched__", status="404", outcome="completed") == 1
    for sensitive in ("private-customer", "private-project", "secret.bin", "missing.bin", "random-secret-path", "never-a-label", api_key, "UNUSUAL"):
        assert sensitive not in exposition


def test_registry_isolated_per_application(metrics_app, api_key):
    other_app = Server().server
    with TestClient(metrics_app) as first, TestClient(other_app) as second:
        assert first.get("/api/v1/ping").status_code == 200
        first_text = first.get("/metrics", headers={"X-API-Key": api_key}).text
        other_text = second.get("/metrics", headers={"X-API-Key": api_key}).text
    assert sample(first_text, "fms_http_requests_total", method="GET", route="/api/v1/ping", status="200", outcome="completed") == 1
    assert 'route="/api/v1/ping"' not in other_text


@pytest.mark.anyio
@pytest.mark.parametrize("abort", [False, True])
async def test_stream_lifetime_and_partial_bytes(abort):
    metrics = HTTPMetrics()
    events = []

    async def receive():
        return {"type": "http.request", "body": b"abc", "more_body": False}

    async def send(message):
        events.append(message)

    async def app(scope, receive, send):
        assert metrics.registry.get_sample_value("fms_http_requests_in_progress") == 1
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"chunk", "more_body": True})
        assert metrics.registry.get_sample_value("fms_http_requests_in_progress") == 1
        assert metrics.registry.get_sample_value("fms_http_requests_total", {"method": "GET", "route": "__unmatched__", "status": "200", "outcome": "completed"}) is None
        if abort:
            raise OSError("stream interrupted")
        await send({"type": "http.response.body", "body": b"end"})

    middleware = MetricsMiddleware(app, metrics)
    scope = {"type": "http", "method": "GET", "path": "/test"}
    if abort:
        with pytest.raises(OSError):
            await middleware(scope, receive, send)
    else:
        await middleware(scope, receive, send)
    labels = {"method": "GET", "route": "__unmatched__"}
    assert metrics.registry.get_sample_value("fms_http_requests_in_progress") == 0
    assert metrics.registry.get_sample_value("fms_http_requests_total", {**labels, "status": "200", "outcome": "aborted" if abort else "completed"}) == 1
    assert metrics.registry.get_sample_value("fms_http_request_duration_seconds_count", labels) == 1
    assert metrics.registry.get_sample_value("fms_http_request_body_bytes_total", labels) == 3
    assert metrics.registry.get_sample_value("fms_http_response_body_bytes_total", labels) == (5 if abort else 8)


@pytest.mark.anyio
async def test_unhandled_exception_before_headers():
    metrics = HTTPMetrics()

    async def app(scope, receive, send):
        raise RuntimeError("internal error")

    async def unused(*args):
        raise AssertionError("Unexpected ASGI call")

    with pytest.raises(RuntimeError):
        await MetricsMiddleware(app, metrics)({"type": "http", "method": "GET", "path": "/failure"}, unused, unused)
    assert metrics.registry.get_sample_value("fms_http_requests_total", {"method": "GET", "route": "__unmatched__", "status": "500", "outcome": "aborted"}) == 1
    assert metrics.registry.get_sample_value("fms_http_requests_in_progress") == 0


def test_storage_error_and_auth_failure_are_counted(metrics_app, monkeypatch, api_key):
    async def unavailable(*args, **kwargs):
        raise StorageUnavailableError()

    monkeypatch.setattr(LocalStorageBackend, "get_download", unavailable)
    path = "/api/v1/files/customer/project/file.bin"
    with TestClient(metrics_app) as client:
        assert client.get(path).status_code == 401
        headers = {"X-API-Key": api_key}
        assert client.get(path, headers=headers).status_code == 503
        exposition = client.get("/metrics", headers=headers).text
    labels = {"method": "GET", "route": "/api/v1/files/{folder}/{subfolder}/{filename}", "outcome": "completed"}
    assert sample(exposition, "fms_http_requests_total", **labels, status="401") == 1
    assert sample(exposition, "fms_http_requests_total", **labels, status="503") == 1


@pytest.mark.anyio
async def test_cancellation_before_headers_releases_gauge():
    metrics = HTTPMetrics()

    async def app(scope, receive, send):
        raise asyncio.CancelledError()

    async def unused(*args):
        raise AssertionError("Unexpected ASGI call")

    with pytest.raises(asyncio.CancelledError):
        await MetricsMiddleware(app, metrics)({"type": "http", "method": "GET", "path": "/cancel"}, unused, unused)
    assert metrics.registry.get_sample_value("fms_http_requests_total", {"method": "GET", "route": "__unmatched__", "status": "0", "outcome": "aborted"}) == 1
    assert metrics.registry.get_sample_value("fms_http_requests_in_progress") == 0
