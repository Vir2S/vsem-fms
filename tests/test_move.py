"""Move preserves the source until a destination commit is confirmed."""
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

from test_copy import location
from test_storage_quotas import quota_client, upload, usage
from vsem_fms.app.config import settings
from vsem_fms.app.core.api_keys import APIKeyConfig, APIScope, hash_api_key
from vsem_fms.app.storage.local import LocalStorageBackend

MOVE = "/api/v1/files/move"
SOURCE = "/api/v1/files/other/one/a.bin"
DEST = "/api/v1/files/other/two/b.bin"


def move(client, source=None, destination=None, *, overwrite=False, headers=None):
    return client.post(MOVE, json={
        "source": source or location(),
        "destination": destination or location("other", "two", "b.bin"),
        "overwrite": overwrite,
    }, headers=headers)


def seed(c, data=b"abc"):
    assert upload(c, "a.bin", data, folder="other").status_code == 201


def test_move_roundtrip(quota_client):
    c = quota_client
    seed(c, b"\x00\xff\x01")
    response = move(c)
    assert response.status_code == 201, response.text
    assert response.json() == {"message": "File moved successfully.", "path": "other/two/b.bin"}
    assert c.get(SOURCE).status_code == 404
    assert c.get(DEST).content == b"\x00\xff\x01"
    assert c.get(DEST + "/metadata").json()["sha256"] == hashlib.sha256(b"\x00\xff\x01").hexdigest()
    assert move(c).status_code == 404


def test_destination_conflict_then_overwrite(quota_client):
    c = quota_client
    seed(c)
    assert upload(c, "b.bin", b"old", folder="other", subfolder="two").status_code == 201
    assert move(c).status_code == 409
    assert c.get(SOURCE).content == b"abc"
    assert c.get(DEST).content == b"old"
    assert move(c, overwrite=True).status_code == 201
    assert c.get(DEST).content == b"abc"
    assert c.get(SOURCE).status_code == 404


def test_move_destination_quota(quota_client):
    c = quota_client
    seed(c, b"123456")
    assert upload(c, "existing.bin", b"12345").status_code == 201
    destination = location("customer", "two", "b.bin")
    assert move(c, destination=destination).status_code == 507
    assert c.get(SOURCE).content == b"123456"
    assert c.get("/api/v1/files/customer/two/b.bin").status_code == 404
    assert c.delete("/api/v1/files/customer/one/existing.bin").status_code == 204
    assert move(c, destination=destination).status_code == 201
    assert usage(c)["used_bytes"] == 6
    assert usage(c, "other")["used_bytes"] == 0


def test_same_folder_quota_requires_temporary_headroom(quota_client):
    c = quota_client
    assert upload(c, "a.bin", b"123456").status_code == 201
    source = location("customer")
    destination = location("customer", "two", "b.bin")
    assert move(c, source, destination).status_code == 507
    assert usage(c)["used_bytes"] == 6
    assert c.get("/api/v1/files/customer/one/a.bin").content == b"123456"


