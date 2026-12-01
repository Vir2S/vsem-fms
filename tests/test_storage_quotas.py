"""Folder quota accounting and API admission regression tests."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from test_s3_storage import FakeS3Client
from vsem_fms.app.config import Settings, settings
from vsem_fms.app.core.api_keys import APIKeyConfig, APIScope, hash_api_key
from vsem_fms.app.core.quotas import StorageQuotas
from vsem_fms.app.exceptions.file_exceptions import StorageBackendError, StorageUnavailableError
from vsem_fms.app.server.server import Server
from vsem_fms.app.storage import s3
from vsem_fms.app.storage.local import LocalStorageBackend


@pytest.fixture(params=["local", "s3"])
def quota_client(request, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "STORAGE_BACKEND", request.param)
    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path / "storage"))
    monkeypatch.setattr(settings, "MIN_FREE_DISK_SPACE_MB", 0)
    monkeypatch.setattr(settings, "MAX_FILE_SIZE_MB", 1)
    monkeypatch.setattr(settings, "STORAGE_FOLDER_QUOTAS_BYTES", {"customer": 10, "empty": 0})
    monkeypatch.setattr(settings, "RATE_LIMIT_REQUESTS_PER_MINUTE", 0)
    monkeypatch.setattr(settings, "API_KEYS", [])
    if request.param == "s3":
        monkeypatch.setattr(settings, "S3_BUCKET", "test")
        fake = FakeS3Client()
        monkeypatch.setattr(s3.S3StorageBackend, "_build_client", staticmethod(lambda: fake))
        fake.close = lambda: None
    app = Server().server
    with TestClient(app) as client:
        client.headers.update({"X-API-Key": settings.API_KEY})
        yield client
    assert not app.state.storage_quotas._locks


def upload(client, name, content, *, folder="customer", subfolder="one", overwrite=True, headers=None):
    return client.post("/api/v1/files", headers=headers,
        data={"folder": folder, "subfolder": subfolder, "overwrite": str(overwrite).lower()},
        files={"file": (name, content, "application/octet-stream")})


def usage(client, folder="customer"):
    response = client.get(f"/api/v1/quotas/{folder}")
    assert response.status_code == 200, response.text
    return response.json()


def test_quota_across_subfolders_and_overwrite(quota_client):
    c = quota_client
    assert usage(c) == {"folder": "customer", "used_bytes": 0, "limit_bytes": 10, "remaining_bytes": 10}
    assert upload(c, "a.bin", b"123456").status_code == 201
    assert upload(c, "b.bin", b"1234", subfolder="two").status_code == 201
    rejected = upload(c, "a.bin", b"1234567")
    assert rejected.status_code == 507
    assert rejected.json() == {"detail": "Storage folder quota exceeded."}
    assert c.get("/api/v1/files/customer/one/a.bin").content == b"123456"
    assert upload(c, "a.bin", b"123456", overwrite=False).status_code == 409
    assert upload(c, "a.bin", b"12").status_code == 201
    assert usage(c)["remaining_bytes"] == 4
    assert c.delete("/api/v1/files/customer/two/b.bin").status_code == 204
    assert upload(c, "new.bin", b"12345678").status_code == 201
    assert usage(c)["used_bytes"] == 10


def test_unlimited_and_zero_quota(quota_client):
    c = quota_client
    assert upload(c, "file.bin", b"12345678901", folder="other").status_code == 201
    assert usage(c, "other") == {"folder": "other", "used_bytes": 11, "limit_bytes": None, "remaining_bytes": None}
    assert upload(c, "zero.bin", b"", folder="empty").status_code == 201
    assert upload(c, "zero.bin", b"", folder="empty", overwrite=False).status_code == 409
    assert upload(c, "nonzero.bin", b"1", folder="empty").status_code == 507
    assert usage(c, "empty")["used_bytes"] == 0


def test_concurrent_uploads_share_one_folder_budget(quota_client):
    c = quota_client
    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(lambda i: upload(c, f"{i}.bin", b"1234", subfolder=str(i)).status_code, range(8)))
    assert statuses.count(201) == 2
    assert statuses.count(507) == 6
    assert usage(c)["used_bytes"] == 8


def test_keys_share_quota_and_usage_is_authorized(quota_client, monkeypatch):
    c = quota_client
    def key(id, prefix, scopes):
        return APIKeyConfig(id=id, name=id, secret_hash=hash_api_key(id), folder_prefix=prefix, scopes=scopes)
    monkeypatch.setattr(settings, "API_KEYS", [
        key("writer-a", "customer", {APIScope.FILES_WRITE}),
        key("writer-b", "customer", {APIScope.FILES_WRITE}),
        key("sub-admin", "customer/one", {APIScope.ADMIN}),
        key("folder-admin", "customer", {APIScope.ADMIN}),
    ])
    assert upload(c, "a.bin", b"123456", headers={"X-API-Key": "writer-a"}).status_code == 201
    assert upload(c, "b.bin", b"12345", headers={"X-API-Key": "writer-b"}).status_code == 507
    for id in ("writer-a", "sub-admin"):
        assert c.get("/api/v1/quotas/customer", headers={"X-API-Key": id}).status_code == 403
    assert c.get("/api/v1/quotas/customer", headers={"X-API-Key": "folder-admin"}).status_code == 200
    assert c.get("/api/v1/quotas/other", headers={"X-API-Key": "folder-admin"}).status_code == 403
    assert c.get("/api/v1/quotas/customer", headers={"X-API-Key": "wrong"}).status_code == 401


def test_size_limit_and_failed_scan_do_not_consume_quota(quota_client, monkeypatch):
    c = quota_client
    assert upload(c, "too-big.bin", b"x" * (1024 * 1024 + 1)).status_code == 400
    backend = LocalStorageBackend if settings.STORAGE_BACKEND == "local" else s3.S3StorageBackend
    async def fail(*args, **kwargs):
        raise StorageUnavailableError()
    with monkeypatch.context() as patch:
        patch.setattr(backend, "get_folder_usage", fail)
        assert upload(c, "file.bin", b"123").status_code == 503
    assert usage(c)["used_bytes"] == 0
    assert upload(c, "file.bin", b"1234567890").status_code == 201


@pytest.mark.anyio
async def test_local_legacy_replacement_accounted(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path))
    backend = LocalStorageBackend()
    current, legacy = backend._file_candidates("customer", "one", "file.bin")
    path = Path(str(legacy))
    path.parent.mkdir(parents=True)
    path.write_bytes(b"1234")
    result = await backend.get_folder_usage("customer", target=("one", "file.bin"))
    assert (result.used_bytes, result.replaced_bytes, result.target_exists) == (4, 4, True)
    Path(str(current)).write_bytes(b"123")
    result = await backend.get_folder_usage("customer", target=("one", "file.bin"))
    assert (result.used_bytes, result.replaced_bytes) == (7, 7)


@pytest.mark.anyio
async def test_s3_usage_multiple_pages_and_prefix_isolation(monkeypatch):
    fake = FakeS3Client()
    backend = s3.S3StorageBackend(fake)
    for i in range(1002):
        fake.put_object(Bucket="test", Key=backend._object_key("customer", "one", f"{i:04}.bin"), Body=b"xx", ContentType="application/octet-stream")
    fake.put_object(Bucket="test", Key=backend._object_key("other", "one", "file.bin"), Body=b"zzz", ContentType="application/octet-stream")
    result = await backend.get_folder_usage("customer", target=("one", "1001.bin"))
    assert (result.used_bytes, result.replaced_bytes, result.target_exists) == (2004, 2, True)
    assert len(fake.list_calls) == 2
    assert fake.list_calls[1]["StartAfter"].endswith("0999.bin")


@pytest.mark.anyio
async def test_s3_truncated_listing_fails_closed():
    fake = FakeS3Client()
    fake.list_objects_v2 = lambda **kwargs: {"IsTruncated": True, "Contents": []}
    with pytest.raises(StorageBackendError):
        await s3.S3StorageBackend(fake).get_folder_usage("customer")


@pytest.mark.anyio
async def test_cancelled_lock_waiter_does_not_leak():
    quotas = StorageQuotas()
    async def wait():
        async with quotas.guard("customer"):
            pytest.fail("Cancelled waiter acquired the lock")
    async with quotas.guard("customer"):
        task = asyncio.create_task(wait())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not quotas._locks
    async with quotas.guard("customer"):
        assert quotas._locks
    assert not quotas._locks


@pytest.mark.parametrize("mapping", [{"customer": -1}, {"customer": True}, {"customer": "10"}, {"a/b": 10}, {"..": 1}, {" ": 1}])
def test_invalid_quota_configuration(mapping):
    with pytest.raises(ValidationError):
        Settings(API_KEY="test-api-key-0123456789", STORAGE_FOLDER_QUOTAS_BYTES=mapping, _env_file=None)


def test_failed_write_releases_admission_lock(quota_client, monkeypatch):
    c = quota_client
    backend = LocalStorageBackend if settings.STORAGE_BACKEND == "local" else s3.S3StorageBackend
    async def fail(*args, **kwargs):
        raise StorageUnavailableError()
    with monkeypatch.context() as patch:
        patch.setattr(backend, "save_file", fail)
        assert upload(c, "file.bin", b"1234567890").status_code == 503
    assert usage(c)["used_bytes"] == 0
    assert upload(c, "file.bin", b"1234567890").status_code == 201


@pytest.mark.anyio
async def test_s3_quota_pagination_survives_removal_of_earlier_keys():
    fake = FakeS3Client()
    backend = s3.S3StorageBackend(fake)
    for i in range(1002):
        fake.put_object(Bucket="test", Key=backend._object_key("customer", "one", f"{i:04}.bin"), Body=b"x", ContentType="application/octet-stream")
    original = fake.list_objects_v2
    def list_then_delete(**kwargs):
        result = original(**kwargs)
        if "StartAfter" not in kwargs:
            fake.delete_object(Bucket="test", Key=backend._object_key("customer", "one", "0000.bin"))
        return result
    fake.list_objects_v2 = list_then_delete
    result = await backend.get_folder_usage("customer")
    # May count a deleted file conservatively, but cannot skip surviving objects.
    assert result.used_bytes == 1002
