"""Bulk file operations share single-file guards and isolate item failures."""
import asyncio

import pytest
from botocore.exceptions import ReadTimeoutError
from fastapi import HTTPException

from test_storage_quotas import quota_client, upload, usage
from vsem_fms.app.config import settings
from vsem_fms.app.core.api_keys import APIKeyConfig, APIScope, hash_api_key
from vsem_fms.app.core.bulk import execute_bulk, MAX_BULK_CONCURRENCY
from vsem_fms.app.exceptions.file_exceptions import StorageUnavailableError
from vsem_fms.app.services.file_service import FileService

ROOT = "/api/v1/files"


def location(name, folder="other", subfolder="one"):
    return {"folder": folder, "subfolder": subfolder, "filename": name}


def transfer(source, destination, **kwargs):
    return {"source": source, "destination": destination, **kwargs}


def bulk(client, action, items, **kwargs):
    return client.post(f"{ROOT}/bulk-{action}", json={"items": items}, **kwargs)


def result_codes(response):
    assert response.status_code == 200, response.text
    result = response.json()
    codes = [item["status_code"] for item in result["results"]]
    assert [item["index"] for item in result["results"]] == list(range(len(codes)))
    assert result["succeeded"] == sum(200 <= code < 300 for code in codes)
    assert result["failed"] == len(codes) - result["succeeded"]
    return codes


def seed(c, name, content=b"abc", folder="other"):
    assert upload(c, name, content, folder=folder).status_code == 201


def test_bulk_delete_mixed_results_and_duplicate_order(quota_client):
    c = quota_client
    seed(c, "a.bin")
    seed(c, "b.bin")
    response = bulk(c, "delete", [location("a.bin"), location("missing.bin"), location("a.bin"), location("b.bin")])
    assert result_codes(response) == [204, 404, 404, 204]
    assert response.json()["results"][0] == {"index": 0, "status_code": 204, "path": "other/one/a.bin"}
    assert c.get(f"{ROOT}/other/one/a.bin").status_code == 404
    assert c.get(f"{ROOT}/other/one/b.bin").status_code == 404


def test_bulk_copy_chain_conflict_and_overwrite(quota_client):
    c = quota_client
    seed(c, "a.bin", b"original")
    seed(c, "b.bin", b"old")
    a, b, d = (location(name) for name in ("a.bin", "b.bin", "d.bin"))
    response = bulk(c, "copy", [transfer(a, b), transfer(a, b, overwrite=True), transfer(b, d)])
    assert result_codes(response) == [409, 201, 201]
    for name in ("a.bin", "b.bin", "d.bin"):
        assert c.get(f"{ROOT}/other/one/{name}").content == b"original"


def test_bulk_move_chain_and_missing_source(quota_client):
    c = quota_client
    seed(c, "a.bin")
    a, b, d, e = (location(name) for name in ("a.bin", "b.bin", "d.bin", "e.bin"))
    response = bulk(c, "move", [transfer(a, b), transfer(a, e), transfer(b, d)])
    assert result_codes(response) == [201, 404, 201]
    for name in ("a.bin", "b.bin", "e.bin"):
        assert c.get(f"{ROOT}/other/one/{name}").status_code == 404
    assert c.get(f"{ROOT}/other/one/d.bin").content == b"abc"


def test_bulk_copy_shared_quota_and_failure_isolation(quota_client):
    c = quota_client
    seed(c, "a.bin", b"123456")
    seed(c, "b.bin", b"1234")
    a, b = location("a.bin"), location("b.bin")
    response = bulk(c, "copy", [transfer(a, location("a.bin", "customer")),
                                transfer(a, location("extra.bin", "customer")),
                                transfer(b, location("b.bin", "customer"))])
    assert result_codes(response) == [201, 507, 201]
    assert usage(c)["used_bytes"] == 10
    assert c.get(f"{ROOT}/customer/one/extra.bin").status_code == 404


