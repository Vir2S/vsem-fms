# VSEM FMS

VSEM FMS is an asynchronous file management service built with FastAPI and AnyIO. It provides API-key protected file operations for Local and S3-compatible storage while keeping logical folder identifiers separate from the internal storage layout.

**Current release: v1.3.0 — Advanced File Operations.** This release adds copy, move, rename, bounded bulk operations, folder inventory and guarded deletion, custom file metadata, and conditional HTTP requests. See [CHANGELOG.md](CHANGELOG.md) for the full release history and the relevant sections below for backend-specific limitations.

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

## Prometheus metrics

Set `METRICS_ENABLED=true` and restart the API to enable `GET /metrics` (disabled by default). Use an admin-scoped API key; file-only keys cannot scrape metrics. The endpoint is excluded from its own counters.

```bash
curl -H "X-API-Key: $FMS_METRICS_API_KEY" http://localhost:5000/metrics
```

Example Prometheus scrape configuration (mount a secret file containing the admin API key in Prometheus, and use HTTPS when scraping over an untrusted network):

```yaml
scrape_configs:
  - job_name: vsem-fms
    metrics_path: /metrics
    http_headers:
      X-API-Key:
        files: [/run/secrets/fms_metrics_api_key]
    static_configs:
      - targets: ["vsem-fms:5000"]
```

| Metric | Labels | Meaning |
| --- | --- | --- |
| `fms_http_requests_total` | method, route, status, outcome | Request count; outcome is `completed` or `aborted` |
| `fms_http_request_duration_seconds` | method, route | Histogram of request lifetime, including streamed response delivery |
| `fms_http_requests_in_progress` | none | Active HTTP requests |
| `fms_http_request_body_bytes_total` | method, route | Body bytes consumed by the ASGI application |
| `fms_http_response_body_bytes_total` | method, route | Body bytes handed to the ASGI server |

Labels contain registered route templates, not raw URLs, filenames, client IDs or secrets. Unmatched requests use `__unmatched__`, unrecognized methods use `OTHER`. `status=0` means no response headers were sent before cancellation or an incomplete response; unhandled exceptions before headers are counted as aborted 500s. A stream interrupted after headers keeps its original status and has outcome `aborted`. Byte counters measure ASGI body messages, not network traffic, headers, or server-offloaded file transfers. The outer framework-generated 500 response body is not counted. Histograms include aborted requests. Metrics are process-local and reset on restart; scrape each single-worker replica separately. Multi-worker aggregation and cleanup-worker/storage-operation metrics are not included.

## Optional Grafana monitoring stack

Requires Docker Compose 2.23.1 or later. The normal `docker compose up -d --build` does not start monitoring. The overlay enables the authenticated metrics endpoint and adds Prometheus and Grafana OSS; no extra Python dependencies are needed.

From the repository root, first configure `.env` with valid API credentials as described above. Prepare two private secret files (do not put plaintext credentials in Git or in the dashboard JSON):

```bash
mkdir -p monitoring/secrets
chmod 700 monitoring/secrets
# Enter a configured admin-scoped FMS key (prefer a dedicated admin key).
read -r -s -p 'FMS metrics API key: ' metrics_key; printf '\n'
printf '%s' "$metrics_key" > monitoring/secrets/fms_metrics_api_key
unset metrics_key
# Generate a strong Grafana initial admin password.
python -c 'import secrets; print(secrets.token_urlsafe(32), end="")' > monitoring/secrets/grafana_admin_password
chmod 444 monitoring/secrets/fms_metrics_api_key monitoring/secrets/grafana_admin_password
```

Use Bash for the example. The directory is private (`0700`); the files are readable by the non-root container users because file-based Compose secrets use bind mounts and may not support changing file ownership or modes. Restrict access to the host and Docker daemon. Keep the secret files without trailing newlines. The API key must already be configured in FMS; the stack does not provision an API key automatically. The key requires `admin`, which also grants file access within its configured scope; protect it accordingly. The Grafana password is used only when initializing a new Grafana database; change an existing admin password through Grafana rather than overwriting its secret file.

Start the full stack:

```bash
docker compose -f docker-compose.yml -f docker-compose.monitoring.yml up -d --build
```

