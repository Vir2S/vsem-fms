"""Health probes must distinguish process liveness from storage availability."""
import asyncio
from threading import Event
from time import monotonic
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from anyio import to_thread
from botocore.exceptions import ClientError, EndpointConnectionError
from fastapi.testclient import TestClient
from pydantic import ValidationError

from vsem_fms.app.config import Settings, settings
from vsem_fms.app.core.readiness import StorageReadiness
from vsem_fms.app.server.server import Server
from vsem_fms.app.storage import dependencies, local
from vsem_fms.app.storage.s3 import S3StorageBackend


LIVE = "/api/v1/health/live"
READY = "/api/v1/health/ready"


@pytest.fixture
def local_app(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path / "new-storage"))
    monkeypatch.setattr(settings, "MIN_FREE_DISK_SPACE_MB", 0)
    return Server().server


def test_local_health_public_and_non_persistent(local_app):
    directory = Path(settings.STORAGE_PATH)
    with TestClient(local_app) as client:
        assert client.get("/api/v1/ping").json() == {"ping": "pong"}
        assert client.get(LIVE).json() == {"status": "alive"}
        assert not directory.exists()
        response = client.get(READY)
        assert response.status_code == 200
        assert response.json() == {"status": "ready"}
        assert response.headers["cache-control"] == "no-store"
        assert client.get(LIVE).headers["cache-control"] == "no-store"
        assert list(directory.iterdir()) == []
        existing = directory / "existing.txt"
        existing.write_bytes(b"unchanged")
        assert client.get(READY).status_code == 200
        assert list(directory.iterdir()) == [existing]
        assert existing.read_bytes() == b"unchanged"
        assert "503" in client.get("/api/v1/openapi.json").json()["paths"][READY]["get"]["responses"]


def test_local_invalid_root_recovers_without_restart(local_app):
    directory = Path(settings.STORAGE_PATH)
    directory.write_bytes(b"not a directory")
    with TestClient(local_app) as client:
        assert client.get(LIVE).status_code == 200
        response = client.get(READY)
        assert response.status_code == 503
        assert response.json() == {"status": "not_ready"}
        assert response.headers["cache-control"] == "no-store"
        assert str(directory) not in response.text
        directory.unlink()
        assert client.get(READY).status_code == 200


def test_local_readiness_rejects_low_space(local_app, monkeypatch):
    monkeypatch.setattr(settings, "MIN_FREE_DISK_SPACE_MB", 10)
    monkeypatch.setattr(local.shutil, "disk_usage", lambda _: SimpleNamespace(free=10 * 1024 * 1024))
    with TestClient(local_app) as client:
        assert client.get(READY).status_code == 503
        assert client.get(LIVE).status_code == 200
        assert list(Path(settings.STORAGE_PATH).iterdir()) == []


def test_local_readiness_rejects_write_failure(local_app, monkeypatch):
    def deny_write(*args, **kwargs):
        raise PermissionError("private-storage-path")

    monkeypatch.setattr(local.tempfile, "TemporaryFile", deny_write)
    with TestClient(local_app) as client:
        response = client.get(READY)
        assert response.status_code == 503
        assert "private-storage-path" not in response.text
        assert client.get(LIVE).status_code == 200


@pytest.mark.parametrize("failure", [
    ClientError({"Error": {"Code": "AccessDenied", "Message": "private-bucket-secret"}}, "ListObjectsV2"),
    ClientError({"Error": {"Code": "NoSuchBucket", "Message": "private-bucket-secret"}}, "ListObjectsV2"),
    EndpointConnectionError(endpoint_url="https://private-bucket-secret.invalid"),
])
def test_s3_readiness_uses_shared_client_and_recovers(monkeypatch, failure):
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "s3")
    monkeypatch.setattr(settings, "S3_BUCKET", "private-bucket-secret")
    monkeypatch.setattr(settings, "S3_PREFIX", "/private-prefix/")
    sdk = Mock()
    sdk.list_objects_v2.side_effect = [failure, {"KeyCount": 0}]
    build = Mock(return_value=sdk)
    monkeypatch.setattr(S3StorageBackend, "_build_client", staticmethod(build))
    app = Server().server
    with TestClient(app) as client:
        assert client.get(LIVE).status_code == 200
        sdk.list_objects_v2.assert_not_called()
        response = client.get(READY)
        assert response.status_code == 503
        assert response.json() == {"status": "not_ready"}
        assert "private-bucket-secret" not in response.text
        assert client.get(LIVE).status_code == 200
        assert client.get(READY).status_code == 200
        assert sdk.list_objects_v2.call_count == 2
        sdk.list_objects_v2.assert_called_with(Bucket="private-bucket-secret", Prefix="private-prefix/", MaxKeys=1)
        sdk.put_object.assert_not_called()
        sdk.delete_object.assert_not_called()
        sdk.close.assert_not_called()
    build.assert_called_once()
    sdk.close.assert_called_once()


