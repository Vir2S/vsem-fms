# VSEM FMS

VSEM FMS is an asynchronous file management service built with FastAPI and AnyIO. It provides API-key protected upload, listing, retrieval, and deletion of files while keeping logical folder identifiers separate from the internal storage layout.

## Requirements

- Python 3.11+
- pip
- Docker is optional

## Local setup

From the repository root:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Configure authentication in `.env` before starting the service. Existing deployments can keep using the legacy `API_KEY`; new deployments should prefer the hashed `API_KEYS` registry described below. The application refuses to start if neither mechanism is configured.

```env
API_KEY=replace-with-a-long-random-secret
API_KEYS=[]
STORAGE_BACKEND=local
STORAGE_PATH=./storage
MAX_FILE_SIZE_MB=100
MIN_FREE_DISK_SPACE_MB=1024
MAX_FILE_AGE_HOURS=168
CLEANUP_INTERVAL_SECONDS=3600
LOG_LEVEL=INFO
LOG_FORMAT=json
LOG_DIR=./logs
SERVER_HOST=0.0.0.0
SERVER_PORT=5000
```

`MAX_FILE_SIZE` is still accepted as a backward-compatible alias for `MAX_FILE_SIZE_MB` when upgrading from v1.0.0.

Start the application:

```bash
python -m vsem_fms.app.main
```

Alternatively:

```bash
uvicorn vsem_fms.app.main:app --host 0.0.0.0 --port 5000
```

OpenAPI documentation is available at `http://localhost:5000/api/v1/docs`.

## Request tracing and structured logs

Every HTTP response includes an `X-Request-ID` header. If the client sends its own `X-Request-ID` (up to 128 characters), VSEM FMS preserves it; otherwise the server generates a UUID. The same ID is attached to logs emitted while handling that request.

`LOG_FORMAT=json` (default) writes structured JSON logs to stdout and `app.log`. Set `LOG_FORMAT=text` for human-readable local logs. Request completion events include the HTTP method, path, status code, duration in milliseconds, client IP, request ID, and authenticated API client identity when available.

## API authentication

Protected endpoints require the `X-API-Key` header. The `/api/v1/ping` health endpoint remains public.

The legacy `API_KEY` setting is still supported and is treated as an unrestricted admin credential so existing deployments continue to work. For multiple clients, use `API_KEYS`, which stores only SHA-256 hashes and supports per-key permissions, revocation, and logical-folder restrictions. Both mechanisms may coexist during a rotation or migration.

Generate a new high-entropy credential and its server-side hash:

```bash
python -m vsem_fms.commands.hash_api_key --generate
```

The command prints the client secret once and its SHA-256 hash. Give the `secret` to the client and store only the `sha256` value in the server registry:

```env
API_KEYS='[{"id":"crm-prod","name":"CRM production","secret_hash":"<64-char-sha256>","enabled":true,"scopes":["files:read","files:write","files:list"],"folder_prefix":"crm/*"}]'
```

Available scopes are:

- `files:read` — download files, read JSON content, metadata, and `HEAD` headers
- `files:write` — upload or overwrite files
- `files:delete` — delete files
- `files:list` — list filenames and metadata
- `admin` — grants every operation scope

`folder_prefix` is optional. A value such as `crm` or `crm/*` grants access to every subfolder under the logical `crm` folder; `crm/contracts` grants access only to that exact folder/subfolder pair. Omit it for unrestricted folder access. A valid key without the required scope or folder permission receives `403 Forbidden`; missing, unknown, or disabled credentials receive `401 Unauthorized`.

Disable one credential with `"enabled": false` without affecting any other client. Request completion logs include `api_client_id` and `api_client_name`, making authenticated activity attributable to a specific integration.

```bash
curl -H "X-API-Key: <client-secret>" \
  http://localhost:5000/api/v1/files/crm/contracts
```

## File API

