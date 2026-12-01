from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator, Awaitable, Callable

from anyio import CancelScope
from fastapi import UploadFile

from vsem_fms.app.exceptions.file_exceptions import StorageBackendError
from vsem_fms.app.storage.folders import FolderEntry


@dataclass(frozen=True, slots=True)
class StorageDownload:
    """Backend-neutral description of a downloadable stored object."""

    filename: str
    content_type: str
    size: int | None = None
    local_path: str | None = None
    stream: AsyncIterator[bytes] | None = None
    custom_metadata: dict[str, str] | None = None


@dataclass(frozen=True, slots=True)
class ContentSnapshot:
    """Content validators and optional backend identity for a later download."""

    metadata: dict[str, object]
    download: StorageDownload | None = None
    identity: str | tuple[int, ...] | None = None


@dataclass(frozen=True, slots=True)
class FolderUsage:
    """Stored bytes and bytes replaced by an optional target upload."""

    used_bytes: int
    replaced_bytes: int = 0
    target_exists: bool = False


class StorageBackend(ABC):
    """Storage contract consumed by the application service layer."""

    async def aclose(self) -> None:
        """Release resources owned by the backend, if any."""

    async def check_ready(self) -> None:
        """Raise if the backend cannot serve requests. Opt in for custom backends."""
        raise NotImplementedError("Storage readiness is not implemented")

    async def get_folder_usage(
        self, folder: str, *, target: tuple[str, str] | None = None,
    ) -> FolderUsage:
        """Measure a logical parent folder without downloading file contents."""
        raise StorageBackendError("Storage quota accounting is not supported by this backend.")

    async def list_folder_entries(
        self, folder: str | None = None, subfolder: str | None = None,
        *, max_entries: int | None = None,
    ) -> list[FolderEntry]:
        """Inventory current files; optional limit bounds destructive snapshots."""
        raise StorageBackendError("Folder management is not supported by this backend.")

    async def delete_folder_entry(self, entry: FolderEntry) -> None:
        """Delete only the recorded file identity, not a logical alias."""
        raise StorageBackendError("Folder management is not supported by this backend.")

    async def replace_custom_metadata(
        self, folder: str, subfolder: str, filename: str, value: dict[str, str],
    ) -> None:
        """Replace user attributes without changing logical file contents."""
        raise StorageBackendError("Custom metadata is not supported by this backend.")

    @abstractmethod
    async def save_file(
        self,
        file: UploadFile,
        folder: str,
        subfolder: str,
        *,
        overwrite: bool = True,
        custom_metadata: dict[str, str] | None = None,
    ) -> None:
        """Persist one logical file."""

    @abstractmethod
    async def read_file(self, folder: str, subfolder: str, filename: str) -> bytes:
        """Read one logical file into memory for inline text responses."""

    @abstractmethod
    async def get_download(self, folder: str, subfolder: str, filename: str) -> StorageDownload:
        """Return a backend-neutral binary download descriptor."""

    async def get_content_snapshot(self, folder: str, subfolder: str, filename: str) -> ContentSnapshot:
        return ContentSnapshot(await self.get_file_metadata(folder, subfolder, filename))

    @asynccontextmanager
    async def open_snapshot_download(self, folder: str, subfolder: str, filename: str,
                                     snapshot: ContentSnapshot) -> AsyncIterator[StorageDownload]:
        download = snapshot.download or await self.get_download(folder, subfolder, filename)
        try:
            yield download
        finally:
            close = getattr(download.stream, "aclose", None)
            if close is not None:
                with CancelScope(shield=True):
                    await close()

    async def delete_content_snapshot(self, folder: str, subfolder: str, filename: str,
                                      snapshot: ContentSnapshot) -> None:
        """Delete only the recorded identity; custom backends must opt in."""
        raise StorageBackendError("Conditional deletion is not supported by this backend.")

    async def get_copy_source(
        self, source: tuple[str, str, str], destination: tuple[str, str, str],
    ) -> StorageDownload:
        """Resolve a copy source; backends may reject physical path aliases."""
        return await self.get_download(*source)

    async def get_move_source(
        self, source: tuple[str, str, str], destination: tuple[str, str, str],
    ) -> tuple[StorageDownload, Callable[[], Awaitable[None]]]:
        """Return a snapshot and its guarded deletion operation; fail closed by default."""
        raise StorageBackendError("Safe file move is not supported by this backend.")

    @abstractmethod
    async def delete_file(self, folder: str, subfolder: str, filename: str) -> bool:
        """Delete one logical file."""

    @abstractmethod
    async def list_files(self, folder: str, subfolder: str) -> list[str]:
        """List logical filenames."""

    @abstractmethod
    async def list_files_page(
        self,
        folder: str,
        subfolder: str,
        *,
        limit: int,
        after: str | None,
    ) -> tuple[list[str], bool]:
        """List one deterministic cursor page of logical filenames."""

    @abstractmethod
    async def get_file_metadata(self, folder: str, subfolder: str, filename: str) -> dict[str, object]:
        """Return public metadata for one logical file."""

    @abstractmethod
    async def list_file_metadata(self, folder: str, subfolder: str) -> list[dict[str, object]]:
        """Return public metadata for all listable files."""

    @abstractmethod
    async def list_file_metadata_page(
        self,
        folder: str,
        subfolder: str,
        *,
        limit: int,
        after: str | None,
    ) -> tuple[list[dict[str, object]], bool]:
        """Return one deterministic cursor page of file metadata."""

    @abstractmethod
    async def cleanup_old_files(self) -> int:
        """Delete expired files and return the number removed."""
