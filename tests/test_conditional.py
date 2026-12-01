"""HTTP validator behavior across local and fake S3 storage."""
import hashlib
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest
from starlette.datastructures import Headers

from test_storage_quotas import quota_client, upload
from vsem_fms.app.config import settings
from vsem_fms.app.core.api_keys import APIKeyConfig, APIScope, hash_api_key
from vsem_fms.app.core.conditional import precondition_status
from vsem_fms.app.storage.local import LocalStorageBackend

URL = "/api/v1/files/customer/one/a.bin"


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_content_validators(quota_client, method):
    client = quota_client
    assert upload(client, "a.bin", b"abc").status_code == 201
    initial = client.request(method, URL)
    assert initial.status_code == 200
    tag = f'"sha256:{hashlib.sha256(b"abc").hexdigest()}"'
    assert initial.headers["etag"] == tag
    assert initial.headers["cache-control"] == "private, no-cache"
    assert initial.headers["vary"] == "X-API-Key"
    assert initial.headers["x-checksum-sha256"] == hashlib.sha256(b"abc").hexdigest()
    assert initial.content == (b"abc" if method == "GET" else b"")
    for value in (tag, "W/" + tag, "*", '"different,tag", W/' + tag):
        cached = client.request(method, URL, headers={"If-None-Match": value})
        assert cached.status_code == 304
        assert cached.content == b""
        assert cached.headers["etag"] == tag
        assert "content-length" not in cached.headers
    assert client.request(method, URL, headers={"If-Match": tag}).status_code == 200
    assert client.request(method, URL, headers={"If-Match": "*"}).status_code == 200
    for value in ('"wrong"', "W/" + tag):
        failed = client.request(method, URL, headers={"If-Match": value})
        assert failed.status_code == 412
        assert failed.content == b""
    assert upload(client, "a.bin", b"xyz").status_code == 201
    changed = client.request(method, URL, headers={"If-None-Match": tag})
    assert changed.status_code == 200
    assert changed.headers["etag"] != tag


def test_dates_and_precedence(quota_client):
    client = quota_client
    assert upload(client, "a.bin", b"abc").status_code == 201
    initial = client.head(URL)
    tag, modified = initial.headers["etag"], initial.headers["last-modified"]
    old = format_datetime(datetime.now(timezone.utc) - timedelta(days=1), usegmt=True)
    assert client.get(URL, headers={"If-Modified-Since": modified}).status_code == 304
    assert client.get(URL, headers={"If-Modified-Since": old}).status_code == 200
    assert client.get(URL, headers={"If-Unmodified-Since": old}).status_code == 412
    assert client.get(URL, headers={"If-Unmodified-Since": modified}).status_code == 200
    assert client.get(URL, headers={"If-Match": tag, "If-Unmodified-Since": old}).status_code == 200
    assert client.get(URL, headers={"If-Match": '"wrong"', "If-None-Match": tag}).status_code == 412
    assert client.get(URL, headers={"If-None-Match": '"wrong"', "If-Modified-Since": modified}).status_code == 200
    assert client.get(URL, headers={"If-Modified-Since": "not a date"}).status_code == 200
    assert client.get(URL, headers={"If-None-Match": "not a tag"}).status_code == 400


def test_auth_and_missing_file_take_precedence(quota_client, monkeypatch):
    client = quota_client
    assert upload(client, "a.bin", b"abc").status_code == 201
    assert client.get(URL, headers={"X-API-Key": "wrong", "If-None-Match": "*"}).status_code == 401
    secret = "conditional-reader-secret"
    monkeypatch.setattr(settings, "API_KEYS", [APIKeyConfig(id="conditional", name="Conditional", secret_hash=hash_api_key(secret), scopes={APIScope.FILES_READ}, folder_prefix="other")])
    assert client.get(URL, headers={"X-API-Key": secret, "If-None-Match": "*"}).status_code == 403
    assert client.get(URL.replace("a.bin", "missing.bin"), headers={"If-None-Match": "*"}).status_code == 404


def test_metadata_has_representation_specific_etag(quota_client):
    client = quota_client
    assert upload(client, "a.bin", b"abc").status_code == 201
    original = client.get(URL + "/metadata")
    tag = original.headers["etag"]
    content_tag = client.head(URL).headers["etag"]
    assert tag.startswith('"metadata-sha256:') and tag != content_tag
    assert client.get(URL + "/metadata", headers={"If-None-Match": tag}).status_code == 304
    assert client.put(URL + "/metadata", json={"custom_metadata": {"owner": "test"}}).status_code == 200
    changed = client.get(URL + "/metadata", headers={"If-None-Match": tag})
    assert changed.status_code == 200
    assert changed.headers["etag"] != tag
    assert changed.json()["custom_metadata"] == {"owner": "test"}
    assert client.head(URL).headers["etag"] == content_tag


def test_text_representation_and_invalid_encoding(quota_client):
    client = quota_client
    url = URL.replace("a.bin", "a.txt")
    assert upload(client, "a.txt", b"hello").status_code == 201
    result = client.get(url)
    assert result.json() == {"filename": "a.txt", "content": "hello"}
    assert result.headers["etag"] == client.head(url).headers["etag"]
    assert client.get(url, headers={"If-None-Match": result.headers["etag"]}).status_code == 304
    assert upload(client, "a.txt", b"\xff").status_code == 201
    assert client.get(url, headers={"If-None-Match": "*"}).status_code == 400