def test_bulk_move_quota_preserves_source(quota_client):
    c = quota_client
    seed(c, "a.bin", b"123456", folder="customer")
    seed(c, "b.bin", b"x")
    result = bulk(c, "move", [transfer(location("a.bin", "customer"), location("new.bin", "customer")),
                              transfer(location("b.bin"), location("moved.bin", "third"))])
    assert result_codes(result) == [507, 201]
    assert c.get(f"{ROOT}/customer/one/a.bin").content == b"123456"
    assert c.get(f"{ROOT}/third/one/moved.bin").content == b"x"


@pytest.mark.parametrize("action,scopes", [
    ("delete", {APIScope.FILES_DELETE}),
    ("copy", {APIScope.FILES_READ, APIScope.FILES_WRITE}),
    ("move", {APIScope.FILES_READ, APIScope.FILES_WRITE, APIScope.FILES_DELETE}),
])
def test_scopes_and_per_item_folder_permissions(client, monkeypatch, action, scopes):
    c = client
    seed(c, "a.bin", folder="allowed")
    seed(c, "a.bin", folder="forbidden")
    monkeypatch.setattr(settings, "API_KEYS", [
        APIKeyConfig(id="limited", name="Limited", secret_hash=hash_api_key("limited"),
                     scopes=scopes, folder_prefix="allowed/one"),
        APIKeyConfig(id="list", name="List", secret_hash=hash_api_key("list"), scopes={APIScope.FILES_LIST}),
    ])
    a, b = location("a.bin", "allowed"), location("a.bin", "forbidden")
    if action == "delete":
        items = [b, a]
        expected = [403, 204]
    else:
        items = [transfer(b, location("b.bin", "allowed")),
                 transfer(a, location("b.bin", "forbidden")),
                 transfer(a, location("b.bin", "allowed"))]
        expected = [403, 403, 201]
    assert bulk(c, action, items, headers={"X-API-Key": "invalid"}).status_code == 401
    assert bulk(c, action, items, headers={"X-API-Key": "list"}).status_code == 403
    assert result_codes(bulk(c, action, items, headers={"X-API-Key": "limited"})) == expected
    assert c.get(f"{ROOT}/forbidden/one/a.bin").content == b"abc"
    assert c.get(f"{ROOT}/forbidden/one/b.bin").status_code == 404


@pytest.mark.parametrize("action", ["delete", "copy", "move"])
@pytest.mark.parametrize("count", [0, 101])
def test_batch_size_validation(client, action, count):
    a, b = location("a.bin"), location("b.bin")
    item = a if action == "delete" else transfer(a, b)
    assert bulk(client, action, [item] * count).status_code == 422


@pytest.mark.parametrize("bad", [location("../a.bin"), location(".upload-secret"), location("a.bin", ".."),
                                 {**location("a.bin"), "extra": True}])
def test_invalid_batch_has_no_side_effects(client, bad):
    seed(client, "a.bin")
    assert bulk(client, "delete", [location("a.bin"), bad]).status_code == 422
    assert client.get(f"{ROOT}/other/one/a.bin").content == b"abc"


@pytest.mark.parametrize("action", ["copy", "move"])
def test_invalid_transfer_has_no_side_effects(client, action):
    seed(client, "a.bin")
    a, b = location("a.bin"), location("b.bin")
    assert bulk(client, action, [transfer(a, b), transfer(a, a)]).status_code == 422
    assert client.get(f"{ROOT}/other/one/b.bin").status_code == 404


def test_rate_limit_counts_batch_as_one_request(client, monkeypatch):
    seed(client, "a.bin")
    monkeypatch.setattr(settings, "API_KEYS", [APIKeyConfig(
        id="bulk-rate", name="Bulk rate", secret_hash=hash_api_key("bulk-rate"),
        scopes={APIScope.FILES_DELETE}, rate_limit_requests_per_minute=1,
    )])
    headers = {"X-API-Key": "bulk-rate"}
    assert result_codes(bulk(client, "delete", [location("a.bin"), location("missing.bin")], headers=headers)) == [204, 404]
    response = bulk(client, "delete", [location("missing.bin")], headers=headers)
    assert response.status_code == 429
    assert int(response.headers["Retry-After"]) > 0