- Grafana: `http://127.0.0.1:3000`, user `admin`, password stored in `monitoring/secrets/grafana_admin_password`. Open **VSEM FMS / VSEM FMS — HTTP Overview**.
- Prometheus: `http://127.0.0.1:9090/targets`; `vsem-fms` should be UP after the first successful scrape.
- The scrape target automatically follows Compose's `SERVER_PORT` (default 5000). Scrapes run every 15 seconds using `X-API-Key` read from the mounted secret. Both monitoring interfaces bind to loopback by default. Do not expose the unauthenticated Prometheus UI directly to the Internet; use SSH tunneling or an authenticated TLS proxy. The internal scrape uses HTTP on the Docker network; use TLS for an untrusted network.
- Optional settings in `.env`: `FMS_GRAFANA_PORT`, `FMS_PROMETHEUS_PORT`, `FMS_PROMETHEUS_RETENTION` (15d), `FMS_PROMETHEUS_RETENTION_SIZE` (2GB), `FMS_GRAFANA_IMAGE` and `FMS_PROMETHEUS_IMAGE`. Image tags are pinned but can be overridden for upgrades. Retention size applies to TSDB blocks; allow additional disk capacity for the WAL and head data.

The provisioned dashboard contains scrape availability, requests/sec, 5xx percentage, p50/p95/p99 latency, active requests, body throughput, 429/507 rejection rates, aborted responses and traffic by route. It uses the existing process-local metrics; it does not show folder usage, provider latency, cleanup-worker metrics or independently probe storage readiness. Scrape UP means metrics are reachable, not that storage is ready. A `507` may indicate a folder quota or low disk space. Wait for at least two scrapes and generate requests before expecting rate/latency charts; some panels intentionally show no data when there is no traffic. Dashboard provisioning is read-only; edit the versioned JSON and let provisioning reload it. No alert delivery is configured.

Validate the running stack and all dashboard PromQL expressions (set the corresponding port environment variables in the shell if using non-default ports):

```bash
python monitoring/smoke.py
```

The smoke check requires the original Grafana admin credentials on a fresh stack. CI runs it with temporary secrets, alongside `promtool check config`. To rotate the metrics key, update FMS authentication and the secret file, then recreate the API and Prometheus containers. To stop only monitoring and preserve the main API and stored data:

```bash
docker compose -f docker-compose.yml -f docker-compose.monitoring.yml stop prometheus grafana
```

Use the same two-file Compose command with `down` to stop the whole stack. Named monitoring volumes preserve metrics and Grafana data; do not use `down -v` unless you intentionally want to delete them.

## Health and readiness probes

| Endpoint | Success | Failure | Purpose |
| --- | --- | --- | --- |
| `GET /api/v1/ping` | `200 {"ping":"pong"}` | HTTP connection failure | Legacy check (unchanged) |
| `GET /api/v1/health/live` | `200 {"status":"alive"}` | HTTP connection failure | Process liveness, independent of storage |
| `GET /api/v1/health/ready` | `200 {"status":"ready"}` | `503 {"status":"not_ready"}` | Storage readiness |

These endpoints are public, expose no storage details and are suitable for infrastructure probes. Restrict their network exposure as appropriate. Responses from the new endpoints are not cacheable. Local readiness creates the storage root if missing, checks free space against `MIN_FREE_DISK_SPACE_MB`, lists the directory and writes/reads a disposable temporary file (no persistent probe file). It does not verify every existing subdirectory. S3 readiness lists at most one object under `S3_PREFIX`, using the shared SDK client; it requires `s3:ListBucket` permission for the prefix. It verifies listing access, not object write/delete permissions. Empty storage is ready. Neither probe verifies full end-to-end durability.

`READINESS_TIMEOUT_SECONDS` (default `3.0`, range `0.1`–`30`) bounds the HTTP readiness wait. Concurrent probes share a single in-flight storage check per application. A timed-out HTTP check does not cancel the underlying blocking SDK/filesystem operation; subsequent probes reuse it until it finishes. SDK timeouts/retries still apply. Shutdown drains an outstanding check before closing the client, so a slow storage operation can delay graceful shutdown. Completed results are not cached.

Docker's image health check uses liveness so an upstream storage outage does not trigger an infrastructure restart loop. Compose's cleanup dependency therefore waits for API liveness, not storage readiness. Use readiness for traffic routing, for example in a Kubernetes container spec (adjust the port and probe timeout to match configuration):

```yaml
livenessProbe:
  httpGet:
    path: /api/v1/health/live
    port: 5000
  periodSeconds: 30
  timeoutSeconds: 3
readinessProbe:
  httpGet:
    path: /api/v1/health/ready
    port: 5000
  periodSeconds: 10
  timeoutSeconds: 5
```

## API authentication

Protected endpoints require the `X-API-Key` header. The legacy `/api/v1/ping` and the new `/api/v1/health/live` and `/api/v1/health/ready` endpoints are public.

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
- `files:write` — upload or overwrite files and replace custom metadata
- `files:delete` — delete files
- `files:list` — list filenames and metadata
- `admin` — grants every operation scope

