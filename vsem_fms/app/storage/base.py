from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import AsyncIterator

from fastapi import UploadFile

from vsem_fms.app.exceptions.file_exceptions import StorageBackendError


@dataclass(frozen=True, slots=True)
class StorageDownload:
    """Backend-neutral description of a downloadable stored object."""

    filename: str
    content_type: str
    size: int | None = None
    local_path: str | None = None
    stream: AsyncIterator[bytes] | None = None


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

    @abstractmethod
    async def save_file(
        self,
        file: UploadFile,
        folder: str,
        subfolder: str,
        *,
        overwrite: bool = True,
    ) -> None:
        """Persist one logical file."""

    @abstractmethod
    async def read_file(self, folder: str, subfolder: str, filename: str) -> bytes:
        """Read one logical file into memory for inline text responses."""

    @abstractmethod
    async def get_download(self, folder: str, subfolder: str, filename: str) -> StorageDownload:
        """Return a backend-neutral binary download descriptor."""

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
