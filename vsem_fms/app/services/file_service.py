import errno
import hashlib
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import PurePosixPath
from typing import Annotated
from urllib.parse import quote

from anyio import open_file
from fastapi import Depends, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from loguru import logger
from starlette.datastructures import Headers

from vsem_fms.app.config import settings
from vsem_fms.app.constants import TEXT_EXTENSIONS
from vsem_fms.app.core.quotas import StorageQuotas
from vsem_fms.app.core.conditional import conditional_result, file_validators, precondition_status
from vsem_fms.app.core.pagination import DEFAULT_PAGE_SIZE, decode_cursor, encode_cursor
from vsem_fms.app.exceptions.file_exceptions import (
    CopyStagingSpaceError,
    MoveIncompleteError, StorageConflictError, StorageTimeoutError, StorageUnavailableError, StorageBackendError,
    FileAlreadyExistsError,
    InvalidCursorError,
    FileNotFound,
    FileSizeError,
    FileWriteError,
    InvalidFileEncodingError,
    InvalidFileNameError,
)
from vsem_fms.app.schemas.copy_schemas import CopyRequest
from vsem_fms.app.schemas.upload_schemas import UploadRequest
from vsem_fms.app.storage.base import StorageBackend, StorageDownload
from vsem_fms.app.storage.dependencies import get_storage_backend
from vsem_fms.app.storage.copy import stage_copy


