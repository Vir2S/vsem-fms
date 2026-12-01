"""Opt-in integration tests against an isolated, real MinIO server."""

import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from uuid import uuid4

import anyio
import boto3
import pytest
from botocore.config import Config
from fastapi.testclient import TestClient

from vsem_fms.app.config import settings
from vsem_fms.app.main import app
from vsem_fms.app.storage import s3

pytestmark = [
    pytest.mark.s3_integration,
    pytest.mark.skipif(
        os.environ.get("FMS_S3_INTEGRATION") != "1",
        reason="Set FMS_S3_INTEGRATION=1 to run against local MinIO",
    ),
]

MIB = 1024 * 1024
FOLDER = "integration"
SUBFOLDER = "files"
FILES_URL = f"/api/v1/files/{FOLDER}/{SUBFOLDER}"


@pytest.fixture
def minio_client(monkeypatch):
    """Provision a fresh bucket and restore settings after every test."""
    endpoint = os.environ["FMS_S3_TEST_ENDPOINT"]
    parsed = urlsplit(endpoint)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail("Integration tests require a loopback HTTP endpoint, never production S3")
    access_key = os.environ["FMS_S3_TEST_ACCESS_KEY"]
    secret_key = os.environ["FMS_S3_TEST_SECRET_KEY"]
    bucket = f"fms-test-{uuid4().hex}"
    client = boto3.client(
        "s3", endpoint_url=endpoint, region_name="us-east-1",
        aws_access_key_id=access_key, aws_secret_access_key=secret_key,
        config=Config(s3={"addressing_style": "path"}, connect_timeout=5,
                      read_timeout=15, retries={"total_max_attempts": 1}),
    )
    try:
        client.create_bucket(Bucket=bucket)
        try:
            for name, value in {
                "STORAGE_BACKEND": "s3", "S3_ENDPOINT_URL": endpoint,
                "S3_REGION": "us-east-1", "S3_BUCKET": bucket,
                "S3_ACCESS_KEY": access_key, "S3_SECRET_KEY": secret_key,
                "S3_SESSION_TOKEN": None, "S3_PREFIX": "integration",
                "S3_ADDRESSING_STYLE": "path", "S3_MULTIPART_THRESHOLD_MB": 5,
                "S3_MULTIPART_CHUNK_SIZE_MB": 5, "S3_DOWNLOAD_CHUNK_SIZE_KB": 64,
                "S3_CONNECT_TIMEOUT_SECONDS": 5, "S3_READ_TIMEOUT_SECONDS": 15,
                "S3_MAX_ATTEMPTS": 1, "MAX_FILE_SIZE_MB": 16,
                "API_KEY": "integration-api-key-0123456789", "API_KEYS": [],
            }.items():
                monkeypatch.setattr(settings, name, value)
            with TestClient(app) as http:
                http.headers.update({"X-API-Key": settings.API_KEY})
                yield http, client, bucket
        finally:
            # Abort unfinished uploads and delete only this test's random bucket.
            for page in client.get_paginator("list_multipart_uploads").paginate(Bucket=bucket):
                for item in page.get("Uploads", []):
                    client.abort_multipart_upload(Bucket=bucket, Key=item["Key"], UploadId=item["UploadId"])
            for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket):
                objects = [{"Key": item["Key"]} for item in page.get("Contents", [])]
                if objects:
                    result = client.delete_objects(Bucket=bucket, Delete={"Objects": objects})
                    assert not result.get("Errors"), "Test bucket cleanup failed"
            client.delete_bucket(Bucket=bucket)
    finally:
        client.close()


def upload(http, name, content, *, overwrite=True, folder=FOLDER):
    return http.post(
        "/api/v1/files",
        data={"folder": folder, "subfolder": SUBFOLDER, "overwrite": str(overwrite).lower()},
        files={"file": (name, content, "application/octet-stream")},
    )


def object_key(name):
    return f"integration/{hashlib.sha256(FOLDER.encode()).hexdigest()}/{hashlib.sha256(SUBFOLDER.encode()).hexdigest()}/{name}"


