"""Rename delegates to guarded move without allowing a folder change."""
import hashlib
from concurrent.futures import ThreadPoolExecutor

import pytest
from botocore.exceptions import ReadTimeoutError

from test_storage_quotas import quota_client, upload, usage
from vsem_fms.app.config import settings
from vsem_fms.app.core.api_keys import APIKeyConfig, APIScope, hash_api_key
from vsem_fms.app.storage.local import LocalStorageBackend

RENAME = "/api/v1/files/rename"
SOURCE = "/api/v1/files/other/one/a.bin"
DEST = "/api/v1/files/other/one/b.bin"


def rename(client, new_filename="b.bin", *, folder="other", overwrite=False, headers=None):
    return client.post(RENAME, json={
        "source": {"folder": folder, "subfolder": "one", "filename": "a.bin"},
        "new_filename": new_filename,
        "overwrite": overwrite,
    }, headers=headers)


def seed(client, content=b"abc", folder="other"):
    assert upload(client, "a.bin", content, folder=folder).status_code == 201


def test_rename_roundtrip(quota_client):
    c = quota_client
    data = b"\x00\xff\x01"
    seed(c, data)
    response = rename(c)
    assert response.status_code == 201, response.text
    assert response.json() == {"message": "File renamed successfully.", "path": "other/one/b.bin"}
    assert c.get(SOURCE).status_code == 404
    assert c.get(DEST).content == data
    assert c.get(DEST + "/metadata").json()["sha256"] == hashlib.sha256(data).hexdigest()
    assert c.get("/api/v1/files/other/one").json() == {"files": ["b.bin"]}
    assert rename(c).status_code == 404


def test_default_conflict_and_explicit_overwrite(quota_client):
    c = quota_client
    seed(c)
    assert upload(c, "b.bin", b"old", folder="other").status_code == 201
    response = c.post(RENAME, json={"source": {"folder": "other", "subfolder": "one", "filename": "a.bin"}, "new_filename": "b.bin"})
    assert response.status_code == 409
    assert c.get(SOURCE).content == b"abc"
    assert c.get(DEST).content == b"old"
    assert rename(c, overwrite=True).status_code == 201
    assert c.get(SOURCE).status_code == 404
    assert c.get(DEST).content == b"abc"


@pytest.mark.parametrize("name", ["", " ", ".", "..", "a/b", "a\\b", "x\x00y", ".upload-temp", "a.bin"])
def test_invalid_names(client, name):
    assert rename(client, name).status_code == 422


def test_cross_folder_override_rejected(client):
    response = client.post(RENAME, json={
        "source": {"folder": "other", "subfolder": "one", "filename": "a.bin"},
        "new_filename": "b.bin", "destination": {"folder": "elsewhere", "subfolder": "one", "filename": "b.bin"},
    })
    assert response.status_code == 422


def test_unicode_filename(quota_client):
    c = quota_client
    seed(c)
    response = rename(c, "звіт 2026.bin")
    assert response.status_code == 201, response.text
    assert response.json()["path"] == "other/one/звіт 2026.bin"
    assert c.get("/api/v1/files/other/one/звіт%202026.bin").content == b"abc"


def test_quota_headroom_and_accounting(quota_client):
    c = quota_client
    seed(c, b"123456", folder="customer")
    assert rename(c, folder="customer").status_code == 507
    assert c.get("/api/v1/files/customer/one/a.bin").content == b"123456"
    assert usage(c)["used_bytes"] == 6
    assert upload(c, "a.bin", b"1234").status_code == 201
    assert rename(c, folder="customer").status_code == 201
    assert usage(c)["used_bytes"] == 4


def test_scopes_folder_and_rate_limit(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    scopes = {APIScope.FILES_READ, APIScope.FILES_WRITE, APIScope.FILES_DELETE}
    keys = [APIKeyConfig(id=scope.name.lower(), name=scope.value,
                         secret_hash=hash_api_key(scope.name.lower()),
                         scopes=scopes - {scope}) for scope in scopes]
    keys += [APIKeyConfig(id="wrong-folder", name="Wrong folder", secret_hash=hash_api_key("wrong-folder"),
                          scopes=scopes, folder_prefix="other/two"),
             APIKeyConfig(id="allowed", name="Allowed", secret_hash=hash_api_key("allowed"),
                          scopes=scopes, folder_prefix="other/one", rate_limit_requests_per_minute=1)]
    monkeypatch.setattr(settings, "API_KEYS", keys)
    for key in keys[:-1]:
        assert rename(c, headers={"X-API-Key": key.id}).status_code == 403
    assert rename(c, headers={"X-API-Key": "wrong"}).status_code == 401
    assert c.get(SOURCE).content == b"abc"
    assert rename(c, headers={"X-API-Key": "allowed"}).status_code == 201
    rejected = rename(c, headers={"X-API-Key": "allowed"})
    assert rejected.status_code == 429
    assert int(rejected.headers["Retry-After"]) > 0


def test_concurrent_renames(quota_client):
    c = quota_client
    seed(c)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = [pool.submit(rename, c, name) for name in ("b.bin", "c.bin")]
        assert sorted([a.result(timeout=10).status_code, b.result(timeout=10).status_code]) == [201, 404]
    assert c.get(SOURCE).status_code == 404
    assert sorted([c.get(DEST).status_code, c.get("/api/v1/files/other/one/c.bin").status_code]) == [200, 404]


def test_failed_destination_preserves_source(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    backend = LocalStorageBackend if settings.STORAGE_BACKEND == "local" else c.app.state.storage_backend
    async def fail(*args, **kwargs):
        raise OSError("private path")
    monkeypatch.setattr(backend, "save_file", fail)
    assert rename(c).status_code == 500
    assert c.get(SOURCE).content == b"abc"
    assert c.get(DEST).status_code == 404


@pytest.mark.parametrize("quota_client", ["s3"], indirect=True)
def test_failed_conditional_delete_keeps_destination(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    sdk = c.app.state.storage_backend.client
    def fail(**kwargs):
        assert kwargs["IfMatch"]
        raise ReadTimeoutError(endpoint_url="https://private.example")
    monkeypatch.setattr(sdk, "delete_object", fail)
    response = rename(c)
    assert response.status_code == 504
    assert "Destination saved" in response.json()["detail"]
    assert "private" not in response.text
    assert c.get(SOURCE).content == c.get(DEST).content == b"abc"


def test_openapi_rename_contract(client):
    schema = client.app.openapi()
    operation = schema["paths"][RENAME]["post"]
    assert {"201", "401", "403", "409", "422", "429", "502", "503", "504", "507"} <= set(operation["responses"])
    request = schema["components"]["schemas"]["RenameRequest"]
    assert set(request["required"]) == {"source", "new_filename"}
    assert request["properties"]["overwrite"]["default"] is False
    assert request["additionalProperties"] is False