`folder_prefix` is optional. A value such as `crm` or `crm/*` grants access to every subfolder under the logical `crm` folder; `crm/contracts` grants access only to that exact folder/subfolder pair. Omit it for unrestricted folder access. A valid key without the required scope or folder permission receives `403 Forbidden`; missing, unknown, or disabled credentials receive `401 Unauthorized`.

Disable one credential with `"enabled": false` without affecting any other client. Request completion logs include `api_client_id` and `api_client_name`, making authenticated activity attributable to a specific integration.

```bash
curl -H "X-API-Key: <client-secret>" \
  http://localhost:5000/api/v1/files/crm/contracts
```

## API key rate limiting

Set `RATE_LIMIT_REQUESTS_PER_MINUTE` to enable a rolling 60-second request budget
for each authenticated key, including the legacy admin key. The default is `0`
(unlimited). A scoped key may override the default with the optional integer
`rate_limit_requests_per_minute` field in its `API_KEYS` record. Omit the field
or set it to `null` to inherit the default; use `0` for an unlimited key.
Both limits accept values from 0 to 100,000 inclusive.

```dotenv
RATE_LIMIT_REQUESTS_PER_MINUTE=120
```

For example, add `"rate_limit_requests_per_minute": 30` to a client record to
allow 30 authenticated file requests in any rolling 60-second interval. All
file operations and quota usage requests share the key's budget, including failed operations that reach
the authorization dependency (scope or folder denials, storage errors, etc.).
Unknown, missing, and disabled credentials do not consume a budget. Health,
ping, documentation, and admin-authenticated Prometheus scrapes are exempt.

When the budget is exhausted, the API responds with `429 Too Many Requests`,
`{"detail":"API key rate limit exceeded"}`, and a `Retry-After` header containing
the minimum whole seconds to wait before another attempt. Rejected requests do
not extend the window. Concurrent requests are admitted atomically. Existing
HTTP request metrics include file requests rejected with 429.

Limits are in memory, per application worker, and reset on process restart.
They are not shared across workers or replicas; use an external gateway or
shared limiter for deployment-wide quotas. Restart the service after changing
configuration. This is a request admission limit, not a concurrent-upload or
bandwidth limit. FastAPI may parse multipart bodies before authorization, so
use ingress body-size and rate limits to protect against unauthenticated traffic
and upload buffering. No Redis or additional dependency is required.

## Storage quotas

Optional per-folder quotas limit stored payload bytes across all subfolders of
an exact logical parent folder, independent of which authenticated key performs
an upload. The default empty map leaves all folders unlimited. Values are
non-negative integer **bytes**; `0` allows only zero-byte files. Configure and
restart the service:

```dotenv
STORAGE_FOLDER_QUOTAS_BYTES={"crm":1073741824,"documents":5368709120}
```

The API measures the parsed upload and scans the current stored sizes before
writing. No file contents are downloaded for quota accounting. The check credits
bytes replaced by an overwrite (including local legacy filenames) and leaves
existing content untouched when the projected total exceeds the quota. A
rejected upload returns HTTP `507 Insufficient Storage` with
`{"detail":"Storage folder quota exceeded."}`. An existing destination with
`overwrite=false` returns `409`; the independent maximum file size check still
returns `400`. A successful deletion or retention cleanup frees quota on the
next scan. Reducing a configured limit below current usage never deletes data;
delete files or replace them with a size that brings the total within the limit.

Inspect usage (requires an admin key with access to the entire parent folder):

```bash
curl -H "X-API-Key: <admin-secret>" \
  http://localhost:5000/api/v1/quotas/crm
```

```json
{"folder":"crm","used_bytes":256,"limit_bytes":1073741824,"remaining_bytes":1073741568}
```

For an unlimited folder, `limit_bytes` and `remaining_bytes` are `null`.
Remaining bytes are clamped to zero when current usage exceeds a lowered limit.
An unknown folder has zero usage. Subfolder-scoped keys cannot inspect the
parent folder's aggregate usage. The endpoint consumes the normal per-key
request budget.