def assert_metadata(http, name, content):
    digest = hashlib.sha256(content).hexdigest()
    result = http.get(f"{FILES_URL}/{name}/metadata")
    assert result.status_code == 200, result.text
    assert result.json()["sha256"] == digest
    assert result.json()["size"] == len(content)
    head = http.head(f"{FILES_URL}/{name}")
    assert head.status_code == 200
    assert head.headers["x-checksum-sha256"] == digest
    assert head.headers["content-length"] == str(len(content))
    assert head.content == b""


@pytest.mark.parametrize("size", [127, 6 * MIB], ids=["put", "multipart"])
def test_real_s3_round_trip(minio_client, size):
    http, sdk, bucket = minio_client
    content = (b"\x00\xffabc123" * (size // 8 + 1))[:size]
    name = "payload.bin"
    result = upload(http, name, content, overwrite=False)
    assert result.status_code == 201, result.text
    stored = sdk.head_object(Bucket=bucket, Key=object_key(name))
    assert stored["Metadata"]["sha256"] == hashlib.sha256(content).hexdigest()
    if size > 5 * MIB:
        assert stored["ETag"].strip('"').endswith("-2")
    assert_metadata(http, name, content)
    downloaded = http.get(f"{FILES_URL}/{name}")
    assert downloaded.status_code == 200
    assert downloaded.content == content
    assert http.get(FILES_URL).json() == {"files": [name]}
    assert http.delete(f"{FILES_URL}/{name}").status_code == 204
    assert http.get(f"{FILES_URL}/{name}").status_code == 404


@pytest.mark.parametrize("size", [127, 6 * MIB], ids=["put", "multipart"])
def test_conditional_write_preserves_existing_object(minio_client, monkeypatch, size):
    http, sdk, bucket = minio_client
    name = "protected.bin"
    assert upload(http, name, b"original").status_code == 201
    assert upload(http, name, b"replacement", overwrite=False).status_code == 409

    async def stale_exists(self, key):
        return False

    # Simulate a competing writer between HEAD and the conditional S3 write.
    # The actual PUT/CompleteMultipartUpload must reject the overwrite.
    monkeypatch.setattr(s3.S3StorageBackend, "_object_exists", stale_exists)
    response = upload(http, name, b"x" * size, overwrite=False)
    assert response.status_code == 409, response.text
    assert http.get(f"{FILES_URL}/{name}").content == b"original"
    assert_metadata(http, name, b"original")
    assert not sdk.list_multipart_uploads(Bucket=bucket).get("Uploads")


def test_concurrent_overwrites_keep_checksum_consistent(minio_client):
    http, sdk, bucket = minio_client
    name = "race.bin"
    payloads = [b"a" * (6 * MIB), b"b" * (6 * MIB + 7)]
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda content: upload(http, name, content), payloads))
    assert all(result.status_code == 201 for result in results), [result.text for result in results]
    stored = http.get(f"{FILES_URL}/{name}")
    assert stored.status_code == 200
    assert stored.content in payloads
    assert_metadata(http, name, stored.content)
    assert sdk.head_object(Bucket=bucket, Key=object_key(name))["Metadata"]["sha256"] == hashlib.sha256(stored.content).hexdigest()


def test_cursor_listing_and_metadata(minio_client):
    http, _, _ = minio_client
    for name in ("c.bin", "a.bin", "b.bin"):
        assert upload(http, name, name.encode()).status_code == 201
    assert upload(http, "other.bin", b"other", folder="other").status_code == 201
    for suffix in ("", "/metadata"):
        first = http.get(FILES_URL + suffix, params={"limit": 2})
        assert first.status_code == 200, first.text
        page = first.json()
        assert page["has_more"] is True
        second = http.get(FILES_URL + suffix, params={"limit": 2, "cursor": page["next_cursor"]})
        assert second.status_code == 200, second.text
        last = second.json()
        assert last["has_more"] is False and last["next_cursor"] is None
        items = page["files"] + last["files"]
        if suffix:
            assert [item["filename"] for item in items] == ["a.bin", "b.bin", "c.bin"]
            for item in items:
                assert item["sha256"] == hashlib.sha256(item["filename"].encode()).hexdigest()
        else:
            assert items == ["a.bin", "b.bin", "c.bin"]


def test_legacy_checksum_ignores_stale_tag(minio_client):
    http, sdk, bucket = minio_client
    name = "legacy.bin"
    content = b"legacy bytes"
    sdk.put_object(Bucket=bucket, Key=object_key(name), Body=content,
                   ContentType="application/octet-stream", Tagging="sha256=" + "0" * 64)
    assert_metadata(http, name, content)


