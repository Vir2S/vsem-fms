"""Bounded staging for backend-neutral, overwrite-safe file copies."""
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Awaitable, Callable
from shutil import disk_usage
from tempfile import TemporaryFile, gettempdir

from anyio import CancelScope, open_file, to_thread
from fastapi import UploadFile
from starlette.datastructures import Headers

from vsem_fms.app.config import settings
from vsem_fms.app.exceptions.file_exceptions import (
    FileSizeError, InsufficientStorageError, StorageBackendError,
)
from vsem_fms.app.storage.base import StorageBackend, StorageDownload
from vsem_fms.app.storage.custom_metadata import read_local_metadata


@dataclass(frozen=True, slots=True)
class StagedCopy:
    file: UploadFile
    delete_source: Callable[[], Awaitable[None]] | None = None
    custom_metadata: dict[str, str] | None = None


@asynccontextmanager
async def stage_copy(
    backend: StorageBackend, source: tuple[str, str, str], destination: tuple[str, str, str],
    *, move: bool = False,
) -> AsyncIterator[StagedCopy]:
    """Stage one source snapshot on disk before any destination mutation."""
    async def resolve() -> tuple[StorageDownload, Callable[[], Awaitable[None]] | None]:
        if move:
            return await backend.get_move_source(source, destination)
        return await backend.get_copy_source(source, destination), None

    async with stage_download(resolve, destination[2]) as staged:
        yield staged


@asynccontextmanager
async def stage_download(
    resolve: Callable[[], Awaitable[tuple[StorageDownload, Callable[[], Awaitable[None]] | None]]],
    filename: str,
) -> AsyncIterator[StagedCopy]:
    """Spool a resolved snapshot with bounded space and guaranteed stream closure."""
    max_size = settings.MAX_FILE_SIZE_MB * 1024 * 1024
    staging_dir = gettempdir()
    reserve = settings.MIN_FREE_DISK_SPACE_MB * 1024 * 1024
    with TemporaryFile(mode="w+b", dir=staging_dir) as staged:
        download, delete_source = await resolve()
        custom_metadata = download.custom_metadata
        total = 0

        async def append(chunk: bytes) -> None:
            nonlocal total
            total += len(chunk)
            if total > max_size:
                raise FileSizeError(size=total, limit=max_size)
            if reserve:
                free = (await to_thread.run_sync(disk_usage, staging_dir)).free
                if free - len(chunk) < reserve:
                    raise InsufficientStorageError(free_bytes=free, required_free_bytes=reserve + len(chunk))
            await to_thread.run_sync(staged.write, chunk)

        if download.stream is not None:
            stream = download.stream
            try:
                async for chunk in stream:
                    await append(chunk)
            finally:
                close = getattr(stream, "aclose", None)
                if close is not None:
                    with CancelScope(shield=True):
                        await close()
            if download.size is not None and total != download.size:
                raise StorageBackendError("Incomplete storage copy source.")
        elif download.local_path is not None:
            # Opening the file pins its inode even if another API upload replaces it.
            async with await open_file(download.local_path, "rb") as original:
                custom_metadata = await to_thread.run_sync(read_local_metadata, original.fileno())
                while chunk := await original.read(1024 * 1024):
                    await append(chunk)
        else:
            raise StorageBackendError("Storage backend returned no copy source.")

        await to_thread.run_sync(staged.seek, 0)
        yield StagedCopy(UploadFile(
            file=staged, size=total, filename=filename,
            headers=Headers({"content-type": download.content_type}),
        ), delete_source, custom_metadata)