class FileService:
    """Application service for file operations."""

    def __init__(
        self,
        storage_backend: Annotated[StorageBackend, Depends(get_storage_backend)],
    ):
        self.storage_backend = storage_backend

    async def upload_file(self, file: UploadFile, upload_data: UploadRequest,
                          custom_metadata: dict[str, str] | None = None) -> str:
        """Validate and save a file, returning only its logical API path."""
        try:
            kwargs = upload_data.model_dump()
            if custom_metadata:
                kwargs["custom_metadata"] = custom_metadata
            await self.storage_backend.save_file(file=file, **kwargs)
        except FileExistsError as exc:
            raise FileAlreadyExistsError(file_name=file.filename or "") from exc
        except FileSizeError:
            raise
        except ValueError as exc:
            raise InvalidFileNameError(file_name=file.filename) from exc
        except OSError as exc:
            logger.exception("Failed to write file '{}'", file.filename)
            raise FileWriteError(path=file.filename or "<unknown>") from exc

        filename = file.filename or ""
        return str(PurePosixPath(upload_data.folder) / upload_data.subfolder / filename)

    async def copy_file(self, data: CopyRequest, quotas: StorageQuotas) -> str:
        """Copy a staged snapshot using the existing upload and quota contracts."""
        source, destination = data.source, data.destination
        upload = UploadRequest(
            folder=destination.folder, subfolder=destination.subfolder, overwrite=data.overwrite,
        )
        try:
            async with stage_copy(self.storage_backend, source.parts(), destination.parts()) as staged:
                async with quotas.guard(destination.folder):
                    return await self._save_staged(staged.file, upload, quotas, staged.custom_metadata)
        except FileNotFoundError as exc:
            raise FileNotFound(folder=source.folder, subfolder=source.subfolder,
                               file_name=source.filename) from exc
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise CopyStagingSpaceError() from exc
            raise FileWriteError(path=destination.filename) from exc

    async def _save_staged(self, file: UploadFile, upload: UploadRequest, quotas: StorageQuotas,
                           custom_metadata: dict[str, str] | None = None) -> str:
        limit = settings.STORAGE_FOLDER_QUOTAS_BYTES.get(upload.folder)
        if limit is not None:
            await quotas.check_upload(
                self.storage_backend, file, upload.folder, upload.subfolder,
                overwrite=upload.overwrite, limit=limit,
            )
        return await self.upload_file(file, upload, custom_metadata)

    async def move_file(self, data: CopyRequest, quotas: StorageQuotas) -> str:
        """Commit the destination first; never delete a changed or unverified source."""
        source, destination = data.source, data.destination
        upload = UploadRequest(folder=destination.folder, subfolder=destination.subfolder,
                               overwrite=data.overwrite)
        try:
            async with quotas.guard_many(source.folder, destination.folder):
                async with stage_copy(self.storage_backend, source.parts(), destination.parts(), move=True) as staged:
                    if staged.delete_source is None:
                        raise StorageBackendError("Safe source deletion is unavailable.")
                    path = await self._save_staged(staged.file, upload, quotas, staged.custom_metadata)
                    try:
                        await staged.delete_source()
                    except Exception as exc:
                        # Keep the committed copy even if deletion fails or is ambiguous.
                        if isinstance(exc, (StorageConflictError, FileNotFoundError)):
                            code = 409
                        elif isinstance(exc, StorageTimeoutError):
                            code = 504
                        elif isinstance(exc, StorageUnavailableError):
                            code = 503
                        elif isinstance(exc, StorageBackendError):
                            code = 502
                        else:
                            code = 500
                        logger.bind(storage_error=type(exc).__name__).warning("Move source deletion unconfirmed")
                        raise MoveIncompleteError(path, code) from exc
                    return path
        except FileNotFoundError as exc:
            raise FileNotFound(folder=source.folder, subfolder=source.subfolder,
                               file_name=source.filename) from exc
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise CopyStagingSpaceError() from exc
            raise FileWriteError(path=destination.filename) from exc

    async def replace_custom_metadata(
        self, folder: str, subfolder: str, filename: str, value: dict[str, str],
    ) -> None:
        try:
            await self.storage_backend.replace_custom_metadata(folder, subfolder, filename, value)
        except FileNotFoundError as exc:
            raise FileNotFound(folder=folder, subfolder=subfolder, file_name=filename) from exc
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise CopyStagingSpaceError() from exc
            raise StorageBackendError("Unable to update custom metadata.") from exc

    async def list_files(self, folder: str, subfolder: str) -> list[str]:
        return await self.storage_backend.list_files(folder=folder, subfolder=subfolder)

    @staticmethod
    def _decode_cursor(cursor: str | None) -> str | None:
        if cursor is None:
            return None
        try:
            return decode_cursor(cursor)
        except ValueError as exc:
            raise InvalidCursorError() from exc

    @staticmethod
    def _page_response(items: list[object], has_more: bool) -> dict[str, object]:
        next_cursor = encode_cursor(str(items[-1])) if has_more and items else None
        return {
            "files": items,
            "has_more": has_more,
            "next_cursor": next_cursor,
        }

    async def list_files_page(
        self,
        folder: str,
        subfolder: str,
        *,
        limit: int | None,
        cursor: str | None,
    ) -> dict[str, object]:
        """Return one cursor page while preserving the legacy unpaginated API separately."""
        after = self._decode_cursor(cursor)
        files, has_more = await self.storage_backend.list_files_page(
            folder=folder,
            subfolder=subfolder,
            limit=limit or DEFAULT_PAGE_SIZE,
            after=after,
        )
        return self._page_response(files, has_more)

    async def read_file(self, folder: str, subfolder: str, file_name: str) -> bytes:
        try:
            return await self.storage_backend.read_file(folder=folder, subfolder=subfolder, filename=file_name)
        except FileNotFoundError as exc:
            raise FileNotFound(folder=folder, subfolder=subfolder, file_name=file_name) from exc
        except ValueError as exc:
            raise InvalidFileNameError(file_name=file_name) from exc

    async def _get_download(self, folder: str, subfolder: str, filename: str) -> StorageDownload:
        try:
            return await self.storage_backend.get_download(
                folder=folder,
                subfolder=subfolder,
                filename=filename,
            )
        except FileNotFoundError as exc:
            raise FileNotFound(folder=folder, subfolder=subfolder, file_name=filename) from exc
        except ValueError as exc:
            raise InvalidFileNameError(file_name=filename) from exc

    async def prepare_response(self, folder: str, subfolder: str, filename: str) -> Response:
        """Return inline JSON for UTF-8 text and backend-neutral streamed binary responses."""
        extension = os.path.splitext(filename)[1].lower()

        if extension in TEXT_EXTENSIONS:
            content = await self.read_file(folder=folder, subfolder=subfolder, file_name=filename)
            try:
                return JSONResponse({"filename": filename, "content": content.decode("utf-8")})
            except UnicodeDecodeError as exc:
                raise InvalidFileEncodingError() from exc

        download = await self._get_download(folder=folder, subfolder=subfolder, filename=filename)
        if download.local_path is not None:
            return FileResponse(
                path=download.local_path,
                media_type=download.content_type,
                filename=download.filename,
            )

        if download.stream is not None:
            headers = {
                "Content-Disposition": f"attachment; filename*=utf-8''{quote(download.filename)}",
            }
            if download.size is not None:
                headers["Content-Length"] = str(download.size)
            return StreamingResponse(
                download.stream,
                media_type=download.content_type,
                headers=headers,
            )

        raise RuntimeError("Storage backend returned a download without a local path or stream")

    @asynccontextmanager
    async def conditional_content(
        self, folder: str, subfolder: str, filename: str, headers: Headers,
    ) -> AsyncIterator[Response]:
        """Resolve validators before streaming, keeping the download snapshot alive."""
        try:
            snapshot = await self.storage_backend.get_content_snapshot(folder, subfolder, filename)
            validators = file_validators(snapshot.metadata)
            is_text = os.path.splitext(filename)[1].lower() in TEXT_EXTENSIONS
            if not is_text:
                result = conditional_result(headers, validators)
                if result is not None:
                    yield result
                    return
            async with self.storage_backend.open_snapshot_download(folder, subfolder, filename, snapshot) as download:
                if is_text:
                    if download.local_path is not None:
                        async with await open_file(download.local_path, "rb") as source:
                            content = await source.read()
                    elif download.stream is not None:
                        content = b"".join([chunk async for chunk in download.stream])
                    else:
                        raise StorageBackendError()
                    if hashlib.sha256(content).hexdigest() != snapshot.metadata["sha256"]:
                        raise StorageConflictError()
                    try:
                        payload = {"filename": filename, "content": content.decode("utf-8")}
                    except UnicodeDecodeError as exc:
                        raise InvalidFileEncodingError() from exc
                    yield conditional_result(headers, validators) or JSONResponse(payload, headers=validators)
                elif download.local_path is not None:
                    yield FileResponse(download.local_path, media_type=download.content_type,
                                       filename=download.filename, headers=validators)
                elif download.stream is not None:
                    validators["Content-Disposition"] = f"attachment; filename*=utf-8''{quote(download.filename)}"
                    if download.size is not None:
                        validators["Content-Length"] = str(download.size)
                    yield StreamingResponse(download.stream, media_type=download.content_type, headers=validators)
                else:
                    raise StorageBackendError()
        except FileNotFoundError as exc:
            raise FileNotFound(folder=folder, subfolder=subfolder, file_name=filename) from exc
        except ValueError as exc:
            raise InvalidFileNameError(file_name=filename) from exc

    async def get_file_metadata(self, folder: str, subfolder: str, filename: str) -> dict[str, object]:
        """Return public metadata for one logical file."""
        try:
            return await self.storage_backend.get_file_metadata(
                folder=folder,
                subfolder=subfolder,
                filename=filename,
            )
        except FileNotFoundError as exc:
            raise FileNotFound(folder=folder, subfolder=subfolder, file_name=filename) from exc
        except ValueError as exc:
            raise InvalidFileNameError(file_name=filename) from exc

    async def list_file_metadata(self, folder: str, subfolder: str) -> list[dict[str, object]]:
        """Return public metadata for all listable files in a logical folder."""
        return await self.storage_backend.list_file_metadata(folder=folder, subfolder=subfolder)

    async def list_file_metadata_page(
        self,
        folder: str,
        subfolder: str,
        *,
        limit: int | None,
        cursor: str | None,
    ) -> dict[str, object]:
        """Return one metadata page and compute checksums only for that page."""
        after = self._decode_cursor(cursor)
        files, has_more = await self.storage_backend.list_file_metadata_page(
            folder=folder,
            subfolder=subfolder,
            limit=limit or DEFAULT_PAGE_SIZE,
            after=after,
        )
        next_cursor = encode_cursor(str(files[-1]["filename"])) if has_more and files else None
        return {
            "files": files,
            "has_more": has_more,
            "next_cursor": next_cursor,
        }

    async def conditional_delete(self, folder: str, subfolder: str, filename: str, headers: Headers) -> None:
        """Check preconditions under the caller's folder guard before deleting."""
        try:
            snapshot = await self.storage_backend.get_content_snapshot(folder, subfolder, filename)
            if precondition_status(headers, file_validators(snapshot.metadata), method="DELETE") is not None:
                raise HTTPException(412, "File precondition failed.")
            try:
                await self.storage_backend.delete_content_snapshot(folder, subfolder, filename, snapshot)
            except StorageConflictError as exc:
                raise HTTPException(412, "File precondition failed.") from exc
        except FileNotFoundError as exc:
            raise FileNotFound(folder=folder, subfolder=subfolder, file_name=filename) from exc
        except ValueError as exc:
            raise InvalidFileNameError(file_name=filename) from exc

    async def delete_file(self, folder: str, subfolder: str, filename: str) -> None:
        try:
            await self.storage_backend.delete_file(folder=folder, subfolder=subfolder, filename=filename)
        except FileNotFoundError as exc:
            raise FileNotFound(folder=folder, subfolder=subfolder, file_name=filename) from exc
        except ValueError as exc:
            raise InvalidFileNameError(file_name=filename) from exc