def test_s3_without_lifespan_is_not_ready(monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "s3")
    app = Server().server
    client = TestClient(app)
    try:
        assert client.get(LIVE).status_code == 200
        assert client.get(READY).status_code == 503
    finally:
        client.close()


@pytest.mark.anyio
async def test_concurrent_readiness_shares_one_check_and_does_not_cache():
    started, release = asyncio.Event(), asyncio.Event()

    async def probe():
        started.set()
        await release.wait()

    backend = SimpleNamespace(check_ready=AsyncMock(side_effect=probe))
    readiness = StorageReadiness()
    first = asyncio.create_task(readiness.check(lambda: backend, 1))
    await asyncio.wait_for(started.wait(), 1)
    second = asyncio.create_task(readiness.check(lambda: backend, 1))
    await asyncio.sleep(0)
    release.set()
    assert await asyncio.gather(first, second) == [True, True]
    backend.check_ready.assert_awaited_once()
    assert await readiness.check(lambda: backend, 1)
    assert backend.check_ready.await_count == 2
    await readiness.drain()


@pytest.mark.anyio
async def test_timeout_does_not_cancel_or_duplicate_underlying_probe():
    release = asyncio.Event()
    backend = SimpleNamespace(check_ready=AsyncMock(side_effect=release.wait))
    readiness = StorageReadiness()
    assert not await readiness.check(lambda: backend, 0.01)
    assert not await readiness.check(lambda: backend, 0.01)
    backend.check_ready.assert_awaited_once()
    drain = asyncio.create_task(readiness.drain())
    await asyncio.sleep(0)
    assert not drain.done()
    release.set()
    await asyncio.wait_for(drain, 1)
    assert await readiness.check(lambda: backend, 1)
    assert backend.check_ready.await_count == 2
    await readiness.drain()


@pytest.mark.anyio
async def test_cancelled_request_does_not_cancel_shared_probe():
    started, release = asyncio.Event(), asyncio.Event()

    async def probe():
        started.set()
        await release.wait()

    backend = SimpleNamespace(check_ready=AsyncMock(side_effect=probe))
    readiness = StorageReadiness()
    first = asyncio.create_task(readiness.check(lambda: backend, 1))
    await asyncio.wait_for(started.wait(), 1)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.create_task(readiness.check(lambda: backend, 1))
    await asyncio.sleep(0)
    release.set()
    assert await second
    backend.check_ready.assert_awaited_once()
    await readiness.drain()


@pytest.mark.anyio
async def test_lifespan_drains_probe_before_closing_backend(monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    events = []

    async def probe():
        started.set()
        await release.wait()
        events.append("probe completed")

    async def close():
        events.append("closed")

    backend = SimpleNamespace(check_ready=probe, aclose=close)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "s3")
    monkeypatch.setattr(dependencies, "create_storage_backend", lambda: backend)
    app = Server().server
    lifespan = dependencies.storage_lifespan(app)
    await lifespan.__aenter__()
    assert not await app.state.storage_readiness.check(lambda: backend, 0.01)
    await asyncio.wait_for(started.wait(), 1)
    shutdown = asyncio.create_task(lifespan.__aexit__(None, None, None))
    await asyncio.sleep(0)
    assert events == []
    release.set()
    await asyncio.wait_for(shutdown, 1)
    assert events == ["probe completed", "closed"]
    assert not hasattr(app.state, "storage_backend")


def test_http_readiness_deadline_keeps_liveness_responsive(local_app, monkeypatch):
    monkeypatch.setattr(settings, "READINESS_TIMEOUT_SECONDS", 0.1)
    release = Event()
    calls = Mock()

    async def slow_probe(self):
        calls()
        await to_thread.run_sync(release.wait, 5)

    monkeypatch.setattr(local.LocalStorageBackend, "check_ready", slow_probe)
    with TestClient(local_app) as client:
        try:
            started = monotonic()
            assert client.get(READY).status_code == 503
            assert monotonic() - started < 3
            assert client.get(LIVE).status_code == 200
            assert client.get(READY).status_code == 503
            calls.assert_called_once()
        finally:
            release.set()


def test_readiness_timeout_configuration(monkeypatch):
    monkeypatch.delenv("READINESS_TIMEOUT_SECONDS", raising=False)
    assert Settings(_env_file=None).READINESS_TIMEOUT_SECONDS == 3.0
    monkeypatch.setenv("READINESS_TIMEOUT_SECONDS", "0.5")
    assert Settings(_env_file=None).READINESS_TIMEOUT_SECONDS == 0.5
    for invalid in ("0", "31", "nan", "inf"):
        monkeypatch.setenv("READINESS_TIMEOUT_SECONDS", invalid)
        with pytest.raises(ValidationError, match="READINESS_TIMEOUT_SECONDS"):
            Settings(_env_file=None)
