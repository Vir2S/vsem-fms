"""Copy API contracts for local and remote storage."""
import errno
import hashlib
import io
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from botocore.exceptions import ReadTimeoutError

from test_storage_quotas import quota_client, upload
from vsem_fms.app.config import settings
from vsem_fms.app.core.api_keys import APIKeyConfig, APIScope, hash_api_key
from vsem_fms.app.storage import copy as copy_storage
from vsem_fms.app.storage.local import LocalStorageBackend


COPY_URL = "/api/v1/files/copy"


def location(folder="other", subfolder="one", filename="a.bin"):
    return {"folder": folder, "subfolder": subfolder, "filename": filename}


def copy(client, source=None, destination=None, *, overwrite=False, headers=None):
    return client.post(COPY_URL, json={
        "source": source or location(),
        "destination": destination or location("other", "two", "b.bin"),
        "overwrite": overwrite,
    }, headers=headers)


def test_copy_roundtrip(quota_client):
    c = quota_client
    data = b"\x00\xff\x01"
    assert upload(c, "a.bin", data, folder="other").status_code == 201
    response = copy(c)
    assert response.status_code == 201, response.text
    assert response.json() == {"message": "File copied successfully.", "path": "other/two/b.bin"}
    for path in ("other/one/a.bin", "other/two/b.bin"):
        assert c.get(f"/api/v1/files/{path}").content == data
        metadata = c.get(f"/api/v1/files/{path}/metadata").json()
        assert metadata["sha256"] == hashlib.sha256(data).hexdigest()
        assert metadata["size"] == len(data)


def test_copy_conflict_and_explicit_overwrite(quota_client):
    c = quota_client
    assert upload(c, "a.bin", b"new", folder="other").status_code == 201
    assert upload(c, "b.bin", b"old", folder="other", subfolder="two").status_code == 201
    body = {"source": location(), "destination": location("other", "two", "b.bin")}
    assert c.post(COPY_URL, json=body).status_code == 409
    assert c.get("/api/v1/files/other/two/b.bin").content == b"old"
    assert copy(c, overwrite=True).status_code == 201
    assert c.get("/api/v1/files/other/two/b.bin").content == b"new"
    assert c.get("/api/v1/files/other/one/a.bin").content == b"new"


def test_missing_source_preserves_destination(quota_client):
    c = quota_client
    assert upload(c, "b.bin", b"old", folder="other", subfolder="two").status_code == 201
    assert copy(c, overwrite=True).status_code == 404
    assert c.get("/api/v1/files/other/two/b.bin").content == b"old"


@pytest.mark.parametrize("invalid", ["../bad", "..", " ", "a/b", "a\\b", ".upload-internal"])
def test_invalid_locations(client, invalid):
    assert copy(client, destination=location(filename=invalid)).status_code == 422


def test_identical_location_rejected(client):
    assert copy(client, destination=location()).status_code == 422


def test_copy_scope_and_both_folder_checks(quota_client, monkeypatch):
    c = quota_client
    assert upload(c, "a.bin", b"abc", folder="other").status_code == 201
    def key(name, scopes, prefix=None):
        return APIKeyConfig(id=name, name=name, secret_hash=hash_api_key(name),
                            scopes=scopes, folder_prefix=prefix)
    both = {APIScope.FILES_READ, APIScope.FILES_WRITE}
    monkeypatch.setattr(settings, "API_KEYS", [
        key("read", {APIScope.FILES_READ}), key("write", {APIScope.FILES_WRITE}),
        key("source-only", both, "other/one"), key("dest-only", both, "other/two"),
        key("allowed", both, "other"),
    ])
    for name in ("read", "write", "source-only", "dest-only"):
        assert copy(c, headers={"X-API-Key": name}).status_code == 403
    assert copy(c, headers={"X-API-Key": "wrong"}).status_code == 401
    assert copy(c, destination=location("інший", "two", "b.bin"),
                headers={"X-API-Key": "allowed"}).status_code == 403
    assert copy(c, headers={"X-API-Key": "allowed"}).status_code == 201


def test_copy_counts_one_request(quota_client, monkeypatch):
    c = quota_client
    assert upload(c, "a.bin", b"abc", folder="other").status_code == 201
    monkeypatch.setattr(settings, "API_KEYS", [APIKeyConfig(
        id="limited-copy", name="limited-copy", secret_hash=hash_api_key("limited-copy"),
        scopes={APIScope.FILES_READ, APIScope.FILES_WRITE}, rate_limit_requests_per_minute=2,
    )])
    headers = {"X-API-Key": "limited-copy"}
    assert copy(c, headers=headers).status_code == 201
    assert copy(c, destination=location(filename="second.bin"), headers=headers).status_code == 201
    response = copy(c, destination=location(filename="third.bin"), headers=headers)
    assert response.status_code == 429
    assert int(response.headers["Retry-After"]) > 0


def test_quota_copy_and_overwrite(quota_client):
    c = quota_client
    target = location("customer", "one", "b.bin")
    assert upload(c, "a.bin", b"123456", folder="other").status_code == 201
    assert upload(c, "b.bin", b"12345").status_code == 201
    assert copy(c, destination=target).status_code == 409
    assert copy(c, destination=target, overwrite=True).status_code == 201
    assert copy(c, destination=location("customer", "two", "c.bin")).status_code == 507
    assert c.get("/api/v1/quotas/customer").json()["used_bytes"] == 6
    assert c.get("/api/v1/files/customer/one/b.bin").content == b"123456"