def test_retention_uses_prefix_and_age(minio_client, monkeypatch):
    http, sdk, bucket = minio_client
    assert upload(http, "expired.bin", b"expired").status_code == 201
    sdk.put_object(Bucket=bucket, Key="unrelated/keep.bin", Body=b"keep")
    monkeypatch.setattr(settings, "MAX_FILE_AGE_HOURS", 1)
    backend = app.state.storage_backend
    assert anyio.run(backend.cleanup_old_files) == 0
    assert http.get(f"{FILES_URL}/expired.bin").status_code == 200

    class ClockType(type):
        def __instancecheck__(cls, value):
            return isinstance(value, datetime)

    class FutureClock(datetime, metaclass=ClockType):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(hours=2)

    # Advance only the backend clock, avoiding real sleeps or changing MinIO time.
    monkeypatch.setattr(s3, "datetime", FutureClock)
    assert anyio.run(backend.cleanup_old_files) == 1
    assert http.get(f"{FILES_URL}/expired.bin").status_code == 404
    assert sdk.head_object(Bucket=bucket, Key="unrelated/keep.bin")["ContentLength"] == 4


def test_oversized_overwrite_preserves_object(minio_client, monkeypatch):
    http, sdk, bucket = minio_client
    name = "limited.bin"
    assert upload(http, name, b"original").status_code == 201
    monkeypatch.setattr(settings, "MAX_FILE_SIZE_MB", 5)
    result = upload(http, name, b"x" * (6 * MIB))
    assert result.status_code == 400, result.text
    assert http.get(f"{FILES_URL}/{name}").content == b"original"
    assert not sdk.list_multipart_uploads(Bucket=bucket).get("Uploads")


def test_real_s3_readiness_recovers_after_bucket_recreation(minio_client):
    http, sdk, bucket = minio_client
    assert http.get("/api/v1/health/live").status_code == 200
    assert http.get("/api/v1/health/ready").json() == {"status": "ready"}
    sdk.delete_bucket(Bucket=bucket)
    try:
        assert http.get("/api/v1/health/live").status_code == 200
        result = http.get("/api/v1/health/ready")
        assert result.status_code == 503
        assert result.json() == {"status": "not_ready"}
    finally:
        sdk.create_bucket(Bucket=bucket)
    assert http.get("/api/v1/health/ready").json() == {"status": "ready"}


def test_real_s3_folder_quota(minio_client, monkeypatch):
    http, sdk, bucket = minio_client
    monkeypatch.setattr(settings, "STORAGE_FOLDER_QUOTAS_BYTES", {FOLDER: 6 * MIB})
    assert upload(http, "large.bin", b"x" * (6 * MIB)).status_code == 201
    assert upload(http, "extra.bin", b"x").status_code == 507
    assert upload(http, "large.bin", b"small").status_code == 201
    assert http.get(f"/api/v1/quotas/{FOLDER}").json()["used_bytes"] == 5
    assert http.delete(f"{FILES_URL}/large.bin").status_code == 204
    assert http.get(f"/api/v1/quotas/{FOLDER}").json()["used_bytes"] == 0


def test_real_s3_multipart_copy(minio_client, monkeypatch):
    http, sdk, bucket = minio_client
    content = b"x" * (5 * MIB + 1)
    assert upload(http, "source.bin", content).status_code == 201
    body = {
        "source": {"folder": FOLDER, "subfolder": SUBFOLDER, "filename": "source.bin"},
        "destination": {"folder": FOLDER, "subfolder": SUBFOLDER, "filename": "copy.bin"},
    }
    monkeypatch.setattr(settings, "STORAGE_FOLDER_QUOTAS_BYTES", {FOLDER: 2 * len(content)})
    response = http.post("/api/v1/files/copy", json=body)
    assert response.status_code == 201, response.text
    assert_metadata(http, "copy.bin", content)
    assert http.get(f"{FILES_URL}/source.bin").content == content
    assert http.get(f"{FILES_URL}/copy.bin").content == content
    assert http.post("/api/v1/files/copy", json=body).status_code == 409
    body["destination"]["filename"] = "extra.bin"
    assert http.post("/api/v1/files/copy", json=body).status_code == 507
    assert not sdk.list_multipart_uploads(Bucket=bucket).get("Uploads")


