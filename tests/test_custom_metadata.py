"""Custom attributes remain bound to file contents across API operations."""
import errno
import hashlib
import os
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from test_s3_storage import _upload_file, s3_backend
from test_storage_quotas import quota_client, upload, usage
from vsem_fms.app.config import settings
from vsem_fms.app.core.api_keys import APIKeyConfig, APIScope, hash_api_key
from vsem_fms.app.exceptions.file_exceptions import StorageBackendError, StorageConflictError
from vsem_fms.app.storage.custom_metadata import S3_METADATA_KEY, XATTR_NAME
from vsem_fms.app.storage.local import LocalStorageBackend

URL = "/api/v1/files/customer/one/a.bin"
ATTRIBUTES = {"owner": "Клієнт", "document.type": "invoice", "sha256": "custom-not-checksum"}


def set_metadata(client, attributes, url=URL, **kwargs):
    return client.put(url + "/metadata", json={"custom_metadata": attributes}, **kwargs)


def metadata(client, url=URL):
    response = client.get(url + "/metadata")
    assert response.status_code == 200, response.text
    return response.json()


def test_replace_clear_and_quota(quota_client):
    c = quota_client
    data = b"0123456789"
    assert upload(c, "a.bin", data).status_code == 201
    assert metadata(c)["custom_metadata"] == {}
    result = set_metadata(c, ATTRIBUTES)
    assert result.status_code == 200, result.text
    assert result.json() == {"custom_metadata": ATTRIBUTES}
    result = metadata(c)
    assert result["custom_metadata"] == ATTRIBUTES
    assert result["sha256"] == hashlib.sha256(data).hexdigest()
    assert result["size"] == len(data)
    assert c.get(URL).content == data
    assert usage(c)["used_bytes"] == 10
    for suffix in ("", "?limit=1"):
        listing = c.get("/api/v1/files/customer/one/metadata" + suffix).json()
        assert listing["files"][0]["custom_metadata"] == ATTRIBUTES
    assert c.get("/api/v1/files/customer/one").json() == {"files": ["a.bin"]}
    assert set_metadata(c, {"label": "new"}).status_code == 200
    assert metadata(c)["custom_metadata"] == {"label": "new"}
    assert set_metadata(c, {}).status_code == 200
    assert metadata(c)["custom_metadata"] == {}


def test_upload_overwrite_delete_reset_metadata(quota_client):
    c = quota_client
    assert upload(c, "a.bin", b"old").status_code == 201
    assert set_metadata(c, ATTRIBUTES).status_code == 200
    assert upload(c, "a.bin", b"new", overwrite=False).status_code == 409
    assert metadata(c)["custom_metadata"] == ATTRIBUTES
    assert upload(c, "a.bin", b"new").status_code == 201
    assert metadata(c)["custom_metadata"] == {}
    assert set_metadata(c, ATTRIBUTES).status_code == 200
    assert c.delete(URL).status_code == 204
    assert upload(c, "a.bin", b"new").status_code == 201
    assert metadata(c)["custom_metadata"] == {}


def test_copy_move_rename_and_bulk_preserve_attributes(quota_client):
    c = quota_client
    assert upload(c, "a.bin", b"x").status_code == 201
    assert set_metadata(c, ATTRIBUTES).status_code == 200
    def location(name):
        return {"folder": "customer", "subfolder": "one", "filename": name}
    source = location("a.bin")
    dest = location("b.bin")
    result = c.post("/api/v1/files/copy", json={"source": source, "destination": dest})
    assert result.status_code == 201, result.text
    result = c.post("/api/v1/files/move", json={"source": dest, "destination": location("c.bin")})
    assert result.status_code == 201, result.text
    result = c.post("/api/v1/files/rename", json={"source": location("c.bin"), "new_filename": "d.bin"})
    assert result.status_code == 201, result.text
    result = c.post("/api/v1/files/bulk-copy", json={"items": [
        {"source": location("d.bin"), "destination": location("e.bin")},
    ]})
    assert result.json()["succeeded"] == 1, result.text
    for name in ("a.bin", "d.bin", "e.bin"):
        path = "/api/v1/files/customer/one/" + name
        assert metadata(c, path)["custom_metadata"] == ATTRIBUTES
        assert c.get(path).content == b"x"
    assert c.get("/api/v1/files/customer/one/b.bin").status_code == 404
    assert c.get("/api/v1/files/customer/one/c.bin").status_code == 404


