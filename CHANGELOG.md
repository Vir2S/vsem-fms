# Changelog

## [1.3.0] - 2026-12-01

### Added

- Add HTTP conditional GET, HEAD and single-file DELETE with SHA-256 content validators, date preconditions, weak/strong ETag comparisons, `304` and `412` responses, separate metadata JSON validators, and guarded Local/S3 snapshot checks. Keep real S3 integration coverage manual.

- Add bounded custom file metadata replacement and retrieval for Local and S3 storage, preserving attributes through copy, move, rename and bulk operations. Store attributes on the file/object itself, use conditional S3 rewrites and retain existing user metadata and tags. Document xattr, S3 permissions and retention requirements.

- Add scoped folder discovery and statistics using existing hashed storage IDs, plus confirmed, bounded parent/subfolder deletion with local identity checks, S3 conditional deletes, explicit partial-failure results, and MinIO integration coverage. No storage migration required.

- Add bounded bulk delete, copy, and move APIs with ordered per-item results, independent-folder concurrency, scoped authorization, shared quota and overwrite checks, and explicit partial-move outcomes. Include real S3 integration coverage.

- Add `POST /api/v1/files/rename` for same-folder filename changes using the guarded move pipeline, including scoped authorization, quota checks, conditional source deletion, and safe no-overwrite default.

- Add `POST /api/v1/files/move` with read/write/delete authorization, quota-aware copy-before-delete, conditional S3 source deletion, local source identity validation, and explicit partial-success errors.
- Add `POST /api/v1/files/copy` for Local and S3 storage, with separate source/destination authorization, safe no-overwrite default, bounded disk staging, destination quota admission, and multipart integration coverage.

### Changed

- Version bumped to `1.3.0`.
- Remove automatic MinIO integration runs from pull-request CI; keep the real S3 suite available for manual opt-in testing. Docker and monitoring checks remain required by the workflow.
- Serialize API mutations in each logical parent folder, including unquotated folders, and acquire cross-folder move locks in a stable order.

### Fixed

- Use the root runtime requirements for Docker builds, synchronize the legacy requirements file including `prometheus-client`, and verify API container startup before monitoring smoke tests. Print container logs on CI failures.
- Compare non-secret logical folder names directly so Unicode folder restrictions do not raise a type error during authorization.

## [1.2.0] - 2026-11-29

### Added

- Add an optional Docker Compose monitoring stack with authenticated Prometheus scraping, provisioned Grafana HTTP dashboard, persistent volumes, loopback-only monitoring ports, file-based credentials, and a pull-request monitoring smoke test.
- Add opt-in per-parent-folder storage quotas for Local and S3, an admin usage endpoint, overwrite-aware byte accounting, and single-worker serialized quota admission with HTTP `507` on exhaustion. Include real S3 quota integration coverage.

- Add opt-in per-key sliding-window rate limiting for authenticated file requests, with individual overrides, HTTP `429`, `Retry-After`, and exempt health/metrics endpoints.
- Add public liveness and bounded storage readiness probes for local and S3 storage, preserving the legacy ping endpoint. Docker health checks use liveness; concurrent readiness requests share one in-flight backend check.
- Add opt-in, admin-authenticated Prometheus HTTP metrics with bounded route labels, request duration, in-flight requests, completion outcomes, and streamed request/response body byte counters.

### Changed

- Version bumped to `1.2.0`.

## [1.1.1] - 2026-11-27

### Added

- Added opt-in real MinIO integration tests and a dedicated pull-request CI job covering conditional writes, multipart uploads, checksums, downloads, pagination, legacy objects, and retention. Docker builds require both test jobs to pass.

### Changed

- Version bumped to `1.1.1`.
- Run CI on pull requests only, removing the separate push trigger to avoid duplicate checks.

### Fixed

- Normalize S3 failures into sanitized HTTP 502/503/504 responses, preserve conditional-write conflicts, configure SDK retries and timeouts, and close streaming bodies and abort incomplete multipart uploads on failure. Report partial retention cleanup failures instead of silently treating them as success.

- Reuse one S3 SDK client and configurable HTTP connection pool per API worker, and close owned clients during API and cleanup worker shutdown.

- Publish S3 SHA-256 checksums atomically with object contents, verify multipart digests before completion, and derive legacy checksums from a consistent streamed object snapshot instead of mutable tags.

## [1.1.0] - 2026-09-02

### Added

- Added file metadata endpoints with `size`, `content_type`, `modified_at`, and streaming SHA-256 checksums, plus `HEAD` support with metadata headers and ETags.
- Added cursor-based pagination for filename and metadata listings with `limit`, opaque cursors, `has_more`, and `next_cursor`, while preserving the legacy unpaginated response shape when pagination parameters are omitted.
- Added request correlation through `X-Request-ID`, structured JSON/text logging, request duration/status/response-size fields, and propagation of request context into internal service logs.
- Added scoped multi-key API authentication with hashed key registries, per-key enable/disable state, `files:read`, `files:write`, `files:delete`, `files:list`, and `admin` scopes, optional folder-prefix restrictions, and client identity in request logs.
- Added an API-key generation/hash CLI for provisioning multi-key credentials without requiring the application settings to start first.
- Added an S3-compatible storage backend for AWS S3, Hetzner Object Storage, MinIO, Cloudflare R2, and other standard S3 endpoints, with streaming downloads, multipart uploads, S3-native cursor listing, SHA-256 metadata tags/fallback hashing, and retention cleanup.