@pytest.mark.parametrize("quota_client", ["s3"], indirect=True)
def test_bulk_move_partial_result_keeps_both_paths(quota_client, monkeypatch):
    c = quota_client
    seed(c, "a.bin")
    sdk = c.app.state.storage_backend.client
    def fail(**kwargs):
        assert kwargs["IfMatch"]
        raise ReadTimeoutError(endpoint_url="https://private.example")
    monkeypatch.setattr(sdk, "delete_object", fail)
    result = bulk(c, "move", [transfer(location("a.bin"), location("b.bin")),
                              transfer(location("missing.bin"), location("c.bin"))])
    assert result_codes(result) == [504, 404]
    item = result.json()["results"][0]
    assert item["destination_saved"] is True
    assert item["path"] == "other/one/b.bin"
    assert "private" not in result.text
    assert c.get(f"{ROOT}/other/one/a.bin").content == c.get(f"{ROOT}/other/one/b.bin").content == b"abc"


def test_backend_and_unexpected_failures_are_isolated(client, monkeypatch):
    async def delete(self, folder, subfolder, filename):
        if filename == "unavailable.bin":
            raise StorageUnavailableError()
        if filename == "unexpected.bin":
            raise RuntimeError("private token")
    monkeypatch.setattr(FileService, "delete_file", delete)
    response = bulk(client, "delete", [location("unavailable.bin"), location("unexpected.bin"), location("ok.bin")])
    assert result_codes(response) == [503, 500, 204]
    assert "private token" not in response.text


@pytest.mark.anyio
async def test_parallelism_bound_and_order():
    active = peak = 0
    completed = set()
    # Item 10 depends on both 0 and 1; item 11 depends on 10.
    folders = [(str(i),) for i in range(10)] + [("0", "1"), ("1", "11")]
    async def operation(i):
        nonlocal active, peak
        if i == 10:
            assert {0, 1} <= completed
        if i == 11:
            assert 10 in completed
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(.01)
        active -= 1
        completed.add(i)
        if i == 0:
            raise HTTPException(409, "Conflict")
        return str(i)
    result = await execute_bulk(list(range(12)), folders=lambda i: folders[i], operation=operation, success_status=201)
    assert peak == MAX_BULK_CONCURRENCY
    assert result.succeeded == 11 and result.failed == 1
    assert [r.index for r in result.results] == list(range(12))
    assert result.results[0].status_code == 409


@pytest.mark.anyio
async def test_cancellation_drains_children():
    started = asyncio.Event()
    finished = []
    async def operation(i):
        started.set()
        try:
            await asyncio.sleep(10)
        finally:
            finished.append(i)
        return str(i)
    task = asyncio.create_task(execute_bulk([0, 1], folders=lambda i: (str(i),), operation=operation, success_status=201))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sorted(finished) == [0, 1]


def test_openapi_bulk_contract(client):
    schema = client.app.openapi()
    for action in ("delete", "copy", "move"):
        operation = schema["paths"][f"{ROOT}/bulk-{action}"]["post"]
        assert {"200", "401", "403", "422", "429"} <= set(operation["responses"])
        request = schema["components"]["schemas"][f"Bulk{action.title()}Request"]
        assert request["properties"]["items"]["maxItems"] == 100
        assert request["properties"]["items"]["minItems"] == 1


def test_maximum_batch_size_and_all_failed_response(client, monkeypatch):
    async def missing(self, folder, subfolder, filename):
        from vsem_fms.app.exceptions.file_exceptions import FileNotFound
        raise FileNotFound(folder, subfolder, filename)
    monkeypatch.setattr(FileService, "delete_file", missing)
    response = bulk(client, "delete", [location(f"{i}.bin") for i in range(100)])
    assert result_codes(response) == [404] * 100
    assert response.json()["failed"] == 100