**Deployment limits:** API mutations and quota check-and-write are serialized
per folder within a single API worker/event loop. To enforce quotas, run one
API worker and one replica per managed storage namespace (the default Compose
configuration), and do not write directly to that namespace outside the service.
There is no distributed transaction or shared lock between workers/replicas.
Retention deletion can make an in-progress scan conservatively overestimate
usage. S3 accounting requires strongly consistent, lexicographically ordered
`ListObjectsV2` with `StartAfter`; it counts current objects, not noncurrent
versions, multipart parts, or provider overhead. A remote write with an
ambiguous timeout can still commit later; reconcile actual usage before
retrying and do not treat this mechanism as a distributed hard quota. Local
accounting counts regular files under the hashed parent/subfolder layout,
including legacy files and any leftover temporary upload files. It does not
measure filesystem allocation overhead or temporary multipart request spooling.

The scan is proportional to the number of stored files or S3 objects in the
folder. The quota lock is held through the upload to prevent competing requests
from spending the same available capacity; different folders remain independent.
No new database, Redis, or third-party dependency is required. Configure ingress
body limits and the existing disk reserve separately; quotas do not constrain
request-body spooling before admission.

## File API

| Method | Endpoint | Description |
| --- | --- | --- |
| `POST` | `/api/v1/files` | Upload a file using multipart form data |
| `POST` | `/api/v1/files/copy` | Copy a file to a new logical location |
| `POST` | `/api/v1/files/move` | Move a file to a new logical location |
| `POST` | `/api/v1/files/rename` | Rename a file within its existing folder and subfolder |
| `POST` | `/api/v1/files/bulk-delete` | Delete up to 100 files with per-item results |
| `POST` | `/api/v1/files/bulk-copy` | Copy up to 100 files with per-item results |
| `POST` | `/api/v1/files/bulk-move` | Move up to 100 files with per-item results |
| `GET` | `/api/v1/files/{folder}/{subfolder}` | List logical filenames |
| `GET` | `/api/v1/files/{folder}/{subfolder}/metadata` | List file metadata |
| `GET` | `/api/v1/files/{folder}/{subfolder}/{filename}` | Retrieve a file |
| `HEAD` | `/api/v1/files/{folder}/{subfolder}/{filename}` | Retrieve file metadata as headers |
| `GET` | `/api/v1/files/{folder}/{subfolder}/{filename}/metadata` | Retrieve file metadata as JSON |
| `PUT` | `/api/v1/files/{folder}/{subfolder}/{filename}/metadata` | Replace custom file attributes |
| `DELETE` | `/api/v1/files/{folder}/{subfolder}/{filename}` | Delete a file |
| `GET` | `/api/v1/folders` | Discover populated folder storage IDs (unrestricted admin) |
| `GET` | `/api/v1/folders/{folder}` | Inspect parent folder and subfolder summaries |
| `GET` | `/api/v1/folders/{folder}/{subfolder}` | Inspect a subfolder |
| `DELETE` | `/api/v1/folders/{folder}?confirm=true` | Delete managed files across a parent folder |
| `DELETE` | `/api/v1/folders/{folder}/{subfolder}?confirm=true` | Delete managed files in a subfolder |
| `GET` | `/api/v1/quotas/{folder}` | Inspect parent-folder storage usage (admin) |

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

### Copy a file

```bash
curl -X POST http://localhost:5000/api/v1/files/copy \
  -H "X-API-Key: replace-with-a-long-random-secret" \
  -H "Content-Type: application/json" \
  -d '{"source":{"folder":"user-1","subfolder":"project-1","filename":"example.txt"},"destination":{"folder":"user-1","subfolder":"archive","filename":"example-copy.txt"},"overwrite":false}'
```

Returns HTTP `201` with `{"message":"File copied successfully.","path":"user-1/archive/example-copy.txt"}`.
The source is never deleted by copy. The key needs both `files:read` and
`files:write` (or `admin`) and access to both logical locations. Copy consumes
one request from the key's rate limit. `overwrite` defaults to `false`; an
existing destination returns `409`. Identical logical locations and invalid
path segments return `422`. Local legacy filename aliases that overlap the
source are rejected with `409`. A missing source returns `404`.

The API copies a bounded, disk-staged source snapshot and reuses the existing
atomic upload path, including `MAX_FILE_SIZE_MB`, destination quota admission,
conditional writes, disk reserve and checksum generation. It does not call
S3 `CopyObject`: remote copies use GET followed by PUT or multipart upload,
so they require local temporary disk space (the OS temp directory, configurable
via `TMPDIR`), provider bandwidth and read/write permissions. The staging
filesystem also respects `MIN_FREE_DISK_SPACE_MB`; the local backend may need
space for both the staged snapshot and its atomic destination write. Copies
may incur S3 transfer and request charges. S3 preserves the source content
type; local MIME type is inferred from the destination filename. The new
object has its own modification time and freshly computed checksum; provider
versions, arbitrary provider metadata and tags are not cloned. FMS custom metadata travels with the staged snapshot. Quota synchronization
is still single-worker only. A source changed or removed after it has been
staged does not invalidate that snapshot. As with upload, a remote timeout
may leave the final write outcome uncertain: inspect destination metadata
before retrying. No storage migration is required.

