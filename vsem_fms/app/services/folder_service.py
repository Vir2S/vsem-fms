"""Inventory and bounded deletion of populated logical folders."""
from collections import defaultdict
from typing import Annotated

from fastapi import Depends, HTTPException
from loguru import logger

from vsem_fms.app.exceptions.file_exceptions import StorageBackendError, storage_error_status
from vsem_fms.app.schemas.folder_schemas import FolderSummary
from vsem_fms.app.storage.base import StorageBackend
from vsem_fms.app.storage.dependencies import get_storage_backend
from vsem_fms.app.storage.folders import FolderEntry

MAX_FOLDER_DELETE_FILES = 1000


class FolderService:
    def __init__(self, backend: Annotated[StorageBackend, Depends(get_storage_backend)]):
        self.backend = backend

    @staticmethod
    def summarize(entries: list[FolderEntry], *, subfolders: bool = False) -> list[FolderSummary]:
        counts: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for entry in entries:
            key = entry.subfolder_id if subfolders else entry.folder_id
            counts[key][0] += 1
            counts[key][1] += entry.size
        return [FolderSummary(storage_id=key, file_count=count, used_bytes=size)
                for key, (count, size) in sorted(counts.items())]

    async def inventory(self, folder: str | None = None, subfolder: str | None = None) -> list[FolderEntry]:
        entries = await self.backend.list_folder_entries(folder, subfolder)
        if folder is not None and not entries:
            raise HTTPException(status_code=404, detail="Folder contains no managed files or does not exist.")
        return entries

    async def delete(self, folder: str, subfolder: str | None = None) -> int:
        entries = await self.backend.list_folder_entries(folder, subfolder, max_entries=MAX_FOLDER_DELETE_FILES + 1)
        if not entries:
            raise HTTPException(status_code=404, detail="Folder contains no managed files or does not exist.")
        if len(entries) > MAX_FOLDER_DELETE_FILES:
            raise HTTPException(status_code=409, detail="Folder exceeds the deletion limit; use smaller subfolders or bulk delete.")
        if any(entry.identity is None for entry in entries):
            raise StorageBackendError("Storage did not provide deletion preconditions.")
        deleted = 0
        for entry in sorted(entries, key=lambda item: (item.folder_id, item.subfolder_id, item.filename)):
            try:
                await self.backend.delete_folder_entry(entry)
            except Exception as exc:
                status = storage_error_status(exc) if isinstance(exc, StorageBackendError) else 500
                logger.bind(deleted_count=deleted, snapshot_count=len(entries),
                            error_type=type(exc).__name__).warning("Folder deletion incomplete")
                raise HTTPException(status_code=status, detail={
                    "message": "Folder deletion incomplete; verify remaining files before retrying.",
                    "deleted_count": deleted,
                    "unconfirmed_count": len(entries) - deleted,
                }) from None
            deleted += 1
        return deleted
