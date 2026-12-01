"""Folder management is scoped, bounded and safe for the hashed layout."""
import hashlib
from pathlib import Path

import pytest
from botocore.exceptions import ReadTimeoutError

from test_storage_quotas import quota_client, upload, usage
from vsem_fms.app.config import settings
from vsem_fms.app.core.api_keys import APIKeyConfig, APIScope, hash_api_key
from vsem_fms.app.exceptions.file_exceptions import StorageUnavailableError
from vsem_fms.app.services import folder_service
from vsem_fms.app.storage.local import LocalStorageBackend

ROOT = "/api/v1/folders"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def summary(name, count, size):
    return {"storage_id": digest(name), "file_count": count, "used_bytes": size}


def seed(c):
    assert upload(c, "a.bin", b"1234").status_code == 201
    assert upload(c, "b.bin", b"12", subfolder="two").status_code == 201
    assert upload(c, "c.bin", b"", folder="other").status_code == 201


def test_folder_inventory(quota_client):
    c = quota_client
    assert c.get(ROOT).json() == {"folders": []}
    seed(c)
    assert c.get(ROOT).json() == {"folders": sorted([summary("customer", 2, 6), summary("other", 1, 0)], key=lambda x: x["storage_id"])}
    assert c.get(ROOT + "/customer").json() == {
        "folder": "customer", **summary("customer", 2, 6),
        "subfolders": sorted([summary("one", 1, 4), summary("two", 1, 2)], key=lambda x: x["storage_id"]),
    }
    assert c.get(ROOT + "/customer/one").json() == {"folder": "customer", "subfolder": "one", **summary("one", 1, 4)}
    assert c.get(ROOT + "/missing").status_code == 404
    assert c.get(ROOT + "/customer/missing").status_code == 404


def test_recursive_deletion_preserves_siblings_and_frees_quota(quota_client):
    c = quota_client
    seed(c)
    assert c.delete(ROOT + "/customer/one?confirm=true").json() == {"deleted_count": 1}
    assert c.get(ROOT + "/customer/one").status_code == 404
    assert c.get("/api/v1/files/customer/two/b.bin").content == b"12"
    assert usage(c)["used_bytes"] == 2
    assert c.delete(ROOT + "/customer?confirm=true").json() == {"deleted_count": 1}
    assert c.get(ROOT + "/customer").status_code == 404
    assert c.delete(ROOT + "/customer?confirm=true").status_code == 404
    assert c.get(ROOT + "/other").json()["file_count"] == 1
    assert usage(c)["used_bytes"] == 0
    assert upload(c, "new.bin", b"0123456789").status_code == 201


@pytest.mark.parametrize("suffix", ["", "?confirm=false", "?confirm=1", "?confirm=True"])
def test_explicit_delete_confirmation(quota_client, suffix):
    c = quota_client
    seed(c)
    assert c.delete(ROOT + "/customer" + suffix).status_code == 422
    assert c.delete(ROOT + "/customer/one" + suffix).status_code == 422
    assert usage(c)["used_bytes"] == 6