### Move a file

```bash
curl -X POST http://localhost:5000/api/v1/files/move \
  -H "X-API-Key: replace-with-a-long-random-secret" \
  -H "Content-Type: application/json" \
  -d '{"source":{"folder":"user-1","subfolder":"project-1","filename":"example.txt"},"destination":{"folder":"user-1","subfolder":"archive","filename":"example.txt"},"overwrite":false}'
```

Returns HTTP `201` with `{"message":"File moved successfully.","path":"user-1/archive/example.txt"}`.
Move needs `files:read`, `files:write` and `files:delete` (or `admin`),
source and destination folder access, and consumes one rate-limit request.
The destination uses the same bounded staging, quota checks and conditional
write as copy. Only a confirmed destination commit permits source deletion.
`overwrite` defaults to `false`; an existing destination returns `409`.
Same-folder moves require enough quota for both source and destination
until the source is removed, with credit for a replaced destination only.
This deliberately prevents over-quota partial moves if deletion fails.

Move is not a distributed transaction. If source deletion fails after a
successful destination write, the destination is retained and the error
explicitly reports that the destination was saved and source deletion is
failed or unconfirmed. Depending on the error this is `409`, `500`, `502`,
`503` or `504`. Inspect both paths and their checksums before retrying;
do not assume the source still exists after a timeout. No automatic rollback
or retry of the entire move is performed. Cancellation or process failure
can also leave both copies. A destination write timeout is likewise ambiguous.

Local move validates the source inode, timestamps and size before deletion;
it rejects overlapping current/legacy filenames and ambiguous sources with
both representations present. All API mutations, including writes without
quotas, share parent-folder locks within one API worker. Cross-folder locks
are acquired in sorted order. For safe move semantics use a single API worker
and replica per storage namespace, without external writers. This serializes
otherwise independent writes within a folder and may reduce throughput.
Local identity checks are not an atomic filesystem compare-and-delete across
processes; the independent retention worker is not covered by API locks.
Do not run retention concurrently with moves if it may remove participating
files. Neither backend protects the destination against external writers.

S3 deletion uses the ETag returned with the actual source GET and a conditional
`DeleteObject` (`If-Match`); there is no unconditional fallback. A missing
ETag prevents the move, and a changed ETag returns `409` with the copy kept.
Use only providers that enforce conditional deletion, and run the real S3
integration suite against the deployment provider before enabling move.
ETags cannot distinguish all same-content overwrites or metadata-only changes.
S3 versioned buckets retain their provider-defined version/delete-marker
behavior. The staging and bandwidth limitations of copy also apply to move.

### Rename a file

```bash
curl -X POST http://localhost:5000/api/v1/files/rename \
  -H "X-API-Key: replace-with-a-long-random-secret" \
  -H "Content-Type: application/json" \
  -d '{"source":{"folder":"user-1","subfolder":"project-1","filename":"example.txt"},"new_filename":"report.txt","overwrite":false}'
```

Returns HTTP `201` with `{"message":"File renamed successfully.","path":"user-1/project-1/report.txt"}`.
Rename changes only the filename; use move to change folders. The new name
must be a valid logical filename and differ from the original (`422` otherwise).
An existing destination returns `409` unless `overwrite=true` is explicitly set.
Rename requires `files:read`, `files:write` and `files:delete` (or `admin`),
access to the source folder, and consumes one rate-limit request.

Rename reuses the guarded move pipeline, not a filesystem rename or native
S3 copy. All move limitations above apply, including temporary quota and disk
headroom, single-worker locking, conditional S3 deletion support, and partial
completion if source deletion fails. In particular, a failed destination write
never triggers source deletion. If the destination was saved but deletion is
unconfirmed, inspect both paths before retrying. Checksums are preserved for
unchanged bytes; MIME type is derived using the same upload rules as move.

### Bulk file operations

Submit 1–100 items to `POST /api/v1/files/bulk-delete`,
`POST /api/v1/files/bulk-copy`, or `POST /api/v1/files/bulk-move`.
Delete items are logical file locations; copy and move items use the same
`source`, `destination`, and optional `overwrite` fields as single-file
operations. Overwrite defaults to `false`.