| Method | Endpoint | Description |
| --- | --- | --- |
| `POST` | `/api/v1/files` | Upload a file using multipart form data |
| `GET` | `/api/v1/files/{folder}/{subfolder}` | List logical filenames |
| `GET` | `/api/v1/files/{folder}/{subfolder}/metadata` | List file metadata |
| `GET` | `/api/v1/files/{folder}/{subfolder}/{filename}` | Retrieve a file |
| `HEAD` | `/api/v1/files/{folder}/{subfolder}/{filename}` | Retrieve file metadata as headers |
| `GET` | `/api/v1/files/{folder}/{subfolder}/{filename}/metadata` | Retrieve file metadata as JSON |
| `DELETE` | `/api/v1/files/{folder}/{subfolder}/{filename}` | Delete a file |

### Upload

```bash
curl -X POST http://localhost:5000/api/v1/files \
  -H "X-API-Key: replace-with-a-long-random-secret" \
  -F "folder=user-1" \
  -F "subfolder=project-1" \
  -F "overwrite=true" \
  -F "file=@example.txt"
```

Example response:

```json
{
  "message": "File uploaded successfully.",
  "path": "user-1/project-1/example.txt"
}
```

The response contains a logical path only. Internal filesystem paths are never returned by the API.

### Retrieval behavior

UTF-8 files with `.txt`, `.csv`, `.md`, `.json`, or `.xml` extensions are returned as JSON containing `filename` and `content`. All other extensions are streamed from the configured storage backend as downloads. Unknown extensions use `application/octet-stream` when no MIME type can be inferred.

Metadata responses expose `filename`, `size`, `content_type`, `modified_at` (UTC), and a streaming-computed `sha256`. `HEAD` returns the same essential metadata through standard headers plus `ETag` and `X-Checksum-SHA256`, without a response body. The original filename-only list endpoint is unchanged for backward compatibility.

### Cursor pagination

Filename and metadata listings support opt-in cursor pagination with `limit` and `cursor` query parameters. Existing requests without either parameter keep the legacy response shape unchanged.

```bash
curl -H "X-API-Key: replace-with-a-long-random-secret" \
  "http://localhost:5000/api/v1/files/user-1/project-1?limit=100"
```

A paginated response includes `has_more` and `next_cursor`:

```json
{
  "files": ["a.txt", "b.txt"],
  "has_more": true,
  "next_cursor": "djEAYi50eHQ"
}
```

Pass `next_cursor` back as the next request's `cursor`. Cursors are opaque and remain usable if the last file from the previous page is deleted between requests. `limit` accepts values from 1 to 500; when only `cursor` is supplied, the page size defaults to 100.

Metadata pagination uses the same parameters and calculates SHA-256 only for files included in the returned page.

### Storage backend architecture

The API/service layer depends on a `StorageBackend` contract rather than directly on a storage implementation. `LocalStorageBackend` remains the default and preserves the existing on-disk format and legacy v1.0.0 compatibility. `S3StorageBackend` implements the same contract for AWS S3 and S3-compatible providers, so switching backends does not change the public HTTP API.

Select the backend with:

```env
STORAGE_BACKEND=local
```

or:

```env
STORAGE_BACKEND=s3
S3_BUCKET=my-fms-bucket
```

### S3-compatible storage

The S3 backend supports AWS S3 plus providers exposing the standard S3 API, including Hetzner Object Storage, MinIO, and Cloudflare R2. `S3_ENDPOINT_URL` is optional for AWS and should be set for custom S3-compatible endpoints.

A minimal AWS configuration can rely on the normal AWS credential chain (environment variables, shared credentials, IAM role, or workload identity):

```env
STORAGE_BACKEND=s3
S3_BUCKET=my-fms-bucket
S3_REGION=eu-central-1
S3_PREFIX=vsem-fms
```

For an S3-compatible provider with static credentials:

```env
STORAGE_BACKEND=s3
S3_ENDPOINT_URL=https://<provider-endpoint>
S3_REGION=eu-central
S3_BUCKET=my-fms-bucket
S3_ACCESS_KEY=<access-key>
S3_SECRET_KEY=<secret-key>
S3_PREFIX=vsem-fms
S3_ADDRESSING_STYLE=auto
S3_VERIFY_SSL=true
```