def test_real_s3_multipart_move(minio_client):
    http, sdk, bucket = minio_client
    content = b"m" * (5 * MIB + 1)
    assert upload(http, "source.bin", content).status_code == 201
    body = {
        "source": {"folder": FOLDER, "subfolder": SUBFOLDER, "filename": "source.bin"},
        "destination": {"folder": FOLDER, "subfolder": SUBFOLDER, "filename": "moved.bin"},
    }
    result = http.post("/api/v1/files/move", json=body)
    assert result.status_code == 201, result.text
    assert http.get(f"{FILES_URL}/source.bin").status_code == 404
    assert http.get(f"{FILES_URL}/moved.bin").content == content
    assert_metadata(http, "moved.bin", content)


def test_real_s3_move_rejects_stale_etag(minio_client, monkeypatch):
    http, sdk, bucket = minio_client
    assert upload(http, "source.bin", b"original").status_code == 201
    backend = app.state.storage_backend
    delete = backend.client.delete_object

    def replace_before_delete(**kwargs):
        assert kwargs.get("IfMatch")
        sdk.put_object(Bucket=bucket, Key=object_key("source.bin"), Body=b"replacement")
        return delete(**kwargs)

    monkeypatch.setattr(backend.client, "delete_object", replace_before_delete)
    result = http.post("/api/v1/files/move", json={
        "source": {"folder": FOLDER, "subfolder": SUBFOLDER, "filename": "source.bin"},
        "destination": {"folder": FOLDER, "subfolder": SUBFOLDER, "filename": "moved.bin"},
    })
    assert result.status_code == 409, result.text
    assert http.get(f"{FILES_URL}/source.bin").content == b"replacement"
    assert http.get(f"{FILES_URL}/moved.bin").content == b"original"


def test_real_s3_rename_roundtrip(minio_client):
    http, sdk, bucket = minio_client
    content = b"rename" * MIB
    assert upload(http, "source.bin", content).status_code == 201
    body = {
        "source": {"folder": FOLDER, "subfolder": SUBFOLDER, "filename": "source.bin"},
        "new_filename": "renamed.bin",
    }
    result = http.post("/api/v1/files/rename", json=body)
    assert result.status_code == 201, result.text
    assert result.json()["path"] == f"{FOLDER}/{SUBFOLDER}/renamed.bin"
    assert http.get(f"{FILES_URL}/source.bin").status_code == 404
    assert http.get(f"{FILES_URL}/renamed.bin").content == content
    assert_metadata(http, "renamed.bin", content)


def test_real_s3_bulk_operations(minio_client):
    http, sdk, bucket = minio_client
    content = b"bulk" * (2 * MIB)
    assert upload(http, "source.bin", content).status_code == 201

    def location(name):
        return {"folder": FOLDER, "subfolder": SUBFOLDER, "filename": name}

    source, copied, moved, missing = [location(name) for name in (
        "source.bin", "copied.bin", "moved.bin", "missing.bin",
    )]
    result = http.post("/api/v1/files/bulk-copy", json={"items": [
        {"source": source, "destination": copied},
        {"source": source, "destination": copied},
    ]})
    assert result.status_code == 200, result.text
    assert [item["status_code"] for item in result.json()["results"]] == [201, 409]
    assert_metadata(http, "copied.bin", content)
    result = http.post("/api/v1/files/bulk-move", json={"items": [
        {"source": copied, "destination": moved},
        {"source": missing, "destination": copied},
    ]})
    assert result.status_code == 200, result.text
    assert [item["status_code"] for item in result.json()["results"]] == [201, 404]
    assert http.get(f"{FILES_URL}/copied.bin").status_code == 404
    assert_metadata(http, "moved.bin", content)
    result = http.post("/api/v1/files/bulk-delete", json={"items": [source, moved, missing]})
    assert result.status_code == 200, result.text
    assert [item["status_code"] for item in result.json()["results"]] == [204, 204, 404]
    assert http.get(f"{FILES_URL}/source.bin").status_code == 404
    assert http.get(f"{FILES_URL}/moved.bin").status_code == 404
    assert not sdk.list_multipart_uploads(Bucket=bucket).get("Uploads")


