import hashlib
import mimetypes
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any, Awaitable, Callable
from urllib.parse import urlencode

import boto3
from anyio import CancelScope, to_thread
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError, ClientError, ConnectTimeoutError, ReadTimeoutError,
    ConnectionError as SDKConnectionError, HTTPClientError, IncompleteReadError,
    SSLError,
)
from fastapi import UploadFile
from loguru import logger

from vsem_fms.app.config import settings
from vsem_fms.app.exceptions.file_exceptions import (
    FileSizeError, FolderNotFoundError, StorageBackendError, StorageConflictError,
    StorageTimeoutError, StorageUnavailableError,
)
from vsem_fms.app.storage.base import ContentSnapshot, FolderUsage, StorageBackend, StorageDownload
from vsem_fms.app.schemas.custom_metadata import encode_metadata
from vsem_fms.app.storage.custom_metadata import S3_METADATA_KEY, read_s3_metadata
from vsem_fms.app.storage.copy import stage_download
from vsem_fms.app.storage.folders import FolderEntry, is_inventory_file, is_storage_id


_SHA256_METADATA_KEY = "sha256"
# Preserve writeable object properties returned by GET during metadata-only rewrites.
_REWRITE_PROPERTIES = (
    "CacheControl", "ContentDisposition", "ContentEncoding", "ContentLanguage", "Expires",
    "WebsiteRedirectLocation", "StorageClass", "ServerSideEncryption", "SSEKMSKeyId",
    "BucketKeyEnabled", "ObjectLockMode", "ObjectLockRetainUntilDate", "ObjectLockLegalHoldStatus",
)
_NOT_FOUND_CODES = {"404", "NoSuchKey", "NotFound"}
_PRECONDITION_FAILED_CODES = {"412", "PreconditionFailed"}
_TIMEOUT_CODES = {"RequestTimeout", "RequestTimeoutException", "408", "504"}
_TRANSIENT_CODES = {
    "SlowDown", "Throttling", "ThrottlingException", "TooManyRequestsException",
    "RequestLimitExceeded", "ServiceUnavailable", "InternalError", "InternalFailure",
    "OperationAborted", "429", "500", "502", "503",
}


def _translate_sdk_error(exc: Exception, operation: str) -> StorageBackendError:
    """Classify upstream failures without logging provider messages or URLs."""
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", ""))
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in _TIMEOUT_CODES or status in (408, 504):
            error = StorageTimeoutError()
        elif code in _TRANSIENT_CODES or status in (429, 500, 502, 503):
            error = StorageUnavailableError()
        else:
            error = StorageBackendError()
    elif isinstance(exc, (ConnectTimeoutError, ReadTimeoutError, TimeoutError)):
        error = StorageTimeoutError()
    elif isinstance(exc, SSLError):
        error = StorageBackendError()
    elif isinstance(exc, (SDKConnectionError, HTTPClientError, IncompleteReadError, OSError)):
        error = StorageUnavailableError()
    else:
        error = StorageBackendError()
    logger.bind(storage_operation=operation, storage_error=type(error).__name__).warning(
        "S3 storage operation failed"
    )
    return error