`S3_ACCESS_KEY` and `S3_SECRET_KEY` must be configured together. Leave both unset when using the AWS default credential chain. `S3_ADDRESSING_STYLE` accepts `auto`, `path`, or `virtual`; `path` is useful for some MinIO deployments.

Uploads smaller than `S3_MULTIPART_THRESHOLD_MB` use a regular object PUT. Larger uploads use multipart upload with `S3_MULTIPART_CHUNK_SIZE_MB` parts, keep memory usage bounded, enforce the same `MAX_FILE_SIZE_MB` limit, and abort an incomplete multipart upload when validation or transfer fails. `overwrite=false` uses S3 conditional writes (`If-None-Match: *`) so a concurrent writer cannot silently replace an object between the existence check and commit. Binary downloads stream directly from the remote object body instead of loading the complete object into RAM.

The S3 object layout hashes logical folder and subfolder identifiers with SHA-256 before building object keys. Filenames remain logical so deterministic listing and cursor pagination still work. New objects store the SHA-256 digest in S3 user metadata (`x-amz-meta-sha256`) at creation, atomically with the object contents. Multipart uploads pre-hash the spooled upload before initiation and verify the digest during transfer before completion. This requires an additional read of the data beyond the initial buffer, but does not load the entire file into memory. Metadata requests use the digest from `HeadObject` without downloading new objects. Legacy objects with only the old SHA-256 tag (or objects without valid checksum metadata) are hashed from a single streamed `GetObject` response, including its size, content type, and modification time. Old tags are deliberately ignored because they may contain stale checksums. No bucket migration or object-tagging permissions are required for the new implementation. The fallback reads the full object and may increase latency and storage traffic for legacy files. FMS assumes that writers with direct bucket access do not supply false checksum metadata.

S3 listing uses the provider's lexicographic object ordering and `StartAfter` semantics for cursor pages instead of scanning the entire logical folder. The cleanup worker also works with S3 and deletes expired objects under `S3_PREFIX`.

Relevant settings:

```env
S3_MULTIPART_THRESHOLD_MB=8
S3_MULTIPART_CHUNK_SIZE_MB=8
S3_DOWNLOAD_CHUNK_SIZE_KB=1024
S3_MAX_POOL_CONNECTIONS=32
S3_CONNECT_TIMEOUT_SECONDS=5
S3_READ_TIMEOUT_SECONDS=60
S3_MAX_ATTEMPTS=3
```

The API shares one S3 SDK client and HTTP connection pool per application worker. The cleanup process owns a separate client. Both close their owned pools on graceful shutdown. `S3_MAX_POOL_CONNECTIONS` controls the number of connections retained in each SDK pool (default: 32); it is not a concurrency or rate limit. Changes to S3 settings require restarting the affected processes. ASGI hosts must run application lifespan events when S3 is enabled.

S3 requests use the SDK standard retry policy with at most `S3_MAX_ATTEMPTS` attempts (including the initial request). Connection and socket read timeouts are per attempt, not an overall request deadline. No additional application-level upload retries are performed. Before response headers are sent, remote storage failures return a sanitized JSON `detail`:

| HTTP status | Meaning |
| --- | --- |
| 502 | Upstream request rejected or failed (including storage credentials, missing bucket, or TLS errors). |
| 503 | Storage temporarily unavailable, network failure, throttling, or upstream service error. |
| 504 | Connection/read timeout or upstream timeout. |
| 409 | Existing file with `overwrite=false`, or concurrent conditional-write conflict. |

Existing missing-object and folder errors remain `404`; FMS authentication and authorization remain `401` and `403`. A provider-side authorization error is not a client API-key error. A provider that returns a generic `404` for `HeadObject` may not distinguish missing buckets from missing objects. If a streamed binary download fails after headers are sent, the transfer is interrupted and the response body is closed; its HTTP status cannot be changed retroactively. Clients should verify the received length or checksum. A timed-out write may have committed remotely, so verify metadata before retrying a write. Multipart abort is best-effort; configure bucket lifecycle rules to expire abandoned multipart uploads. Cleanup reports partial batch failures and retries remaining expired objects in later cycles.