def test_scope_and_prefix_isolation(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    def key(name, scopes, prefix=None):
        return APIKeyConfig(id=name, name=name, scopes=scopes, folder_prefix=prefix, secret_hash=hash_api_key(name))
    monkeypatch.setattr(settings, "API_KEYS", [
        key("list-global", {APIScope.FILES_LIST}),
        key("list-parent", {APIScope.FILES_LIST}, "customer"),
        key("admin-sub", {APIScope.ADMIN}, "customer/one"),
        key("delete-parent", {APIScope.FILES_DELETE}, "customer"),
        key("admin-parent", {APIScope.ADMIN}, "customer"),
    ])
    def headers(name):
        return {"X-API-Key": name}
    for name in ("list-global", "list-parent", "admin-sub", "delete-parent", "admin-parent"):
        assert c.get(ROOT, headers=headers(name)).status_code == 403
    assert c.get(ROOT, headers=headers("wrong")).status_code == 401
    assert c.get(ROOT + "/customer", headers=headers("list-parent")).status_code == 200
    assert c.get(ROOT + "/other", headers=headers("list-parent")).status_code == 403
    assert c.get(ROOT + "/customer", headers=headers("admin-sub")).status_code == 403
    assert c.get(ROOT + "/customer/two", headers=headers("admin-sub")).status_code == 403
    assert c.get(ROOT + "/customer/one", headers=headers("admin-sub")).status_code == 200
    assert c.get(ROOT + "/customer", headers=headers("delete-parent")).status_code == 403
    assert c.delete(ROOT + "/customer?confirm=true", headers=headers("admin-sub")).status_code == 403
    assert c.delete(ROOT + "/customer/two?confirm=true", headers=headers("admin-sub")).status_code == 403
    assert c.delete(ROOT + "/customer?confirm=true", headers=headers("list-parent")).status_code == 403
    assert c.delete(ROOT + "/other?confirm=true", headers=headers("delete-parent")).status_code == 403
    assert c.delete(ROOT + "/customer/one?confirm=true", headers=headers("admin-sub")).status_code == 200
    assert c.delete(ROOT + "/customer?confirm=true", headers=headers("delete-parent")).status_code == 200
    assert c.get(ROOT + "/other").status_code == 200


def test_unicode_and_invalid_paths(quota_client):
    c = quota_client
    assert upload(c, "a.bin", b"x", folder="клієнт", subfolder="проєкт").status_code == 201
    assert c.get(ROOT + "/клієнт/проєкт").json()["used_bytes"] == 1
    for name in ("%20", "%5Cescape", "%00"):
        assert c.get(ROOT + "/" + name).status_code == 422
        assert c.delete(ROOT + "/customer/" + name + "?confirm=true").status_code == 422
    assert c.delete(ROOT + "/клієнт/проєкт?confirm=true").status_code == 200


def test_deletion_cap_is_checked_before_mutation(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    monkeypatch.setattr(folder_service, "MAX_FOLDER_DELETE_FILES", 1)
    assert c.delete(ROOT + "/customer?confirm=true").status_code == 409
    assert usage(c)["used_bytes"] == 6
    assert c.delete(ROOT + "/customer/one?confirm=true").status_code == 200


def test_partial_deletion_reports_progress(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    backend = LocalStorageBackend if settings.STORAGE_BACKEND == "local" else type(c.app.state.storage_backend)
    original = backend.delete_folder_entry
    calls = 0
    async def fail_second(self, entry):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise StorageUnavailableError()
        await original(self, entry)
    monkeypatch.setattr(backend, "delete_folder_entry", fail_second)
    result = c.delete(ROOT + "/customer?confirm=true")
    assert result.status_code == 503
    assert result.json()["detail"]["deleted_count"] == 1
    assert result.json()["detail"]["unconfirmed_count"] == 1
    assert c.get(ROOT + "/customer").json()["file_count"] == 1


def test_rate_limit_applies_to_folder_requests(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    monkeypatch.setattr(settings, "API_KEYS", [APIKeyConfig(id="limited", name="limited", secret_hash=hash_api_key("limited"),
        scopes={APIScope.FILES_LIST, APIScope.FILES_DELETE}, folder_prefix="customer", rate_limit_requests_per_minute=1)])
    headers = {"X-API-Key": "limited"}
    assert c.get(ROOT + "/customer", headers=headers).status_code == 200
    result = c.delete(ROOT + "/customer?confirm=true", headers=headers)
    assert result.status_code == 429
    assert int(result.headers["Retry-After"]) > 0
    assert usage(c)["used_bytes"] == 6


@pytest.mark.parametrize("quota_client", ["local"], indirect=True)
def test_local_inventory_ignores_symlinks_staging_and_nested_files(quota_client, tmp_path):
    c = quota_client
    seed(c)
    outside = tmp_path / "outside"
    outside.mkdir()
    protected = outside / "protected.bin"
    protected.write_bytes(b"outside")
    root = Path(settings.STORAGE_PATH) / digest("customer")
    child = root / digest("one")
    (root / digest("link")).symlink_to(outside, target_is_directory=True)
    (child / "link.bin").symlink_to(protected)
    (child / ".upload-active.tmp").write_bytes(b"pending")
    (child / "nested").mkdir()
    (child / "nested" / "unknown.bin").write_bytes(b"nested")
    # A legacy hashed filename is a physical file and is counted/deleted once.
    legacy = child / (digest("legacy.txt") + ".txt")
    legacy.write_bytes(b"legacy")
    assert c.get(ROOT + "/customer").json()["file_count"] == 3
    assert c.delete(ROOT + "/customer?confirm=true").json() == {"deleted_count": 3}
    assert protected.read_bytes() == b"outside"
    assert not legacy.exists()
    assert (child / "link.bin").is_symlink()
    assert (child / ".upload-active.tmp").exists()
    assert (child / "nested" / "unknown.bin").exists()


@pytest.mark.parametrize("quota_client", ["local"], indirect=True)
def test_local_replacement_is_not_deleted(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    original = LocalStorageBackend.delete_folder_entry
    async def replace(self, entry):
        path = Path(settings.STORAGE_PATH) / entry.folder_id / entry.subfolder_id / entry.filename
        path.write_bytes(b"changed")
        await original(self, entry)
    monkeypatch.setattr(LocalStorageBackend, "delete_folder_entry", replace)
    response = c.delete(ROOT + "/customer/one?confirm=true")
    assert response.status_code == 409
    assert response.json()["detail"]["deleted_count"] == 0
    assert c.get("/api/v1/files/customer/one/a.bin").content == b"changed"


@pytest.mark.parametrize("quota_client", ["s3"], indirect=True)
def test_s3_conditional_delete_protects_replacement(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    backend = c.app.state.storage_backend
    sdk = backend.client
    original = sdk.delete_object
    def replace(**kwargs):
        assert kwargs["IfMatch"] != "*"
        sdk.objects[kwargs["Key"]]["body"] = b"changed"
        return original(**kwargs)
    monkeypatch.setattr(sdk, "delete_object", replace)
    assert c.delete(ROOT + "/customer/one?confirm=true").status_code == 409
    assert c.get("/api/v1/files/customer/one/a.bin").content == b"changed"


@pytest.mark.parametrize("quota_client", ["s3"], indirect=True)
def test_s3_missing_etag_fails_before_deletion(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    sdk = c.app.state.storage_backend.client
    original = sdk.list_objects_v2
    def missing_etag(**kwargs):
        result = original(**kwargs)
        result["Contents"][-1].pop("ETag")
        return result
    monkeypatch.setattr(sdk, "list_objects_v2", missing_etag)
    assert c.delete(ROOT + "/customer?confirm=true").status_code == 502
    assert usage(c)["used_bytes"] == 6


@pytest.mark.parametrize("quota_client", ["s3"], indirect=True)
def test_s3_prefix_and_pagination(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    backend = c.app.state.storage_backend
    sdk = backend.client
    original = sdk.list_objects_v2
    prefix = backend._folder_key_prefix("customer", "one")
    foreign = [prefix + "nested/unknown.bin", backend._cleanup_prefix() + "not-fms.bin", "other-prefix/foreign.bin"]
    for key in foreign:
        sdk.put_object(Bucket=backend.bucket, Key=key, Body=b"protected", ContentType="application/octet-stream")
    def one_per_page(**kwargs):
        return original(**{**kwargs, "MaxKeys": 1})
    monkeypatch.setattr(sdk, "list_objects_v2", one_per_page)
    assert c.get(ROOT + "/customer").json()["file_count"] == 2
    assert c.delete(ROOT + "/customer?confirm=true").json() == {"deleted_count": 2}
    assert all(key in sdk.objects for key in foreign)
    assert c.get(ROOT + "/other").status_code == 200
    assert any("StartAfter" in call for call in sdk.list_calls)


@pytest.mark.parametrize("quota_client", ["s3"], indirect=True)
def test_s3_timeout_reports_unconfirmed_operation(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    sdk = c.app.state.storage_backend.client
    original = sdk.delete_object
    def uncertain(**kwargs):
        original(**kwargs)
        raise ReadTimeoutError(endpoint_url="https://private.example")
    monkeypatch.setattr(sdk, "delete_object", uncertain)
    result = c.delete(ROOT + "/customer?confirm=true")
    assert result.status_code == 504
    assert result.json()["detail"]["deleted_count"] == 0
    assert result.json()["detail"]["unconfirmed_count"] == 2
    assert "private.example" not in result.text
    assert c.get(ROOT + "/customer").json()["file_count"] == 1


@pytest.mark.parametrize("quota_client", ["local"], indirect=True)
def test_local_replaced_directory_cannot_redirect_deletion(quota_client, monkeypatch, tmp_path):
    c = quota_client
    seed(c)
    outside = tmp_path / "outside"
    outside.mkdir()
    protected = outside / "a.bin"
    protected.write_bytes(b"outside")
    original = LocalStorageBackend.delete_folder_entry
    async def replace_directory(self, entry):
        path = Path(settings.STORAGE_PATH) / entry.folder_id / entry.subfolder_id
        path.rename(path.with_name(path.name + "-old"))
        path.symlink_to(outside, target_is_directory=True)
        await original(self, entry)
    monkeypatch.setattr(LocalStorageBackend, "delete_folder_entry", replace_directory)
    assert c.delete(ROOT + "/customer/one?confirm=true").status_code == 503
    assert protected.read_bytes() == b"outside"


def test_unexpected_error_is_sanitized_and_reports_progress(quota_client, monkeypatch):
    c = quota_client
    seed(c)
    backend = LocalStorageBackend if settings.STORAGE_BACKEND == "local" else type(c.app.state.storage_backend)
    async def fail(self, entry):
        raise RuntimeError("private path")
    monkeypatch.setattr(backend, "delete_folder_entry", fail)
    result = c.delete(ROOT + "/customer?confirm=true")
    assert result.status_code == 500
    assert result.json()["detail"]["unconfirmed_count"] == 2
    assert "private path" not in result.text
    assert usage(c)["used_bytes"] == 6