```bash
curl -X POST http://localhost:5000/api/v1/files/bulk-delete \
  -H "X-API-Key: replace-with-a-long-random-secret" \
  -H "Content-Type: application/json" \
  -d '{"items":[{"folder":"user-1","subfolder":"project-1","filename":"old.txt"},{"folder":"user-1","subfolder":"project-1","filename":"missing.txt"}]}'
```

A processed batch returns HTTP `200`, even if some or all items fail:

```json
{
  "succeeded": 1,
  "failed": 1,
  "results": [
    {"index": 0, "status_code": 204, "path": "user-1/project-1/old.txt"},
    {"index": 1, "status_code": 404, "detail": "File not found: missing.txt in user-1/project-1"}
  ]
}
```

Inspect every item's `status_code`. Successful copy/move items report `201`;
delete items report `204`. Results retain the original zero-based input index.
Invalid request structure, invalid paths, identical source/destination, unknown
fields, or an out-of-range batch size reject the entire batch with `422` before
mutations. Authentication and required scopes are checked for the whole request;
folder restrictions are checked for each item (`403` on the denied item only).

Copy requires `files:read` and `files:write`; move additionally requires
`files:delete`; delete requires `files:delete`. Admin keys inherit all scopes
but remain subject to folder restrictions. Quotas, safe overwrite behavior,
conditional deletion and backend error handling are inherited from the
single-file operations. The existing rate limiter counts HTTP requests, so
one batch consumes one request, not one request per item. The maximum batch
size bounds this amplification; use ingress limits for total request volume.

At most four items are active per batch. Items touching the same logical parent
folder (as either source or destination) execute in input order; independent
folders may execute concurrently. This is a per-request limit, not a global
worker limit. Multiple batches and external writers can still interleave.
There is no batch transaction or rollback. Completed mutations remain committed
if another item fails or the request is interrupted. When a move saves its
destination but source deletion fails or is unconfirmed, its result includes
`destination_saved: true`, the destination `path`, and the error status and
message. Verify both locations before retrying. All single-operation storage,
quota headroom, and provider limitations continue to apply. Prometheus measures
the HTTP batch request, not the individual outcome codes inside its response.

### Folder management

The existing two-level hashed storage layout is unchanged. SHA-256 folder
and subfolder IDs cannot be reversed to recover original names. Discovery
returns `storage_id`, `file_count`, and `used_bytes` for populated folders,
sorted by ID. Clients must keep their logical folder names or match known names
by computing SHA-256 over their UTF-8 bytes. IDs are **not** accepted in place
of logical names; there is no name registry or migration. No absolute paths
or S3 keys are exposed.

```bash
curl -H "X-API-Key: replace-with-a-long-random-secret" \
  http://localhost:5000/api/v1/folders/user-1
```

A parent summary contains the supplied logical `folder`, its `storage_id`,
`file_count`, `used_bytes`, and a `subfolders` array of summaries. A subfolder
summary adds the supplied logical `subfolder` and reports its own storage ID.
Global discovery requires an unrestricted `admin` key. Targeted inventory
requires `files:list` and access to the entire requested folder or subfolder.
A subfolder-scoped key cannot inspect its parent or siblings, including with
`admin`. Root inventory of empty storage returns an empty list; targeted
inventory with no managed files returns `404`.

Folder stats count current managed physical files, including legacy hashed
filenames, without reading their content or checksums. Symlinks, staging
names starting with `.upload-`, empty directories, and noncanonical layouts
are excluded. Quota usage can differ if it includes unmanaged or temporary
files. Inventory scans all matching files/objects (linear time and memory,
including paginated S3 listings) and is not a storage-wide atomic snapshot.
Large installations should use targeted inventory instead of global discovery.

#### Confirmed folder deletion

```bash
curl -X DELETE -H "X-API-Key: replace-with-a-long-random-secret" \
  'http://localhost:5000/api/v1/folders/user-1/project-1?confirm=true'
```

Only literal `confirm=true` is accepted; missing or other values return
`422`. The operation requires `files:delete` and full access to the selected
logical location. Deleting a parent includes all its managed subfolders;
deleting a subfolder does not touch siblings. The endpoint returns HTTP `200`
with `{"deleted_count": 2}` on success. A preflight snapshot is limited to
1,000 managed files; larger targets return `409` without deletion. Use smaller
subfolders or the bulk-delete API for larger targets. No bucket or arbitrary
filesystem tree is removed; empty physical Local directories may remain.
S3 deletes current objects, not historical versions in versioned buckets.