`MIN_FREE_DISK_SPACE_MB` protects only the local filesystem backend and is ignored by S3 storage.

### Storage behavior

Folder and subfolder identifiers are hashed internally. Starting with v1.0.1, filenames are stored using their validated original names so listing can return meaningful logical filenames. Read and delete operations remain compatible with hashed filenames created by v1.0.0.

Uploads are first written to a temporary file and committed atomically only after size validation succeeds. A failed overwrite therefore does not destroy the previous valid file.

## Docker Compose

Create the runtime environment file and configure either a legacy key or the scoped key registry:

```bash
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

For the legacy mode, put the generated value into `API_KEY`. For scoped multi-key mode, use the generator and `API_KEYS` registry above. Then start the service from the repository root:

```bash
docker compose up -d --build
```

Check status and logs:

```bash
docker compose ps
docker compose logs -f vsem-fms
```

Logs are bind-mounted to `./logs`. With `STORAGE_BACKEND=local`, files are bind-mounted to `./storage`; with `STORAGE_BACKEND=s3`, that storage mount is unused and file data lives in the configured bucket. A dedicated cleanup service periodically removes files or objects older than `MAX_FILE_AGE_HOURS`. Local uploads preserve at least `MIN_FREE_DISK_SPACE_MB` of free disk space. The image health check uses `/api/v1/ping`, and the service restarts automatically unless it is explicitly stopped.

Stop the service:

```bash
docker compose down
```

## Docker

Build from the repository root:

```bash
docker build -f vsem_fms/Dockerfile -t vsem-fms .
```

Run:

```bash
docker run --rm -p 5000:5000 \
  -e API_KEY='replace-with-a-long-random-secret' \
  -e SERVER_HOST=0.0.0.0 \
  -e SERVER_PORT=5000 \
  -v "$(pwd)/storage:/app/storage" \
  vsem-fms
```

The production entrypoint does not enable Uvicorn reload mode.

## Tests

Install development dependencies and run the suite:

```bash
pip install -r requirements-dev.txt
pytest -q
```

The test suite covers the complete upload/list/get/delete flow, failed overwrite data preservation, `overwrite=false`, arbitrary binary downloads, legacy hashed-file compatibility, scoped multi-key authentication, folder restrictions, disabled-key rejection, audit identity, local and S3 cleanup, S3 streaming/multipart uploads, S3 metadata/checksums, cursor pagination, route-safe folder validation, and legacy configuration compatibility.

### Real S3 integration tests (MinIO)

The default test suite skips the `s3_integration` marker unless explicitly enabled.
Use a disposable local MinIO server; the tests refuse non-loopback endpoints,
create unique buckets for each test, and remove their objects and incomplete
multipart uploads afterwards. Never use production credentials or storage.

```bash
docker run -d --name fms-minio-test \
  -p 127.0.0.1:9000:9000 \
  -e MINIO_ROOT_USER=fms-integration \
  -e MINIO_ROOT_PASSWORD=fms-integration-secret \
  quay.io/minio/minio:RELEASE.2025-09-07T16-13-09Z server /data

# Wait until this endpoint returns HTTP 200 before running the tests.
curl --fail http://127.0.0.1:9000/minio/health/ready

FMS_S3_INTEGRATION=1 \
FMS_S3_TEST_ENDPOINT=http://127.0.0.1:9000 \
FMS_S3_TEST_ACCESS_KEY=fms-integration \
FMS_S3_TEST_SECRET_KEY=fms-integration-secret \
pytest -q -m s3_integration

docker rm -f fms-minio-test
```

GitHub Actions runs the unit and real S3 jobs on pull requests only. The S3 job
waits for MinIO readiness, fails on connectivity or test failures, and removes
the test container even if a step fails. The Docker build depends on both jobs.
The pinned MinIO image is for isolated testing only. If its registry becomes
unavailable, set the repository variable `FMS_MINIO_TEST_IMAGE` to an approved
mirror of the same release. Integration tests do not qualify all S3 providers.

## Author

Born2CodeLab / Vitaly Sem