class S3StorageBackend(StorageBackend):
    """S3-compatible storage backend using the synchronous AWS SDK off the event loop."""

    def __init__(self, client: Any | None = None) -> None:
        self.bucket = settings.S3_BUCKET or ""
        self.prefix = settings.S3_PREFIX.strip("/")
        self.multipart_threshold = settings.S3_MULTIPART_THRESHOLD_MB * 1024 * 1024
        self.multipart_chunk_size = settings.S3_MULTIPART_CHUNK_SIZE_MB * 1024 * 1024
        self.download_chunk_size = settings.S3_DOWNLOAD_CHUNK_SIZE_KB * 1024
        self._owns_client = client is None
        self.client = self._build_client() if client is None else client

    async def aclose(self) -> None:
        """Close the owned SDK connection pool without blocking the event loop."""
        if self._owns_client:
            await to_thread.run_sync(self.client.close)
            self._owns_client = False

    @staticmethod
    def _build_client() -> Any:
        client_kwargs: dict[str, Any] = {
            "service_name": "s3",
            "config": Config(
                s3={"addressing_style": settings.S3_ADDRESSING_STYLE},
                max_pool_connections=settings.S3_MAX_POOL_CONNECTIONS,
                connect_timeout=settings.S3_CONNECT_TIMEOUT_SECONDS,
                read_timeout=settings.S3_READ_TIMEOUT_SECONDS,
                retries={"mode": "standard", "total_max_attempts": settings.S3_MAX_ATTEMPTS},
            ),
            "verify": settings.S3_VERIFY_SSL,
        }
        if settings.S3_ENDPOINT_URL:
            client_kwargs["endpoint_url"] = settings.S3_ENDPOINT_URL
        if settings.S3_REGION:
            client_kwargs["region_name"] = settings.S3_REGION
        if settings.S3_ACCESS_KEY:
            client_kwargs["aws_access_key_id"] = settings.S3_ACCESS_KEY
            client_kwargs["aws_secret_access_key"] = settings.S3_SECRET_KEY
        if settings.S3_SESSION_TOKEN:
            client_kwargs["aws_session_token"] = settings.S3_SESSION_TOKEN
        try:
            return boto3.client(**client_kwargs)
        except (BotoCoreError, ClientError, OSError) as exc:
            raise _translate_sdk_error(exc, "create_client") from None

    async def _call(self, method_name: str, **kwargs: Any) -> Any:
        method = getattr(self.client, method_name)
        try:
            return await to_thread.run_sync(partial(method, **kwargs))
        except ClientError as exc:
            code = self._error_code(exc)
            if method_name in {"head_object", "get_object"} and code in _NOT_FOUND_CODES:
                raise FileNotFoundError("Object not found") from None
            if method_name in {"delete_object", "put_object", "complete_multipart_upload"} and kwargs.get("IfMatch"):
                status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if (code in _PRECONDITION_FAILED_CODES | _NOT_FOUND_CODES | {"409", "ConditionalRequestConflict"}
                        or status in (404, 409, 412)):
                    raise StorageConflictError() from None
            if kwargs.get("IfNoneMatch") == "*":
                if code in _PRECONDITION_FAILED_CODES:
                    raise FileExistsError("Object already exists") from None
                if code in {"409", "ConditionalRequestConflict"}:
                    raise StorageConflictError() from None
            raise _translate_sdk_error(exc, method_name) from None
        except (BotoCoreError, OSError) as exc:
            raise _translate_sdk_error(exc, method_name) from None

    @staticmethod
    def _validate_filename(filename: str | None) -> str:
        if not filename or filename in {".", ".."} or "/" in filename or "\\" in filename or "\x00" in filename:
            raise ValueError("Invalid filename")
        return filename

    @staticmethod
    def _hash_segment(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    def _folder_key_prefix(self, folder: str, subfolder: str) -> str:
        parts = [self._hash_segment(folder), self._hash_segment(subfolder)]
        if self.prefix:
            parts.insert(0, self.prefix)
        return "/".join(parts) + "/"

    def _object_key(self, folder: str, subfolder: str, filename: str) -> str:
        safe_filename = self._validate_filename(filename)
        return f"{self._folder_key_prefix(folder, subfolder)}{safe_filename}"

    def _cleanup_prefix(self) -> str:
        return f"{self.prefix}/" if self.prefix else ""

    @staticmethod
    def _error_code(exc: ClientError) -> str:
        return str(exc.response.get("Error", {}).get("Code", ""))

    async def _object_exists(self, key: str) -> bool:
        try:
            await self._call("head_object", Bucket=self.bucket, Key=key)
            return True
        except FileNotFoundError:
            return False

    async def check_ready(self) -> None:
        """Check access to the configured prefix without writing remote objects."""
        await self._call(
            "list_objects_v2", Bucket=self.bucket, Prefix=self._cleanup_prefix(), MaxKeys=1,
        )

    async def _get_object(self, key: str) -> dict[str, Any]:
        return await self._call("get_object", Bucket=self.bucket, Key=key)

    async def _close_body(self, body: Any) -> None:
        close = getattr(body, "close", None)
        if close is not None:
            with CancelScope(shield=True):
                try:
                    await to_thread.run_sync(close)
                except Exception:
                    logger.warning("Failed to close S3 response body")

    async def _read_body_chunk(self, body: Any, *args: int) -> bytes:
        try:
            return await to_thread.run_sync(body.read, *args)
        except (BotoCoreError, ClientError, OSError) as exc:
            raise _translate_sdk_error(exc, "read_object_body") from None

    async def _read_body(self, body: Any) -> bytes:
        try:
            return await self._read_body_chunk(body)
        finally:
            await self._close_body(body)

    async def _iter_body(self, body: Any) -> AsyncIterator[bytes]:
        try:
            while True:
                chunk = await self._read_body_chunk(body, self.download_chunk_size)
                if not chunk:
                    break
                yield chunk
        finally:
            await self._close_body(body)

    async def _read_upload_chunk(self, file: UploadFile, size: int, digest: Any, total: int) -> tuple[bytes, int]:
        chunk = await file.read(size)
        if not chunk:
            return b"", total
        total += len(chunk)
        max_size = settings.MAX_FILE_SIZE_MB * 1024 * 1024
        if total > max_size:
            raise FileSizeError(size=total, limit=max_size)
        digest.update(chunk)
        return chunk, total

    async def _put_small_object(
        self,
        *,
        key: str,
        body: bytes,
        content_type: str,
        digest: str,
        overwrite: bool,
        attributes: dict[str, str],
        if_match: str | None = None,
        object_options: dict[str, Any] | None = None,
    ) -> None:
        kwargs: dict[str, Any] = {
            **(object_options or {}),
            "Bucket": self.bucket,
            "Key": key,
            "Body": body,
            "ContentType": content_type,
            "Metadata": {**attributes, _SHA256_METADATA_KEY: digest},
        }
        if if_match is not None:
            kwargs["IfMatch"] = if_match
        elif not overwrite:
            kwargs["IfNoneMatch"] = "*"
        await self._call("put_object", **kwargs)

    async def _multipart_upload(
        self,
        *,
        file: UploadFile,
        key: str,
        initial_buffer: bytearray,
        content_type: str,
        digest: Any,
        total_size: int,
        overwrite: bool,
        expected_sha256: str,
        attributes: dict[str, str],
        if_match: str | None = None,
        object_options: dict[str, Any] | None = None,
    ) -> None:
        created = await self._call(
            "create_multipart_upload",
            Bucket=self.bucket,
            Key=key,
            ContentType=content_type,
            Metadata={**attributes, _SHA256_METADATA_KEY: expected_sha256},
            **(object_options or {}),
        )
        upload_id = created["UploadId"]
        parts: list[dict[str, Any]] = []
        part_number = 1
        buffer = initial_buffer

        try:
            while True:
                while len(buffer) >= self.multipart_chunk_size:
                    payload = bytes(buffer[: self.multipart_chunk_size])
                    del buffer[: self.multipart_chunk_size]
                    uploaded = await self._call(
                        "upload_part",
                        Bucket=self.bucket,
                        Key=key,
                        UploadId=upload_id,
                        PartNumber=part_number,
                        Body=payload,
                    )
                    parts.append({"ETag": uploaded["ETag"], "PartNumber": part_number})
                    part_number += 1

                chunk, total_size = await self._read_upload_chunk(
                    file,
                    self.multipart_chunk_size,
                    digest,
                    total_size,
                )
                if not chunk:
                    break
                buffer.extend(chunk)

            if buffer:
                uploaded = await self._call(
                    "upload_part",
                    Bucket=self.bucket,
                    Key=key,
                    UploadId=upload_id,
                    PartNumber=part_number,
                    Body=bytes(buffer),
                )
                parts.append({"ETag": uploaded["ETag"], "PartNumber": part_number})

            # Never publish an object if the source changed after pre-hashing.
            if digest.hexdigest() != expected_sha256:
                raise OSError("Upload content changed during multipart transfer")

            complete_kwargs: dict[str, Any] = {
                "Bucket": self.bucket,
                "Key": key,
                "UploadId": upload_id,
                "MultipartUpload": {"Parts": parts},
            }
            if if_match is not None:
                complete_kwargs["IfMatch"] = if_match
            elif not overwrite:
                complete_kwargs["IfNoneMatch"] = "*"
            await self._call("complete_multipart_upload", **complete_kwargs)
        except BaseException:
            with CancelScope(shield=True):
                try:
                    await self._call(
                        "abort_multipart_upload",
                        Bucket=self.bucket,
                        Key=key,
                        UploadId=upload_id,
                    )
                except Exception:
                    logger.warning("Failed to abort S3 multipart upload")
            raise

    async def list_folder_entries(
        self, folder: str | None = None, subfolder: str | None = None,
        *, max_entries: int | None = None,
    ) -> list[FolderEntry]:
        root = self._cleanup_prefix()
        prefix = root
        if folder is not None:
            prefix += self._hash_segment(folder) + "/"
        if subfolder is not None:
            prefix += self._hash_segment(subfolder) + "/"
        entries: list[FolderEntry] = []
        after: str | None = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix, "MaxKeys": 1000}
            if after is not None:
                kwargs["StartAfter"] = after
            response = await self._call("list_objects_v2", **kwargs)
            previous = after
            for item in response.get("Contents", []):
                key, size = item.get("Key"), item.get("Size")
                if (not isinstance(key, str) or not key.startswith(prefix)
                        or (after is not None and key <= after)
                        or not isinstance(size, int) or size < 0):
                    raise StorageBackendError("Invalid storage folder listing.")
                after = key
                parts = key[len(root):].split("/")
                if (len(parts) != 3 or not is_storage_id(parts[0]) or not is_storage_id(parts[1])
                        or not is_inventory_file(parts[2])):
                    continue
                etag = item.get("ETag")
                if not isinstance(etag, str) or not etag.strip() or etag.strip() == "*":
                    etag = None
                entries.append(FolderEntry(parts[0], parts[1], parts[2], size, etag))
                if max_entries is not None and len(entries) >= max_entries:
                    return entries
            if not response.get("IsTruncated"):
                return entries
            if after == previous:
                raise StorageBackendError("Storage folder listing did not complete.")

    async def delete_folder_entry(self, entry: FolderEntry) -> None:
        if not (is_storage_id(entry.folder_id) and is_storage_id(entry.subfolder_id)
                and is_inventory_file(entry.filename) and isinstance(entry.identity, str)
                and entry.identity.strip() and entry.identity.strip() != "*"):
            raise StorageConflictError()
        key = f"{self._cleanup_prefix()}{entry.folder_id}/{entry.subfolder_id}/{entry.filename}"
        await self._call("delete_object", Bucket=self.bucket, Key=key, IfMatch=entry.identity)

    async def get_folder_usage(
        self, folder: str, *, target: tuple[str, str] | None = None,
    ) -> FolderUsage:
        """Sum current object sizes across every page of the parent prefix."""
        prefix = f"{self._cleanup_prefix()}{self._hash_segment(folder)}/"
        target_key = self._object_key(folder, *target) if target is not None else None
        used = replaced = 0
        exists = False
        after: str | None = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix, "MaxKeys": 1000}
            # Advance by key, not by offset: retention can remove earlier keys
            # between pages. This assumes a general-purpose, ordered S3 listing.
            if after is not None:
                kwargs["StartAfter"] = after
            response = await self._call("list_objects_v2", **kwargs)
            previous = after
            for item in response.get("Contents", []):
                key = item.get("Key")
                size = item.get("Size")
                if (not isinstance(key, str) or not key.startswith(prefix)
                        or (after is not None and key <= after)
                        or not isinstance(size, int) or size < 0):
                    raise StorageBackendError("Invalid storage quota listing.")
                after = key
                used += size
                if key == target_key:
                    replaced += size
                    exists = True
            if not response.get("IsTruncated"):
                return FolderUsage(used, replaced, exists)
            if after == previous:
                raise StorageBackendError("Storage quota listing did not complete.")

    async def save_file(
        self,
        file: UploadFile,
        folder: str,
        subfolder: str,
        *,
        overwrite: bool = True,
        custom_metadata: dict[str, str] | None = None,
    ) -> None:
        await self._save_object(file, folder, subfolder, overwrite=overwrite,
                                custom_metadata=custom_metadata)

    async def _save_object(
        self, file: UploadFile, folder: str, subfolder: str, *, overwrite: bool,
        custom_metadata: dict[str, str] | None = None,
        if_match: str | None = None, existing_metadata: dict[str, str] | None = None,
        object_options: dict[str, Any] | None = None,
    ) -> None:
        filename = self._validate_filename(file.filename)
        key = self._object_key(folder, subfolder, filename)
        attributes = dict(existing_metadata or {})
        attributes.pop(S3_METADATA_KEY, None)
        if custom_metadata:
            attributes[S3_METADATA_KEY] = encode_metadata(custom_metadata).decode("ascii")

        if not overwrite and await self._object_exists(key):
            raise FileExistsError(f"File {filename} already exists")

        content_type = file.content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        digest = hashlib.sha256()
        total_size = 0
        initial = bytearray()

        while len(initial) < self.multipart_threshold:
            chunk, total_size = await self._read_upload_chunk(
                file,
                min(self.multipart_chunk_size, self.multipart_threshold - len(initial)),
                digest,
                total_size,
            )
            if not chunk:
                sha256 = digest.hexdigest()
                await self._put_small_object(
                    key=key,
                    body=bytes(initial),
                    content_type=content_type,
                    digest=sha256,
                    overwrite=overwrite,
                    attributes=attributes, if_match=if_match, object_options=object_options,
                )
                logger.info("File saved successfully: '{}'", filename)
                return
            initial.extend(chunk)

        # Multipart object metadata must be supplied at initiation. UploadFile
        # is already spooled by Starlette, so pre-hash the remaining bytes and
        # rewind without allocating a second full-file buffer. Keep the initial
        # digest for verification during the actual transfer.
        expected_digest = digest.copy()
        checked_size = total_size
        while True:
            chunk, checked_size = await self._read_upload_chunk(
                file, self.multipart_chunk_size, expected_digest, checked_size
            )
            if not chunk:
                break
        await file.seek(total_size)

        await self._multipart_upload(
            file=file,
            key=key,
            initial_buffer=initial,
            content_type=content_type,
            digest=digest,
            total_size=total_size,
            overwrite=overwrite,
            expected_sha256=expected_digest.hexdigest(),
            attributes=attributes, if_match=if_match, object_options=object_options,
        )

        logger.info("File saved successfully: '{}'", filename)

    async def read_file(self, folder: str, subfolder: str, filename: str) -> bytes:
        key = self._object_key(folder, subfolder, filename)
        response = await self._get_object(key)
        return await self._read_body(response["Body"])

    async def get_download(self, folder: str, subfolder: str, filename: str) -> StorageDownload:
        key = self._object_key(folder, subfolder, filename)
        response = await self._get_object(key)
        content_type = response.get("ContentType") or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        return StorageDownload(
            filename=filename,
            content_type=content_type,
            size=int(response.get("ContentLength", 0)),
            stream=self._iter_body(response["Body"]),
        )

    async def _snapshot_download(self, response: dict[str, Any], filename: str) -> StorageDownload:
        try:
            attributes = read_s3_metadata(response)
        except Exception:
            await self._close_body(response["Body"])
            raise
        return StorageDownload(
            filename=filename,
            content_type=response.get("ContentType") or mimetypes.guess_type(filename)[0] or "application/octet-stream",
            size=int(response.get("ContentLength", 0)),
            stream=self._iter_body(response["Body"]),
            custom_metadata=attributes,
        )

    async def get_copy_source(
        self, source: tuple[str, str, str], destination: tuple[str, str, str],
    ) -> StorageDownload:
        return await self._snapshot_download(await self._get_object(self._object_key(*source)), source[2])

    async def replace_custom_metadata(
        self, folder: str, subfolder: str, filename: str, value: dict[str, str],
    ) -> None:
        """Rewrite one snapshot using a conditional write, never a post-upload tag."""
        key = self._object_key(folder, subfolder, filename)
        etag: str | None = None
        original_metadata: dict[str, str] = {}
        object_options: dict[str, Any] = {}

        async def resolve():
            nonlocal etag, original_metadata, object_options
            response = await self._get_object(key)
            etag = response.get("ETag")
            if not isinstance(etag, str) or not etag.strip() or etag.strip() == "*":
                await self._close_body(response["Body"])
                raise StorageBackendError("Storage did not provide a usable source ETag.")
            try:
                original_metadata = dict(response.get("Metadata") or {})
                object_options = {key: response[key] for key in _REWRITE_PROPERTIES
                                  if response.get(key) is not None}
                # A rewrite replaces object tags too. Refuse to write if we cannot
                # read them, rather than silently dropping externally managed tags.
                tag_kwargs = {"Bucket": self.bucket, "Key": key}
                if response.get("VersionId"):
                    tag_kwargs["VersionId"] = response["VersionId"]
                tagging = await self._call("get_object_tagging", **tag_kwargs)
                tags = tagging["TagSet"]
                if tags:
                    object_options["Tagging"] = urlencode([(tag["Key"], tag["Value"]) for tag in tags])
            except BaseException:
                await self._close_body(response["Body"])
                raise
            return StorageDownload(
                filename=filename,
                content_type=response.get("ContentType") or "application/octet-stream",
                size=int(response.get("ContentLength", 0)),
                stream=self._iter_body(response["Body"]),
            ), None

        async with stage_download(resolve, filename) as staged:
            await self._save_object(staged.file, folder, subfolder, overwrite=True,
                                    custom_metadata=value, if_match=etag, existing_metadata=original_metadata,
                                    object_options=object_options)

    async def get_move_source(
        self, source: tuple[str, str, str], destination: tuple[str, str, str],
    ) -> tuple[StorageDownload, Callable[[], Awaitable[None]]]:
        """Bind conditional deletion to the ETag returned with the actual GET body."""
        key = self._object_key(*source)
        response = await self._get_object(key)
        etag = response.get("ETag")
        if not isinstance(etag, str) or not etag.strip() or etag.strip() == "*":
            await self._close_body(response["Body"])
            raise StorageBackendError("Storage did not provide a usable source ETag.")
        download = await self._snapshot_download(response, source[2])

        async def delete_source() -> None:
            # Never fall back to an unconditional deletion, even on unsupported providers.
            await self._call("delete_object", Bucket=self.bucket, Key=key, IfMatch=etag)

        return download, delete_source

    async def delete_file(self, folder: str, subfolder: str, filename: str) -> bool:
        key = self._object_key(folder, subfolder, filename)
        if not await self._object_exists(key):
            raise FileNotFoundError(key)
        await self._call("delete_object", Bucket=self.bucket, Key=key)
        logger.info("File deleted: '{}/{}/{}'", folder, subfolder, filename)
        return True

    async def _list_direct_objects(
        self,
        folder: str,
        subfolder: str,
        *,
        target_count: int | None = None,
        after: str | None = None,
    ) -> list[dict[str, Any]]:
        prefix = self._folder_key_prefix(folder, subfolder)
        continuation_token: str | None = None
        direct_objects: list[dict[str, Any]] = []

        while True:
            kwargs: dict[str, Any] = {
                "Bucket": self.bucket,
                "Prefix": prefix,
                "MaxKeys": 1000,
            }
            if continuation_token:
                kwargs["ContinuationToken"] = continuation_token
            elif after is not None:
                kwargs["StartAfter"] = f"{prefix}{after}"

            response = await self._call("list_objects_v2", **kwargs)
            for item in response.get("Contents", []):
                key = str(item["Key"])
                relative = key[len(prefix) :] if key.startswith(prefix) else ""
                if not relative or "/" in relative:
                    continue
                direct_objects.append(item)
                if target_count is not None and len(direct_objects) >= target_count:
                    return direct_objects

            if not response.get("IsTruncated"):
                break
            continuation_token = response.get("NextContinuationToken")
            if not continuation_token:
                break

        return direct_objects

    async def _folder_has_objects(self, folder: str, subfolder: str) -> bool:
        objects = await self._list_direct_objects(folder, subfolder, target_count=1)
        return bool(objects)

    async def list_files(self, folder: str, subfolder: str) -> list[str]:
        prefix = self._folder_key_prefix(folder, subfolder)
        objects = await self._list_direct_objects(folder, subfolder)
        if not objects:
            raise FolderNotFoundError(folder=folder, subfolder=subfolder)
        return [str(item["Key"])[len(prefix) :] for item in objects]

    async def list_files_page(
        self,
        folder: str,
        subfolder: str,
        *,
        limit: int,
        after: str | None,
    ) -> tuple[list[str], bool]:
        prefix = self._folder_key_prefix(folder, subfolder)
        objects = await self._list_direct_objects(folder, subfolder, target_count=limit + 1, after=after)
        if not objects:
            if after is not None and await self._folder_has_objects(folder, subfolder):
                return [], False
            raise FolderNotFoundError(folder=folder, subfolder=subfolder)
        names = [str(item["Key"])[len(prefix) :] for item in objects]
        return names[:limit], len(names) > limit

    @staticmethod
    def _metadata_sha256(response: dict[str, Any]) -> str | None:
        value = str((response.get("Metadata") or {}).get(_SHA256_METADATA_KEY, ""))
        if len(value) == 64 and all(char in "0123456789abcdef" for char in value.lower()):
            return value.lower()
        return None

    async def _calculate_body_sha256(self, body: Any) -> str:
        digest = hashlib.sha256()
        try:
            while True:
                chunk = await self._read_body_chunk(body, self.download_chunk_size)
                if not chunk:
                    break
                digest.update(chunk)
        finally:
            await self._close_body(body)
        return digest.hexdigest()

    @staticmethod
    def _format_modified_at(value: Any) -> str:
        if isinstance(value, datetime):
            modified = value
        else:
            modified = datetime.fromisoformat(str(value))
        if modified.tzinfo is None:
            modified = modified.replace(tzinfo=timezone.utc)
        return modified.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    async def _content_metadata(self, folder: str, subfolder: str, filename: str) -> tuple[dict[str, Any], str]:
        key = self._object_key(folder, subfolder, filename)
        head = await self._call("head_object", Bucket=self.bucket, Key=key)
        sha256 = self._metadata_sha256(head)
        if sha256 is None:
            head = await self._get_object(key)
            sha256 = await self._calculate_body_sha256(head["Body"])
        return head, sha256

    def _content_fields(self, head: dict[str, Any], filename: str, sha256: str) -> dict[str, object]:
        return {
            "filename": filename, "size": int(head.get("ContentLength", 0)),
            "content_type": head.get("ContentType") or mimetypes.guess_type(filename)[0] or "application/octet-stream",
            "modified_at": self._format_modified_at(head["LastModified"]), "sha256": sha256,
        }

    async def get_content_snapshot(self, folder: str, subfolder: str, filename: str) -> ContentSnapshot:
        head, digest = await self._content_metadata(folder, subfolder, filename)
        etag = head.get("ETag")
        if not isinstance(etag, str) or not etag.strip() or etag.strip() == "*":
            etag = None
        if etag is None and self._metadata_sha256(head) is None:
            raise StorageBackendError("Storage did not provide a usable source identity.")
        return ContentSnapshot(self._content_fields(head, filename, digest), identity=etag)

    @asynccontextmanager
    async def open_snapshot_download(self, folder: str, subfolder: str, filename: str,
                                     snapshot: ContentSnapshot) -> AsyncIterator[StorageDownload]:
        response = await self._get_object(self._object_key(folder, subfolder, filename))
        body = response["Body"]
        try:
            digest = self._metadata_sha256(response)
            actual_etag = response.get("ETag")
            if ((actual_etag is not None and snapshot.identity is not None and actual_etag != snapshot.identity)
                    or (digest is None and (snapshot.identity is None or actual_etag != snapshot.identity))
                    or self._content_fields(response, filename, digest or str(snapshot.metadata["sha256"])) != snapshot.metadata):
                raise StorageConflictError()

            async def chunks():
                while chunk := await self._read_body_chunk(body, self.download_chunk_size):
                    yield chunk

            yield StorageDownload(filename=filename, content_type=str(snapshot.metadata["content_type"]),
                                  size=int(snapshot.metadata["size"]), stream=chunks())
        finally:
            await self._close_body(body)

    async def delete_content_snapshot(self, folder: str, subfolder: str, filename: str,
                                      snapshot: ContentSnapshot) -> None:
        if not isinstance(snapshot.identity, str) or not snapshot.identity:
            raise StorageBackendError("Storage did not provide a usable source ETag.")
        await self._call("delete_object", Bucket=self.bucket,
                         Key=self._object_key(folder, subfolder, filename), IfMatch=snapshot.identity)

    async def get_file_metadata(self, folder: str, subfolder: str, filename: str) -> dict[str, object]:
        head, sha256 = await self._content_metadata(folder, subfolder, filename)
        return {**self._content_fields(head, filename, sha256), "custom_metadata": read_s3_metadata(head)}

    async def list_file_metadata(self, folder: str, subfolder: str) -> list[dict[str, object]]:
        filenames = await self.list_files(folder, subfolder)
        return [await self.get_file_metadata(folder, subfolder, filename) for filename in filenames]

    async def list_file_metadata_page(
        self,
        folder: str,
        subfolder: str,
        *,
        limit: int,
        after: str | None,
    ) -> tuple[list[dict[str, object]], bool]:
        filenames, has_more = await self.list_files_page(folder, subfolder, limit=limit, after=after)
        metadata = [await self.get_file_metadata(folder, subfolder, filename) for filename in filenames]
        return metadata, has_more

    async def cleanup_old_files(self) -> int:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=settings.MAX_FILE_AGE_HOURS)
        prefix = self._cleanup_prefix()
        continuation_token: str | None = None
        keys_to_delete: list[dict[str, str]] = []

        while True:
            kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix, "MaxKeys": 1000}
            if continuation_token:
                kwargs["ContinuationToken"] = continuation_token
            response = await self._call("list_objects_v2", **kwargs)
            for item in response.get("Contents", []):
                modified = item.get("LastModified")
                if isinstance(modified, datetime):
                    if modified.tzinfo is None:
                        modified = modified.replace(tzinfo=timezone.utc)
                    if modified < cutoff:
                        keys_to_delete.append({"Key": str(item["Key"])})

            if not response.get("IsTruncated"):
                break
            continuation_token = response.get("NextContinuationToken")
            if not continuation_token:
                break

        deleted = 0
        for start in range(0, len(keys_to_delete), 1000):
            batch = keys_to_delete[start : start + 1000]
            result = await self._call(
                "delete_objects",
                Bucket=self.bucket,
                Delete={"Objects": batch, "Quiet": True},
            )
            # Quiet mode normally omits Deleted entries, so count requested keys
            # unless S3 explicitly reports per-object errors.
            errors = result.get("Errors", [])
            if errors:
                logger.bind(failed_objects=len(errors)).warning("S3 retention batch partially failed")
                # Do not silently report a successful cleanup cycle. The next
                # cycle will list remaining expired objects again.
                raise StorageBackendError()
            deleted += len(batch)

        return deleted