@pytest.mark.parametrize("body", [
    {}, {"custom_metadata": None}, {"custom_metadata": {"bad/key": "x"}},
    {"custom_metadata": {"": "x"}}, {"custom_metadata": {"a": 1}},
    {"custom_metadata": {"a": "x" * 257}}, {"custom_metadata": {str(i): "x" for i in range(17)}},
    {"custom_metadata": {"a": "🙂" * 250}}, {"custom_metadata": {}, "sha256": "spoof"},
])
def test_invalid_metadata_body(client, body):
    assert client.put(URL + "/metadata", json=body).status_code == 422


def test_authorization_and_missing_file(quota_client, monkeypatch):
    c = quota_client
    assert set_metadata(c, ATTRIBUTES).status_code == 404
    assert upload(c, "a.bin", b"x").status_code == 201
    def key(name, scope, prefix):
        return APIKeyConfig(id=name, name=name, secret_hash=hash_api_key(name), scopes={scope}, folder_prefix=prefix)
    monkeypatch.setattr(settings, "API_KEYS", [
        key("reader", APIScope.FILES_READ, "customer"),
        key("writer", APIScope.FILES_WRITE, "customer/one"),
        key("other", APIScope.FILES_WRITE, "customer/two"),
    ])
    for name, code in (("reader", 403), ("other", 403), ("invalid", 401), ("writer", 200)):
        assert set_metadata(c, ATTRIBUTES, headers={"X-API-Key": name}).status_code == code
    assert c.get(URL + "/metadata", headers={"X-API-Key": "writer"}).status_code == 403
    assert c.get(URL + "/metadata", headers={"X-API-Key": "reader"}).json()["custom_metadata"] == ATTRIBUTES
    assert set_metadata(c, {}, url="/api/v1/files/customer/one/.upload-internal").status_code == 422


@pytest.mark.anyio
@pytest.mark.parametrize("size", [17, 6 * 1024 * 1024])
async def test_s3_conditional_metadata_rewrite(s3_backend, size):
    backend, sdk = s3_backend
    data = b"x" * size
    await backend.save_file(_upload_file("a.bin", data), "customer", "one")
    key = backend._object_key("customer", "one", "a.bin")
    sdk.objects[key]["metadata"]["external"] = "preserved"
    sdk.objects[key]["tags"]["external-tag"] = "preserved"
    await backend.replace_custom_metadata("customer", "one", "a.bin", ATTRIBUTES)
    assert sdk.objects[key]["body"] == data
    assert sdk.objects[key]["metadata"]["external"] == "preserved"
    assert sdk.objects[key]["tags"] == {"external-tag": "preserved"}
    assert S3_METADATA_KEY in sdk.objects[key]["metadata"]
    assert (await backend.get_file_metadata("customer", "one", "a.bin"))["custom_metadata"] == ATTRIBUTES
    await backend.replace_custom_metadata("customer", "one", "a.bin", {})
    assert S3_METADATA_KEY not in sdk.objects[key]["metadata"]
    assert not sdk.multipart


@pytest.mark.anyio
@pytest.mark.parametrize("size,operation", [(17, "put_object"), (6 * 1024 * 1024, "complete_multipart_upload")])
async def test_s3_metadata_conflict_preserves_concurrent_write(s3_backend, monkeypatch, size, operation):
    backend, sdk = s3_backend
    await backend.save_file(_upload_file("a.bin", b"x" * size), "customer", "one")
    key = backend._object_key("customer", "one", "a.bin")
    original = getattr(sdk, operation)
    def race(**kwargs):
        assert kwargs["IfMatch"]
        sdk.objects[key]["body"] = b"concurrent write"
        sdk.objects[key]["metadata"] = {}
        return original(**kwargs)
    monkeypatch.setattr(sdk, operation, race)
    with pytest.raises(StorageConflictError):
        await backend.replace_custom_metadata("customer", "one", "a.bin", ATTRIBUTES)
    assert sdk.objects[key]["body"] == b"concurrent write"
    assert S3_METADATA_KEY not in sdk.objects[key]["metadata"]
    assert not sdk.multipart


def test_local_xattr_failure_preserves_file(client, monkeypatch):
    assert upload(client, "a.bin", b"original").status_code == 201
    def unsupported(*args, **kwargs):
        raise OSError(errno.ENOTSUP, "sensitive filesystem error")
    monkeypatch.setattr(os, "setxattr", unsupported)
    result = set_metadata(client, ATTRIBUTES)
    assert result.status_code == 502, result.text
    assert "sensitive" not in result.text
    assert client.get(URL).content == b"original"
    assert metadata(client)["custom_metadata"] == {}


