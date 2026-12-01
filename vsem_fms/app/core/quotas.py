"""Opt-in logical folder storage budgets for a single API worker."""
from asyncio import Lock
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from os import SEEK_END

from anyio import to_thread
from fastapi import UploadFile

from vsem_fms.app.config import settings
from vsem_fms.app.exceptions.file_exceptions import (
    FileAlreadyExistsError, FileSizeError, InvalidFileNameError, StorageQuotaExceededError,
)
from vsem_fms.app.storage.base import StorageBackend


class StorageQuotas:
    """Serialize API mutations for logical folders on one event loop.

    Entries are retained only while an operation holds or waits for the lock.
    No usage cache or reservation survives a failed request.
    """

    def __init__(self) -> None:
        self._locks: dict[str, tuple[Lock, int]] = {}

    @asynccontextmanager
    async def guard(self, folder: str) -> AsyncIterator[None]:
        lock, count = self._locks.get(folder, (Lock(), 0))
        self._locks[folder] = (lock, count + 1)
        try:
            async with lock:
                yield
        finally:
            _, remaining = self._locks[folder]
            if remaining == 1:
                del self._locks[folder]
            else:
                self._locks[folder] = (lock, remaining - 1)

    @asynccontextmanager
    async def guard_many(self, *folders: str) -> AsyncIterator[None]:
        """Acquire distinct folder locks in a stable order to prevent move deadlocks."""
        async with AsyncExitStack() as stack:
            for folder in sorted(set(folders)):
                await stack.enter_async_context(self.guard(folder))
            yield

    @staticmethod
    async def check_upload(
        backend: StorageBackend, file: UploadFile, folder: str, subfolder: str,
        *, overwrite: bool, limit: int,
    ) -> None:
        """Check actual spooled bytes and credit only the target being replaced."""
        filename = file.filename
        if not filename or filename in {".", ".."} or any(c in filename for c in ("/", "\\", "\x00")):
            raise InvalidFileNameError(file_name=filename)

        def measure() -> int:
            # Multipart parsing has already completed. Do not trust Content-Length
            # or allocate a second buffer for the uploaded contents.
            try:
                return file.file.seek(0, SEEK_END)
            finally:
                file.file.seek(0)

        size = await to_thread.run_sync(measure)
        max_size = settings.MAX_FILE_SIZE_MB * 1024 * 1024
        if size > max_size:
            raise FileSizeError(size=size, limit=max_size)
        usage = await backend.get_folder_usage(folder, target=(subfolder, filename))
        if not overwrite and usage.target_exists:
            raise FileAlreadyExistsError(file_name=filename)
        projected = usage.used_bytes - usage.replaced_bytes + size
        if projected > limit:
            raise StorageQuotaExceededError()