def test_all_scopes_and_both_locations(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    scopes = {APIScope.FILES_READ, APIScope.FILES_WRITE, APIScope.FILES_DELETE}
    def key(name, permissions, prefix=None):
        return APIKeyConfig(id=name, name=name, secret_hash=hash_api_key(name),
                            scopes=permissions, folder_prefix=prefix)
    monkeypatch.setattr(settings, "API_KEYS", [
        key("no-delete", scopes - {APIScope.FILES_DELETE}),
        key("no-read", scopes - {APIScope.FILES_READ}),
        key("no-write", scopes - {APIScope.FILES_WRITE}),
        key("source-only", scopes, "other/one"),
        key("dest-only", scopes, "other/two"),
        key("allowed", scopes, "other"),
    ])
    for name in ("no-delete", "no-read", "no-write", "source-only", "dest-only"):
        assert move(c, headers={"X-API-Key": name}).status_code == 403
    assert move(c, headers={"X-API-Key": "wrong"}).status_code == 401
    assert c.get(SOURCE).content == b"abc"
    assert move(c, headers={"X-API-Key": "allowed"}).status_code == 201


@pytest.mark.parametrize("invalid", ["../escape", ".upload-temp", "a/b", " "])
def test_invalid_destination(client, invalid):
    assert move(client, destination=location(filename=invalid)).status_code == 422


def test_same_location(client):
    assert move(client, destination=location()).status_code == 422


def test_failed_destination_never_deletes_source(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    backend = LocalStorageBackend if settings.STORAGE_BACKEND == "local" else c.app.state.storage_backend
    async def fail(*args, **kwargs):
        raise OSError("private path")
    monkeypatch.setattr(backend, "save_file", fail)
    assert move(c).status_code == 500
    assert c.get(SOURCE).content == b"abc"
    assert c.get(DEST).status_code == 404


def test_concurrent_moves_only_one_succeeds(quota_client):
    c = quota_client
    seed(c)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(move, c)
        b = pool.submit(move, c, destination=location("other", "three", "c.bin"))
        assert sorted([a.result(timeout=10).status_code, b.result(timeout=10).status_code]) == [201, 404]
    assert c.get(SOURCE).status_code == 404
    assert sorted([c.get(DEST).status_code, c.get("/api/v1/files/other/three/c.bin").status_code]) == [200, 404]


def test_opposite_folder_moves_no_deadlock(quota_client):
    c = quota_client
    seed(c)
    assert upload(c, "other.bin", b"xyz", folder="second").status_code == 201
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(move, c, destination=location("second", "two", "b.bin"))
        b = pool.submit(move, c, location("second", "one", "other.bin"), location("other", "two", "c.bin"))
        assert a.result(timeout=10).status_code == b.result(timeout=10).status_code == 201


@pytest.mark.parametrize("quota_client", ["local"], indirect=True)
def test_local_replacement_is_not_deleted(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    # Local dependency instances are fresh; patch the class, not the instance.
    save = LocalStorageBackend.save_file
    async def replace_after_copy(self, *args, **kwargs):
        await save(self, *args, **kwargs)
        if kwargs.get("subfolder") == "two":
            path = Path(str(self._file_candidates("other", "one", "a.bin")[0]))
            replacement = path.with_name("replacement")
            replacement.write_bytes(b"new")
            os.replace(replacement, path)
    monkeypatch.setattr(LocalStorageBackend, "save_file", replace_after_copy)
    result = move(c)
    assert result.status_code == 409, result.text
    assert "Destination saved" in result.json()["detail"]
    assert c.get(SOURCE).content == b"new"
    assert c.get(DEST).content == b"abc"


@pytest.mark.parametrize("quota_client", ["local"], indirect=True)
def test_legacy_move_and_ambiguous_source(quota_client):
    c = quota_client
    backend = LocalStorageBackend()
    current, legacy = map(lambda p: Path(str(p)), backend._file_candidates("other", "one", "a.bin"))
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"legacy")
    current.write_bytes(b"current")
    assert move(c).status_code == 409
    assert legacy.read_bytes() == b"legacy"
    assert current.read_bytes() == b"current"
    current.unlink()
    assert move(c).status_code == 201
    assert not legacy.exists()
    assert c.get(DEST).content == b"legacy"


@pytest.mark.parametrize("quota_client", ["s3"], indirect=True)
def test_s3_conditional_delete_keeps_new_source(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    backend = c.app.state.storage_backend
    sdk = backend.client
    original = sdk.delete_object
    source_key = backend._object_key("other", "one", "a.bin")
    def replace_before_delete(**kwargs):
        assert kwargs["IfMatch"] == '"' + hashlib.md5(b"abc", usedforsecurity=False).hexdigest() + '"'
        sdk.put_object(Bucket=backend.bucket, Key=source_key, Body=b"new", ContentType="application/octet-stream")
        return original(**kwargs)
    monkeypatch.setattr(sdk, "delete_object", replace_before_delete)
    result = move(c)
    assert result.status_code == 409, result.text
    assert "Destination saved" in result.json()["detail"]
    assert c.get(SOURCE).content == b"new"
    assert c.get(DEST).content == b"abc"


@pytest.mark.parametrize("quota_client", ["s3"], indirect=True)
@pytest.mark.parametrize("failure,status", [("timeout", 504), ("unsupported", 502)])
def test_s3_delete_failure_keeps_copy(quota_client, monkeypatch, failure, status):
    c = quota_client
    seed(c)
    sdk = c.app.state.storage_backend.client
    calls = []
    def fail(**kwargs):
        calls.append(kwargs)
        if failure == "timeout":
            raise ReadTimeoutError(endpoint_url="https://private.example")
        raise ClientError({"Error": {"Code": "NotImplemented", "Message": "private"}}, "DeleteObject")
    monkeypatch.setattr(sdk, "delete_object", fail)
    result = move(c)
    assert result.status_code == status, result.text
    assert "Destination saved" in result.json()["detail"]
    assert "private" not in result.text
    assert len(calls) == 1 and calls[0]["IfMatch"]
    assert c.get(SOURCE).content == c.get(DEST).content == b"abc"


@pytest.mark.parametrize("quota_client", ["s3"], indirect=True)
def test_missing_etag_fails_before_destination(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    sdk = c.app.state.storage_backend.client
    get = sdk.get_object
    bodies = []
    def missing(**kwargs):
        result = get(**kwargs)
        result.pop("ETag")
        bodies.append(result["Body"])
        return result
    monkeypatch.setattr(sdk, "get_object", missing)
    assert move(c).status_code == 502
    assert bodies[0].closed
    assert c.get(SOURCE).content == b"abc"
    assert c.get(DEST).status_code == 404


def test_source_upload_waits_for_move(quota_client, monkeypatch):
    """Ordinary uploads share the same lock even without a configured quota."""
    from threading import Event
    from anyio import to_thread
    c = quota_client
    seed(c)
    backend = LocalStorageBackend if settings.STORAGE_BACKEND == "local" else type(c.app.state.storage_backend)
    original = backend.save_file
    copied = Event()
    resume = Event()
    entered_source = Event()

    async def pause(self, file, folder, subfolder, **kwargs):
        if subfolder == "one":
            entered_source.set()
        await original(self, file, folder, subfolder, **kwargs)
        if subfolder == "two":
            copied.set()
            assert await to_thread.run_sync(resume.wait, 5)

    monkeypatch.setattr(backend, "save_file", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        moving = pool.submit(move, c)
        try:
            assert copied.wait(5)
            replacing = pool.submit(upload, c, "a.bin", b"new", folder="other")
            assert not entered_source.wait(0.1)
        finally:
            resume.set()
        assert moving.result(timeout=5).status_code == 201
        assert replacing.result(timeout=5).status_code == 201
    assert c.get(SOURCE).content == b"new"
    assert c.get(DEST).content == b"abc"


def test_move_counts_one_rate_limit_request(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    monkeypatch.setattr(settings, "API_KEYS", [APIKeyConfig(
        id="move-key", name="move-key", secret_hash=hash_api_key("move-key"),
        scopes={APIScope.FILES_READ, APIScope.FILES_WRITE, APIScope.FILES_DELETE},
        rate_limit_requests_per_minute=1,
    )])
    headers = {"X-API-Key": "move-key"}
    assert move(c, headers=headers).status_code == 201
    assert move(c, headers=headers).status_code == 429