Deletion shares parent-folder mutation locks with upload/copy/move/rename and
bulk operations in one API worker. Local uses POSIX directory descriptors,
no-follow opens, and file identity checks before unlinking. S3 uses the ETag
from the listing as `If-Match` for each delete; a missing ETag rejects the
snapshot before any deletion. Providers must support and honor conditional
delete, and the namespace must be dedicated to FMS. A same-ETag replacement
is not distinguishable by this condition. External writers and retention
workers do not share API locks; Local stat/unlink is not atomic against an
external writer. New files outside the snapshot are not deleted.

Deletion is not transactional. The first failed or uncertain deletion stops
processing; completed operations are not rolled back. Error responses include
`detail.message`, `detail.deleted_count`, and `detail.unconfirmed_count`
for the remaining snapshot items (including the failed/uncertain one).
A timeout may have committed the delete; inspect the folder before retrying.
Rate limiting counts each request once. The optional real S3 integration suite
includes MinIO folder inventory, deletion, and stale-ETag checks.

### Retrieval behavior

UTF-8 files with `.txt`, `.csv`, `.md`, `.json`, or `.xml` extensions are returned as JSON containing `filename` and `content`. All other extensions are streamed from the configured storage backend as downloads. Unknown extensions use `application/octet-stream` when no MIME type can be inferred.

Metadata responses expose `filename`, `size`, `content_type`, `modified_at` (UTC), a streaming-computed `sha256`, and a `custom_metadata` string map (empty for files with no custom attributes). `HEAD` returns the same essential metadata through standard headers plus `ETag` and `X-Checksum-SHA256`, without a response body. The original filename-only list endpoint is unchanged for backward compatibility.

### Conditional requests

Single-file `GET` and `HEAD` expose the same quoted content validator
(`"sha256:<hex>"`), `Last-Modified` in HTTP-date format, and
`X-Checksum-SHA256`. The original HEAD file-size and content-type contract is
preserved, including for text files whose GET representation is JSON.
Authenticated responses use `Cache-Control: private, no-cache` and
`Vary: X-API-Key`. Authenticate and authorize before evaluating preconditions;
a missing file still returns `404`.

| Header | File GET / HEAD | Single-file DELETE | Metadata GET |
|---|---|---|---|
| `If-Match` | Strong match required; otherwise `412` | Same | Same |
| `If-None-Match` | Weak match returns `304` | Match returns `412` | Match returns `304` |
| `If-Modified-Since` | Unchanged returns `304` | Ignored | Ignored |
| `If-Unmodified-Since` | Modified returns `412` | Same | Ignored |

Entity-tag lists and the `*` wildcard are supported. `If-Match` takes precedence
over `If-Unmodified-Since`; `If-None-Match` takes precedence over
`If-Modified-Since`. Invalid dates are ignored; malformed tag syntax returns
`400`. Responses with `304` have no body. Failed read preconditions return an
empty `412` with current validators. Failed delete preconditions return `412`
without exposing content validators to delete-only keys. Local range downloads
continue to work after precondition evaluation. For example:

```bash
curl -I -H "X-API-Key: replace-with-a-long-random-secret" \
  http://localhost:5000/api/v1/files/customer/documents/invoice.pdf

curl -i -H "X-API-Key: replace-with-a-long-random-secret" \
  -H 'If-None-Match: "sha256:<hex>"' \
  http://localhost:5000/api/v1/files/customer/documents/invoice.pdf

curl -X DELETE -i -H "X-API-Key: replace-with-a-long-random-secret" \
  -H 'If-Match: "sha256:<hex>"' \
  http://localhost:5000/api/v1/files/customer/documents/invoice.pdf
```

Substitute the exact returned ETag, including quotes. The single-file metadata
GET has a separate `"metadata-sha256:<hex>"` validator derived from its JSON
body, so changing custom attributes invalidates metadata caches independently
of the file content. Date preconditions do not apply to metadata JSON because
local xattr updates need not change file mtime. Conditional request headers are
not applied to uploads, metadata PUT, copy/move/rename or bulk operations.

**Costs and guarantees:** Local storage calculates the content checksum from
file bytes before serving a response. The folder mutation guard is held for
the GET response lifetime to avoid an API overwrite between validator evaluation
and the streamed body; slow downloads can therefore delay other operations in
the same logical folder on that worker. External filesystem writers, cleanup
workers, and other API workers are not coordinated by this lock. S3 objects
with a stored SHA-256 can return binary `304` without downloading the body;
legacy objects require a checksum scan. For a full S3 GET, FMS verifies the
object identity and metadata against the initial snapshot before sending bytes,
returning `409` if the object changed. Text GET still reads and validates UTF-8
before returning `304`. Dates have only second-level precision; use ETags when
accuracy matters. Conditional DELETE uses local identity checks and native S3
`If-Match`, with no unconditional fallback. Providers must implement conditional
deletes; same-content rewrites can share an ETag and external local changes
between the final identity check and unlink are not fully synchronized.