def test_local_range_and_preconditions(client):
    assert upload(client, "a.bin", b"abcdef").status_code == 201
    tag = client.head(URL).headers["etag"]
    result = client.get(URL, headers={"Range": "bytes=1-3", "If-Match": tag})
    assert result.status_code == 206 and result.content == b"bcd"
    assert result.headers["etag"] == tag
    assert client.get(URL, headers={"Range": "bytes=1-3", "If-None-Match": tag}).status_code == 304


@pytest.mark.parametrize("quota_client", ["s3"], indirect=True)
def test_s3_cache_hit_avoids_body(quota_client, monkeypatch):
    client = quota_client
    assert upload(client, "a.bin", b"abc").status_code == 201
    tag = client.head(URL).headers["etag"]
    def forbidden(**kwargs):
        pytest.fail("A matching validator must not open the S3 body")
    monkeypatch.setattr(client.app.state.storage_backend.client, "get_object", forbidden)
    assert client.get(URL, headers={"If-None-Match": tag}).status_code == 304
    assert client.get(URL, headers={"If-Match": '"wrong"'}).status_code == 412


@pytest.mark.parametrize("quota_client", ["s3"], indirect=True)
def test_s3_changed_snapshot_is_rejected_and_body_closed(quota_client, monkeypatch):
    client = quota_client
    assert upload(client, "a.bin", b"abc").status_code == 201
    sdk = client.app.state.storage_backend.client
    get_object = sdk.get_object
    bodies = []
    def changed(**kwargs):
        sdk.put_object(**kwargs, Body=b"xyz", ContentType="application/octet-stream",
                       Metadata={"sha256": hashlib.sha256(b"xyz").hexdigest()})
        result = get_object(**kwargs)
        bodies.append(result["Body"])
        return result
    monkeypatch.setattr(sdk, "get_object", changed)
    assert client.get(URL).status_code == 409
    assert bodies and bodies[0].closed


def test_parser_combines_multiple_headers_and_opaque_commas():
    validators = {"ETag": '"a,b"'}
    headers = Headers(raw=[(b"if-none-match", b'"other"'), (b"if-none-match", b'W/"a,b"')])
    assert precondition_status(headers, validators) == 304


def test_conditional_delete_prevents_stale_write(quota_client):
    client = quota_client
    assert upload(client, "a.bin", b"abc").status_code == 201
    old = client.head(URL).headers["etag"]
    assert upload(client, "a.bin", b"xyz").status_code == 201
    assert client.delete(URL, headers={"If-Match": old}).status_code == 412
    assert client.delete(URL, headers={"If-None-Match": "*"}).status_code == 412
    assert client.get(URL).content == b"xyz"
    current = client.head(URL).headers["etag"]
    assert client.delete(URL, headers={"If-Match": current}).status_code == 204
    assert client.get(URL).status_code == 404


def test_conditional_delete_checks_actual_storage_identity(quota_client, monkeypatch):
    client = quota_client
    assert upload(client, "a.bin", b"abc").status_code == 201
    tag = client.head(URL).headers["etag"]
    if settings.STORAGE_BACKEND == "s3":
        sdk = client.app.state.storage_backend.client
        delete = sdk.delete_object
        def changed(**kwargs):
            sdk.put_object(Bucket=kwargs["Bucket"], Key=kwargs["Key"], Body=b"xyz",
                           ContentType="application/octet-stream",
                           Metadata={"sha256": hashlib.sha256(b"xyz").hexdigest()})
            return delete(**kwargs)
        monkeypatch.setattr(sdk, "delete_object", changed)
    else:
        delete = LocalStorageBackend.delete_content_snapshot
        async def changed(self, folder, subfolder, filename, snapshot):
            from pathlib import Path
            path = Path(snapshot.download.local_path)
            replacement = path.with_name("replacement")
            replacement.write_bytes(b"xyz")
            replacement.replace(path)
            await delete(self, folder, subfolder, filename, snapshot)
        monkeypatch.setattr(LocalStorageBackend, "delete_content_snapshot", changed)
    assert client.delete(URL, headers={"If-Match": tag}).status_code == 412
    assert client.get(URL).content == b"xyz"


@pytest.mark.parametrize("quota_client", ["s3"], indirect=True)
def test_legacy_s3_validators_and_body_closure(quota_client, monkeypatch):
    client = quota_client
    assert upload(client, "a.bin", b"abc").status_code == 201
    sdk = client.app.state.storage_backend.client
    next(iter(sdk.objects.values()))["metadata"].clear()
    get = sdk.get_object
    bodies = []
    def record(**kwargs):
        response = get(**kwargs)
        bodies.append(response["Body"])
        return response
    monkeypatch.setattr(sdk, "get_object", record)
    tag = client.head(URL).headers["etag"]
    assert tag == f'"sha256:{hashlib.sha256(b"abc").hexdigest()}"'
    assert client.get(URL, headers={"If-None-Match": tag}).status_code == 304
    assert client.get(URL).content == b"abc"
    assert len(bodies) == 4 and all(body.closed for body in bodies)


def test_openapi_documents_conditional_headers(client):
    paths = client.get("/api/v1/openapi.json").json()["paths"]
    path = paths["/api/v1/files/{folder}/{subfolder}/{filename}"]
    for method in ("get", "head", "delete"):
        assert "412" in path[method]["responses"]
        assert any(p["name"] == "If-Match" and p["in"] == "header" for p in path[method]["parameters"])
        if method != "delete":
            assert "304" in path[method]["responses"]