def test_local_legacy_attributes_and_symlink_protection(client, tmp_path):
    backend = LocalStorageBackend()
    current, legacy = backend._file_candidates("customer", "one", "a.bin")
    path = Path(str(legacy))
    path.parent.mkdir(parents=True)
    path.write_bytes(b"old")
    assert set_metadata(client, ATTRIBUTES).status_code == 200
    assert metadata(client)["custom_metadata"] == ATTRIBUTES
    assert os.getxattr(path, XATTR_NAME)
    target = tmp_path / "outside.bin"
    target.write_bytes(b"private")
    Path(str(current)).symlink_to(target)
    assert set_metadata(client, {"owner": "bad"}).status_code == 502
    with pytest.raises(OSError):
        os.getxattr(target, XATTR_NAME)
    assert target.read_bytes() == b"private"


@pytest.mark.anyio
async def test_s3_tag_permission_failure_does_not_replace_object(s3_backend, monkeypatch):
    backend, sdk = s3_backend
    await backend.save_file(_upload_file("a.bin", b"original"), "customer", "one")
    key = backend._object_key("customer", "one", "a.bin")
    sdk.objects[key]["tags"]["existing"] = "protected"
    def denied(**kwargs):
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObjectTagging")
    monkeypatch.setattr(sdk, "get_object_tagging", denied)
    with pytest.raises(StorageBackendError):
        await backend.replace_custom_metadata("customer", "one", "a.bin", ATTRIBUTES)
    assert sdk.objects[key]["body"] == b"original"
    assert sdk.objects[key]["tags"] == {"existing": "protected"}
    assert S3_METADATA_KEY not in sdk.objects[key]["metadata"]


@pytest.mark.anyio
async def test_s3_rewrite_preserves_reported_http_properties(s3_backend, monkeypatch):
    backend, sdk = s3_backend
    await backend.save_file(_upload_file("a.bin", b"original", "application/pdf"), "customer", "one")
    original_get = sdk.get_object
    original_put = sdk.put_object
    def get(**kwargs):
        return {**original_get(**kwargs), "CacheControl": "max-age=300", "ContentLanguage": "uk"}
    def put(**kwargs):
        assert kwargs.pop("CacheControl") == "max-age=300"
        assert kwargs.pop("ContentLanguage") == "uk"
        assert kwargs["ContentType"] == "application/pdf"
        return original_put(**kwargs)
    monkeypatch.setattr(sdk, "get_object", get)
    monkeypatch.setattr(sdk, "put_object", put)
    await backend.replace_custom_metadata("customer", "one", "a.bin", ATTRIBUTES)


def test_metadata_rate_limit_and_openapi(client, monkeypatch):
    assert upload(client, "a.bin", b"x").status_code == 201
    monkeypatch.setattr(settings, "API_KEYS", [APIKeyConfig(
        id="writer", name="writer", secret_hash=hash_api_key("writer"),
        scopes={APIScope.FILES_WRITE}, rate_limit_requests_per_minute=1,
    )])
    headers = {"X-API-Key": "writer"}
    assert set_metadata(client, ATTRIBUTES, headers=headers).status_code == 200
    result = set_metadata(client, {}, headers=headers)
    assert result.status_code == 429
    assert int(result.headers["Retry-After"]) > 0
    assert metadata(client)["custom_metadata"] == ATTRIBUTES
    path = client.app.openapi()["paths"]["/api/v1/files/{folder}/{subfolder}/{filename}/metadata"]
    assert "put" in path and "get" in path
    assert "422" in path["put"]["responses"]


def test_failed_xattr_copy_preserves_destination(client, monkeypatch):
    assert upload(client, "a.bin", b"source").status_code == 201
    assert set_metadata(client, ATTRIBUTES).status_code == 200
    assert upload(client, "b.bin", b"old").status_code == 201
    def unsupported(*args, **kwargs):
        raise OSError(errno.ENOTSUP, "sensitive error")
    monkeypatch.setattr(os, "setxattr", unsupported)
    body = {"source": {"folder": "customer", "subfolder": "one", "filename": "a.bin"},
            "destination": {"folder": "customer", "subfolder": "one", "filename": "b.bin"}, "overwrite": True}
    result = client.post("/api/v1/files/copy", json=body)
    assert result.status_code == 502, result.text
    assert client.get("/api/v1/files/customer/one/b.bin").content == b"old"
    assert client.get(URL).content == b"source"
    assert metadata(client)["custom_metadata"] == ATTRIBUTES
    assert client.get("/api/v1/files/customer/one").json() == {"files": ["a.bin", "b.bin"]}