def test_copy_and_upload_share_quota_lock(quota_client):
    c = quota_client
    assert upload(c, "a.bin", b"123456", folder="other").status_code == 201
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(copy, c, destination=location("customer", "one", "copy.bin"))
        second = pool.submit(upload, c, "upload.bin", b"123456")
        assert sorted([first.result().status_code, second.result().status_code]) == [201, 507]
    assert c.get("/api/v1/quotas/customer").json()["used_bytes"] == 6


def test_oversized_copy_does_not_replace_destination(quota_client, monkeypatch):
    c = quota_client
    monkeypatch.setattr(settings, "MAX_FILE_SIZE_MB", 2)
    assert upload(c, "a.bin", b"a" * (1024 * 1024 + 1), folder="other").status_code == 201
    assert upload(c, "b.bin", b"old", folder="other", subfolder="two").status_code == 201
    monkeypatch.setattr(settings, "MAX_FILE_SIZE_MB", 1)
    assert copy(c, overwrite=True).status_code == 400
    assert c.get("/api/v1/files/other/two/b.bin").content == b"old"


def test_local_legacy_source_and_alias_conflict(client):
    backend = LocalStorageBackend()
    name = "legacy.bin"
    hashed = backend._get_legacy_hashed_filename(name)
    path = Path(str(backend._get_hashed_path("other", "one", hashed)))
    path.parent.mkdir(parents=True)
    path.write_bytes(b"legacy")
    assert copy(client, location(filename=name)).status_code == 201
    assert client.get("/api/v1/files/other/two/b.bin").content == b"legacy"
    # Replacing a logical name could remove the physical source as a legacy alias.
    assert copy(client, location(filename=hashed), location(filename=name), overwrite=True).status_code == 409
    assert path.read_bytes() == b"legacy"


def test_copy_temporary_disk_full(quota_client, monkeypatch):
    c = quota_client
    assert upload(c, "a.bin", b"new", folder="other").status_code == 201
    assert upload(c, "b.bin", b"old", folder="other", subfolder="two").status_code == 201
    def fail(**kwargs):
        raise OSError(errno.ENOSPC, "private temporary location")
    monkeypatch.setattr(copy_storage, "TemporaryFile", fail)
    response = copy(c, overwrite=True)
    assert response.status_code == 507
    assert "private" not in response.text
    assert c.get("/api/v1/files/other/two/b.bin").content == b"old"


@pytest.mark.parametrize("quota_client", ["s3"], indirect=True)
def test_s3_read_failure_closes_body_and_keeps_destination(quota_client, monkeypatch):
    c = quota_client
    assert upload(c, "a.bin", b"new", folder="other").status_code == 201
    assert upload(c, "b.bin", b"old", folder="other", subfolder="two").status_code == 201
    sdk = c.app.state.storage_backend.client
    original = sdk.get_object
    class BrokenBody(io.BytesIO):
        def read(self, *args):
            raise ReadTimeoutError(endpoint_url="https://private.invalid")
    body = BrokenBody(b"new")
    def fail_source(**kwargs):
        result = original(**kwargs)
        if kwargs["Key"].endswith("/a.bin"):
            result["Body"].close()
            result["Body"] = body
        return result
    monkeypatch.setattr(sdk, "get_object", fail_source)
    response = copy(c, overwrite=True)
    assert response.status_code == 504
    assert "private" not in response.text
    assert body.closed
    assert c.get("/api/v1/files/other/two/b.bin").content == b"old"


def test_concurrent_no_overwrite_copy(quota_client):
    c = quota_client
    assert upload(c, "a.bin", b"one", folder="other").status_code == 201
    assert upload(c, "second.bin", b"two", folder="other").status_code == 201
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(copy, c)
        second = pool.submit(copy, c, location(filename="second.bin"))
        assert sorted([first.result().status_code, second.result().status_code]) == [201, 409]
    assert c.get("/api/v1/files/other/two/b.bin").content in (b"one", b"two")
    assert c.get("/api/v1/files/other/one/a.bin").content == b"one"
    assert c.get("/api/v1/files/other/one/second.bin").content == b"two"


@pytest.mark.parametrize("quota_client", ["s3"], indirect=True)
def test_s3_multipart_copy(quota_client, monkeypatch):
    c = quota_client
    mib = 1024 * 1024
    monkeypatch.setattr(settings, "MAX_FILE_SIZE_MB", 16)
    backend = c.app.state.storage_backend
    backend.multipart_threshold = 5 * mib
    backend.multipart_chunk_size = 5 * mib
    data = b"x" * (5 * mib + 1)
    assert upload(c, "a.bin", data, folder="other").status_code == 201
    assert copy(c).status_code == 201
    assert not backend.client.multipart
    assert c.get("/api/v1/files/other/two/b.bin").content == data
    meta = c.get("/api/v1/files/other/two/b.bin/metadata").json()
    assert meta["sha256"] == hashlib.sha256(data).hexdigest()
    assert copy(c).status_code == 409


@pytest.mark.parametrize("quota_client", ["s3"], indirect=True)
def test_incomplete_s3_source_never_publishes(quota_client, monkeypatch):
    c = quota_client
    assert upload(c, "a.bin", b"abc", folder="other").status_code == 201
    sdk = c.app.state.storage_backend.client
    original = sdk.get_object
    body = io.BytesIO(b"a")
    def truncated(**kwargs):
        result = original(**kwargs)
        result["Body"].close()
        result["Body"] = body
        return result
    monkeypatch.setattr(sdk, "get_object", truncated)
    assert copy(c).status_code == 502
    assert body.closed
    assert not any(key.endswith("/b.bin") for key in sdk.objects)