### Custom file metadata

Set or replace a file's custom attributes using the existing logical metadata URL:

```bash
curl -X PUT http://localhost:5000/api/v1/files/customer/documents/invoice.pdf/metadata \
  -H "X-API-Key: replace-with-a-long-random-secret" \
  -H "Content-Type: application/json" \
  -d '{"custom_metadata":{"document_type":"invoice","owner":"Accounting"}}'
```

Returns `200 OK` with `{"custom_metadata":{"document_type":"invoice","owner":"Accounting"}}`.
The map is replaced in full, not merged; use `{"custom_metadata":{}}` to clear it.
The request requires `files:write` or `admin` and access to the logical folder.
Existing single-file and paginated metadata GET endpoints include the map under
`custom_metadata` using their existing `files:read` or `files:list` scopes.
`HEAD`, filename-only listings and file downloads do not expose custom attributes.
Invalid attributes return `422`, missing files return `404`, and conflicting
conditional writes return `409`. Normal per-key rate limits apply.

The map accepts at most 16 entries, keys of 1–64 ASCII letters, digits, dots,
underscores or hyphens, and string values of up to 256 characters. The complete
UTF-8 JSON map encoded as Base64 must fit in 1024 bytes. Custom keys are nested
and cannot override standard fields such as `sha256` or `size`. Do not store
credentials in custom attributes: metadata is visible to authorized readers
and listers. No new database or sidecar files are introduced. Existing files
return an empty map until attributes are set. Copy, move, rename and their bulk
variants carry the FMS attributes from the source snapshot; a regular upload
that overwrites a file resets its attributes. Deletion and retention remove
attributes with the object. Quotas measure file contents, not attribute bytes.

**Local:** attributes live in the `user.vsem_fms.custom_metadata` extended
attribute of the file inode. Setting or clearing them requires a filesystem
and Python runtime with Linux user xattr support (including the mounted storage
volume). A failed xattr update returns `502`; no sidecar fallback is used.
Reads on filesystems without xattr support return an empty map. Local metadata
updates do not change file contents or mtime. Backups/migrations must preserve
extended attributes to preserve custom metadata (for example `rsync -X`).

**S3:** the map lives in object user metadata (`x-amz-meta-vsem-custom-metadata`).
S3 cannot edit this field in place: the endpoint stages the current object to
bounded temporary disk space and conditionally reuploads it with `If-Match`
on PUT or multipart completion. The provider must implement those preconditions;
FMS does not retry unconditionally. The same content type, SHA-256, existing
user metadata, supported GET-reported object properties and existing tags are
retained. This operation requires `s3:GetObjectTagging` (or
`s3:GetObjectVersionTagging` for versioned objects) and `s3:PutObjectTagging`
when preserving tags, in addition to normal read/write permissions. If the tag
read is denied, the update fails before writing. This is not a full clone of
provider-specific ACLs or settings; use the API for FMS-managed objects under
bucket-default access controls. S3 metadata updates incur transfer/request
costs, require the normal max-file-size and temporary disk limits, and advance
`LastModified`, restarting the S3 retention age; versioned buckets create a new
version. Updates do not increase the logical content quota. API mutations share
the existing single-worker folder lock. ETags cannot detect all same-content
rewrites or concurrent external metadata/tag changes; independent external
writers are not coordinated. After a timeout, inspect metadata before retrying.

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

Logs are bind-mounted to `./logs`. With `STORAGE_BACKEND=local`, files are bind-mounted to `./storage`; with `STORAGE_BACKEND=s3`, that storage mount is unused and file data lives in the configured bucket. A dedicated cleanup service periodically removes files or objects older than `MAX_FILE_AGE_HOURS`. Local uploads preserve at least `MIN_FREE_DISK_SPACE_MB` of free disk space. The image health check uses `/api/v1/health/live`, and the service restarts automatically unless it is explicitly stopped.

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

GitHub Actions runs the non-integration test suite and Docker/monitoring checks
on pull requests only. MinIO is not started in CI and real S3 tests are manual
opt-in checks using the commands above. Docker builds use the root
`requirements.txt`, shared with the test environment; the legacy
`vsem_fms/requirements.txt` is kept in sync for compatibility. CI verifies API
container startup before running the monitoring smoke test and prints service
logs on failure. Integration tests do not qualify all S3 providers.

## Author

Born2CodeLab / Vitaly Sem