def test_real_s3_folder_management(minio_client):
    http, sdk, bucket = minio_client
    assert upload(http, "source.bin", b"1234").status_code == 201
    assert upload(http, "second.bin", b"12", folder="other").status_code == 201
    assert http.post("/api/v1/files", data={"folder": FOLDER, "subfolder": "sibling"},
                     files={"file": ("extra.bin", b"extra", "application/octet-stream")}).status_code == 201
    root = "/api/v1/folders"
    result = http.get(f"{root}/{FOLDER}")
    assert result.status_code == 200, result.text
    assert result.json()["file_count"] == 2
    assert result.json()["used_bytes"] == 9
    assert len(result.json()["subfolders"]) == 2
    assert len(http.get(root).json()["folders"]) == 2
    assert http.delete(f"{root}/{FOLDER}").status_code == 422
    result = http.delete(f"{root}/{FOLDER}/{SUBFOLDER}?confirm=true")
    assert result.status_code == 200, result.text
    assert result.json() == {"deleted_count": 1}
    assert http.get(f"{FILES_URL}/source.bin").status_code == 404
    result = http.delete(f"{root}/{FOLDER}?confirm=true")
    assert result.status_code == 200, result.text
    assert result.json() == {"deleted_count": 1}
    assert http.get(f"{root}/{FOLDER}").status_code == 404
    assert http.get(f"{root}/other").json()["file_count"] == 1


def test_real_s3_folder_delete_rejects_stale_etag(minio_client, monkeypatch):
    http, sdk, bucket = minio_client
    assert upload(http, "source.bin", b"original").status_code == 201
    backend = app.state.storage_backend
    delete = backend.client.delete_object

    def replace_before_delete(**kwargs):
        assert kwargs.get("IfMatch") and kwargs["IfMatch"] != "*"
        sdk.put_object(Bucket=bucket, Key=object_key("source.bin"), Body=b"replacement")
        return delete(**kwargs)

    monkeypatch.setattr(backend.client, "delete_object", replace_before_delete)
    result = http.delete(f"/api/v1/folders/{FOLDER}?confirm=true")
    assert result.status_code == 409, result.text
    assert result.json()["detail"]["deleted_count"] == 0
    assert http.get(f"{FILES_URL}/source.bin").content == b"replacement"


@pytest.mark.parametrize("size", [17, 6 * MIB], ids=["put", "multipart"])
def test_real_s3_custom_metadata(minio_client, size):
    http, sdk, bucket = minio_client
    data = b"x" * size
    name = "attributes.bin"
    assert upload(http, name, data).status_code == 201
    key = object_key(name)
    sdk.put_object_tagging(Bucket=bucket, Key=key, Tagging={"TagSet": [{"Key": "external", "Value": "keep"}]})
    url = f"{FILES_URL}/{name}/metadata"
    value = {"owner": "Клієнт", "type": "invoice"}
    result = http.put(url, json={"custom_metadata": value})
    assert result.status_code == 200, result.text
    assert http.get(url).json()["custom_metadata"] == value
    assert_metadata(http, name, data)
    assert sdk.get_object_tagging(Bucket=bucket, Key=key)["TagSet"] == [{"Key": "external", "Value": "keep"}]
    assert http.get(f"{FILES_URL}/{name}").content == data
    result = http.put(url, json={"custom_metadata": {}})
    assert result.status_code == 200, result.text
    assert http.get(url).json()["custom_metadata"] == {}
    assert not sdk.list_multipart_uploads(Bucket=bucket).get("Uploads")


def test_real_s3_conditional_requests(minio_client):
    http, sdk, bucket = minio_client
    name = "conditional.bin"
    url = f"{FILES_URL}/{name}"
    assert upload(http, name, b"original").status_code == 201
    initial = http.get(url)
    assert initial.content == b"original"
    tag = initial.headers["etag"]
    assert http.head(url).headers["etag"] == tag
    assert http.get(url, headers={"If-None-Match": tag}).status_code == 304
    assert upload(http, name, b"replacement").status_code == 201
    assert http.delete(url, headers={"If-Match": tag}).status_code == 412
    current = http.get(url)
    assert current.content == b"replacement"
    assert http.delete(url, headers={"If-Match": current.headers["etag"]}).status_code == 204
    assert http.get(url).status_code == 404