### Changed

- Version bumped to `1.1.0`.
- Refactored storage access behind a pluggable `StorageBackend` contract and moved local filesystem behavior into `LocalStorageBackend`, keeping the existing HTTP API unchanged.
- Added backend-neutral download handling so remote/object-storage backends can stream data without requiring route or service-layer rewrites.
- Preserved the existing single `API_KEY` as a backward-compatible legacy admin credential while allowing deployments to opt into the new scoped `API_KEYS` registry.

### Fixed

- Restored CI compatibility by pinning AnyIO tests to the asyncio backend, preserving the legacy hashed-filename helper, and returning the domain-specific `InvalidFileNameError` for invalid local filenames.
- Made invalid multipart path validation return HTTP `422` without depending on Starlette status-constant naming, and aligned the legacy authentication test with the `401 Unauthorized` contract for invalid API keys.

### Security

- Invalid or disabled API keys now return HTTP `401 Unauthorized`; authenticated keys that lack the required scope or folder access return HTTP `403 Forbidden`.
- New multi-key credentials are configured and matched by SHA-256 hash rather than storing their plaintext secrets in the key registry.

## [1.0.3] - 2026-09-02

### Added

- Added a dedicated Docker Compose cleanup worker that continuously enforces `MAX_FILE_AGE_HOURS` using the configurable `CLEANUP_INTERVAL_SECONDS` interval.
- Added `MIN_FREE_DISK_SPACE_MB` protection so uploads stop with HTTP `507 Insufficient Storage` before exhausting the storage volume.
- Added GitHub Actions CI for pytest, Python compilation, Docker Compose validation, and Docker image builds on pushes and pull requests.
- Added regression coverage for cleanup deletion counts and disk-exhaustion overwrite safety.

### Changed

- Cleanup cycles now report how many files were deleted.
- Version bumped to `1.0.3`.

## [1.0.2] - 2026-08-28

### Added

- Added root-level `docker-compose.yml` for one-command build and startup with `.env` loading, persistent storage/log bind mounts, automatic restart policy, init handling, and graceful shutdown.
- Added a root `.dockerignore` to keep secrets, runtime data, caches, local environments, and other unnecessary files out of the Docker build context.
- Ignored Docker Compose runtime `storage/` and `logs/` directories from Git.
- Added Docker Compose setup, status, logs, and shutdown instructions to the README.

### Changed

- Version bumped to `1.0.2`.

## [1.0.1] - 2026-08-27

### Fixed

- Prevented data loss when an oversized or otherwise failed upload attempts to overwrite an existing file by using temporary files and atomic commits.
- Fixed DELETE so callers can delete files using the same original filename used for upload and retrieval.
- Preserved read/delete compatibility with files stored under the legacy v1.0.0 hashed-filename format.
- Stopped file-list and upload responses from exposing internal absolute filesystem paths.
- Made arbitrary/unknown binary file types downloadable instead of returning `415 Unsupported Media Type`.
- Replaced fake in-memory binary streaming with `FileResponse` disk streaming.
- Removed the hard-coded fallback API key and switched API-key comparison to `secrets.compare_digest`.
- Unified environment names around `MAX_FILE_SIZE_MB`, retained backward compatibility with legacy `MAX_FILE_SIZE`, added `MAX_FILE_AGE_HOURS` and `LOG_DIR`, and removed hard-coded file-size error limits.
- Fixed old-file cleanup by adding the missing `MAX_FILE_AGE_HOURS` setting.
- Fixed concurrent directory creation with `exist_ok=True` and reduced upload race conditions with atomic file commit semantics.
- Fixed Docker startup to use `SERVER_PORT`, corrected the Python import path, removed production `--reload`, and made storage/log path initialization safe.
- Fixed logging so `LOG_LEVEL` and `LOG_DIR` are actually respected.
- Rejected reserved (`.` / `..`) and whitespace-only logical folder segments so uploaded files always remain addressable through the REST API.
- Restored Docker `EXPOSE 5000` and an HTTP health check against `/api/v1/ping`.
- Added FastAPI contact metadata and corrected the Born2CodeLab URL.
- Corrected local run commands, API endpoint documentation, multipart upload documentation, and configuration examples.

### Changed

- New uploads keep validated original filenames inside the already-hashed folder/subfolder hierarchy so list responses can return meaningful filenames without a separate metadata database.
- Version bumped to `1.0.1`.

### Added

- Integration and regression tests for upload/list/get/delete, overwrite safety, conflict handling, arbitrary binary downloads, legacy storage/configuration compatibility, authentication, cleanup, and route-safe folder validation.
- `requirements-dev.txt` for the test dependencies.
- `pytest.ini` so the documented `pytest -q` command reliably imports the local package.
