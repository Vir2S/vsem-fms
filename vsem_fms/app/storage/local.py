import hashlib
from bisect import bisect_right
import mimetypes
import os
import shutil
import stat
import tempfile
import time
import uuid
from datetime import datetime, timezone
from contextlib import contextmanager
from typing import Any, Awaitable, Callable

from anyio import Path as AsyncPath
from anyio import open_file, to_thread
from fastapi import UploadFile
from loguru import logger

from vsem_fms.app.config import settings
from vsem_fms.app.exceptions.file_exceptions import (
    FileSizeError,
    FolderNotFoundError,
    InsufficientStorageError,
    InvalidFileNameError,
    StorageUnavailableError,
    StorageConflictError,
    StorageBackendError,
)
from vsem_fms.app.storage.base import ContentSnapshot, FolderUsage, StorageBackend, StorageDownload
from vsem_fms.app.storage.custom_metadata import open_regular_file, read_local_metadata, write_local_metadata
from vsem_fms.app.storage.folders import FolderEntry, is_inventory_file, is_storage_id


class LocalStorageBackend(StorageBackend):
    """Asynchronous filesystem operations for VSEM FMS."""

    def __init__(self) -> None:
        self.base_dir = AsyncPath(settings.STORAGE_PATH)

    async def check_ready(self) -> None:
        """Check root access, available capacity and a disposable local write/read."""
        def probe() -> None:
            directory = str(self.base_dir)
            os.makedirs(directory, exist_ok=True)
            reserve = settings.MIN_FREE_DISK_SPACE_MB * 1024 * 1024
            free = shutil.disk_usage(directory).free
            if free <= reserve:
                raise InsufficientStorageError(free_bytes=free, required_free_bytes=reserve + 1)
            with os.scandir(directory) as entries:
                next(entries, None)
            with tempfile.TemporaryFile(dir=directory) as file:
                file.write(b"fms")
                file.flush()
                file.seek(0)
                if file.read() != b"fms":
                    raise OSError("Storage probe read mismatch")

        await to_thread.run_sync(probe)

    def _hash_value(self, value: Any) -> str:
        return hashlib.sha256(str(value).encode()).hexdigest()

    def _get_hashed_path(
        self,
        folder: str,
        subfolder: str,
        filename: str | None = None,
    ) -> AsyncPath:
        """Build the internal hashed folder/subfolder path."""
        folder_hash = self._hash_value(folder)
        subfolder_hash = self._hash_value(subfolder)
        path = self.base_dir / folder_hash / subfolder_hash
        return path / filename if filename else path

    def _get_hashed_filename(self, original_filename: str) -> str:
        """Return the legacy v1.0.0 hashed filename for backward compatibility."""
        extension = os.path.splitext(original_filename)[1]
        return f"{self._hash_value(original_filename)}{extension}"

    def _get_legacy_hashed_filename(self, original_filename: str) -> str:
        """Backward-compatible alias for the legacy v1.0.0 filename hash helper."""
        return self._get_hashed_filename(original_filename)

    def _validate_filename(self, filename: str | None) -> str:
        """Reject empty or path-like filenames before using them on disk."""
        if not filename or filename in {".", ".."} or "/" in filename or "\\" in filename or "\x00" in filename:
            raise InvalidFileNameError(file_name=filename)
        return filename

    def _file_candidates(self, folder: str, subfolder: str, filename: str) -> tuple[AsyncPath, AsyncPath]:
        """Return the current and legacy storage paths for a logical filename."""
        safe_filename = self._validate_filename(filename)
        current = self._get_hashed_path(folder, subfolder, safe_filename)
        legacy = self._get_hashed_path(folder, subfolder, self._get_hashed_filename(safe_filename))
        return current, legacy

    async def _ensure_dir(self, path: AsyncPath) -> None:
        """Create a directory safely when concurrent requests race to create it."""
        await path.mkdir(parents=True, exist_ok=True)

    async def _check_dir_exists(self, path: AsyncPath, folder: str, subfolder: str) -> None:
        if not await path.exists():
            logger.warning("Directory not found: folder='{}', subfolder='{}'", folder, subfolder)
            raise FolderNotFoundError(folder=folder, subfolder=subfolder)

    async def _check_file_exists(self, file_path: AsyncPath, filename: str) -> None:
        if not await file_path.exists():
            logger.warning("File not found: '{}'", filename)
            raise FileNotFoundError(f"File {filename} not found")

    async def _resolve_file_path(self, folder: str, subfolder: str, filename: str) -> AsyncPath:
        """Resolve a logical filename, including legacy v1.0.0 hashed storage."""
        current, legacy = self._file_candidates(folder, subfolder, filename)
        await self._check_dir_exists(current.parent, folder, subfolder)

        if await current.exists():
            return current
        if await legacy.exists():
            return legacy

        raise FileNotFoundError(f"File {filename} not found")

    async def _ensure_storage_capacity(self, directory: AsyncPath, incoming_bytes: int) -> None:
        """Keep a configured amount of free disk space available during uploads."""
        reserve_bytes = settings.MIN_FREE_DISK_SPACE_MB * 1024 * 1024
        if reserve_bytes <= 0:
            return

        usage = await to_thread.run_sync(shutil.disk_usage, str(directory))
        if usage.free - incoming_bytes < reserve_bytes:
            raise InsufficientStorageError(
                free_bytes=usage.free,
                required_free_bytes=reserve_bytes + incoming_bytes,
            )

    async def _write_file_stream(self, file: UploadFile, directory: AsyncPath) -> AsyncPath:
        """Write upload data to a temporary file and enforce the size limit."""
        await self._ensure_dir(directory)

        max_size = settings.MAX_FILE_SIZE_MB * 1024 * 1024
        total_size = 0
        temp_path = directory / f".upload-{uuid.uuid4().hex}.tmp"

        try:
            async with await open_file(temp_path, "xb") as dest_file:
                while chunk := await file.read(1024 * 1024):
                    total_size += len(chunk)
                    if total_size > max_size:
                        raise FileSizeError(size=total_size, limit=max_size)
                    await self._ensure_storage_capacity(directory, len(chunk))
                    await dest_file.write(chunk)
        except BaseException:
            if await temp_path.exists():
                await temp_path.unlink()
            raise

        return temp_path

    async def _commit_temp_file(self, temp_path: AsyncPath, final_path: AsyncPath, overwrite: bool) -> None:
        """Atomically commit a complete temp file to its final location."""
        if overwrite:
            await to_thread.run_sync(os.replace, str(temp_path), str(final_path))
            return

        try:
            await to_thread.run_sync(os.link, str(temp_path), str(final_path))
        except FileExistsError:
            raise
        finally:
            if await temp_path.exists():
                await temp_path.unlink()

    @staticmethod
    @contextmanager
    def _inventory_directory(path: str, *, dir_fd: int | None = None):
        """Use directory descriptors so a replaced symlink cannot redirect deletion."""
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
        try:
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _inventory_identity(info: os.stat_result) -> tuple[int, ...]:
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    async def list_folder_entries(
        self, folder: str | None = None, subfolder: str | None = None,
        *, max_entries: int | None = None,
    ) -> list[FolderEntry]:
        folder_id = self._hash_value(folder) if folder is not None else None
        subfolder_id = self._hash_value(subfolder) if subfolder is not None else None

        def scan() -> list[FolderEntry]:
            result: list[FolderEntry] = []
            try:
                with self._inventory_directory(str(self.base_dir)) as root_fd:
                    with os.scandir(root_fd) as parents:
                        for parent in parents:
                            if (not is_storage_id(parent.name) or (folder_id is not None and parent.name != folder_id)
                                    or not parent.is_dir(follow_symlinks=False)):
                                continue
                            try:
                                with self._inventory_directory(parent.name, dir_fd=root_fd) as parent_fd:
                                    with os.scandir(parent_fd) as children:
                                        for child in children:
                                            if (not is_storage_id(child.name) or (subfolder_id is not None and child.name != subfolder_id)
                                                    or not child.is_dir(follow_symlinks=False)):
                                                continue
                                            try:
                                                with self._inventory_directory(child.name, dir_fd=parent_fd) as child_fd:
                                                    with os.scandir(child_fd) as files:
                                                        for entry in files:
                                                            if not is_inventory_file(entry.name):
                                                                continue
                                                            try:
                                                                info = entry.stat(follow_symlinks=False)
                                                            except FileNotFoundError:
                                                                continue
                                                            if not stat.S_ISREG(info.st_mode):
                                                                continue
                                                            result.append(FolderEntry(parent.name, child.name, entry.name,
                                                                                      info.st_size, self._inventory_identity(info)))
                                                            if max_entries is not None and len(result) >= max_entries:
                                                                return result
                                            except FileNotFoundError:
                                                continue
                            except FileNotFoundError:
                                continue
            except FileNotFoundError:
                pass
            return result

        try:
            return await to_thread.run_sync(scan)
        except OSError:
            raise StorageUnavailableError() from None

    async def delete_folder_entry(self, entry: FolderEntry) -> None:
        if not (is_storage_id(entry.folder_id) and is_storage_id(entry.subfolder_id)
                and is_inventory_file(entry.filename)):
            raise StorageConflictError()

        def remove() -> None:
            with self._inventory_directory(str(self.base_dir)) as root_fd:
                with self._inventory_directory(entry.folder_id, dir_fd=root_fd) as parent_fd:
                    with self._inventory_directory(entry.subfolder_id, dir_fd=parent_fd) as child_fd:
                        info = os.stat(entry.filename, dir_fd=child_fd, follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode) or self._inventory_identity(info) != entry.identity:
                            raise StorageConflictError()
                        os.unlink(entry.filename, dir_fd=child_fd)

        try:
            await to_thread.run_sync(remove)
        except FileNotFoundError:
            raise StorageConflictError() from None
        except OSError:
            raise StorageUnavailableError() from None

    async def get_folder_usage(
        self, folder: str, *, target: tuple[str, str] | None = None,
    ) -> FolderUsage:
        """Count regular files across hashed subfolders, including legacy names."""
        root = self.base_dir / self._hash_value(folder)
        candidates = set()
        if target is not None:
            candidates = {str(path) for path in self._file_candidates(folder, *target)}

        def scan() -> FolderUsage:
            used = replaced = 0
            exists = False
            try:
                with os.scandir(root) as subfolders:
                    for subfolder in subfolders:
                        if not subfolder.is_dir(follow_symlinks=False):
                            continue
                        try:
                            with os.scandir(subfolder.path) as files:
                                for entry in files:
                                    try:
                                        info = entry.stat(follow_symlinks=False)
                                    except FileNotFoundError:
                                        continue  # Retention may delete an entry during the scan.
                                    if not stat.S_ISREG(info.st_mode):
                                        continue
                                    used += info.st_size
                                    if entry.path in candidates:
                                        replaced += info.st_size
                                        exists = True
                        except FileNotFoundError:
                            continue
            except FileNotFoundError:
                return FolderUsage(0)
            return FolderUsage(used, replaced, exists)

        try:
            return await to_thread.run_sync(scan)
        except OSError:
            raise StorageUnavailableError() from None

    async def save_file(
        self,
        file: UploadFile,
        folder: str,
        subfolder: str,
        *,
        overwrite: bool = True,
        custom_metadata: dict[str, str] | None = None,
    ) -> None:
        """Save a file using temp-write + atomic commit semantics."""
        filename = self._validate_filename(file.filename)
        final_path, legacy_path = self._file_candidates(folder, subfolder, filename)
        await self._ensure_dir(final_path.parent)

        if not overwrite and (await final_path.exists() or await legacy_path.exists()):
            raise FileExistsError(f"File {filename} already exists")

        temp_path = await self._write_file_stream(file=file, directory=final_path.parent)

        try:
            if custom_metadata:
                def attach() -> None:
                    with open_regular_file(str(temp_path)) as fd:
                        write_local_metadata(fd, custom_metadata)
                await to_thread.run_sync(attach)
            await self._commit_temp_file(temp_path=temp_path, final_path=final_path, overwrite=overwrite)
        except BaseException:
            if await temp_path.exists():
                await temp_path.unlink()
            raise

        if legacy_path != final_path and await legacy_path.exists():
            await legacy_path.unlink()

        logger.info("File saved successfully: '{}'", filename)

    async def get_download(self, folder: str, subfolder: str, filename: str) -> StorageDownload:
        """Describe a local file download without leaking the path outside the backend contract."""
        file_path = await self._resolve_file_path(folder=folder, subfolder=subfolder, filename=filename)
        stat_result = await file_path.stat()
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        return StorageDownload(
            filename=filename,
            content_type=content_type,
            size=stat_result.st_size,
            local_path=str(file_path),
        )

    async def get_content_snapshot(self, folder: str, subfolder: str, filename: str) -> ContentSnapshot:
        download = await self.get_download(folder, subfolder, filename)
        if download.local_path is None:
            raise StorageBackendError("Local download path is missing.")
        path = AsyncPath(download.local_path)
        info = await path.stat()
        digest = await self._calculate_sha256(path)
        if self._inventory_identity(await path.stat()) != self._inventory_identity(info):
            raise StorageConflictError()
        return ContentSnapshot({
            "sha256": digest, "size": info.st_size, "content_type": download.content_type,
            "modified_at": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(),
        }, download=download, identity=self._inventory_identity(info))

    async def delete_content_snapshot(self, folder: str, subfolder: str, filename: str,
                                      snapshot: ContentSnapshot) -> None:
        """Use a no-follow identity check and refuse unseen legacy aliases."""
        current, legacy = self._file_candidates(folder, subfolder, filename)
        if snapshot.download is None or snapshot.download.local_path is None:
            raise StorageConflictError()
        selected = AsyncPath(snapshot.download.local_path)
        if selected not in {current, legacy}:
            raise StorageConflictError()

        def remove() -> None:
            try:
                with self._inventory_directory(str(self.base_dir)) as root_fd:
                    with self._inventory_directory(self._hash_value(folder), dir_fd=root_fd) as folder_fd:
                        with self._inventory_directory(self._hash_value(subfolder), dir_fd=folder_fd) as sub_fd:
                            for candidate in {current, legacy} - {selected}:
                                try:
                                    os.stat(candidate.name, dir_fd=sub_fd, follow_symlinks=False)
                                except FileNotFoundError:
                                    continue
                                raise StorageConflictError()
                            info = os.stat(selected.name, dir_fd=sub_fd, follow_symlinks=False)
                            if not stat.S_ISREG(info.st_mode) or self._inventory_identity(info) != snapshot.identity:
                                raise StorageConflictError()
                            os.unlink(selected.name, dir_fd=sub_fd)
            except FileNotFoundError as exc:
                raise StorageConflictError() from exc
            except OSError:
                raise StorageBackendError("Unable to conditionally delete local file.") from None

        await to_thread.run_sync(remove)

    async def get_copy_source(
        self, source: tuple[str, str, str], destination: tuple[str, str, str],
    ) -> StorageDownload:
        """Reject aliases that could overwrite or unlink the source legacy file."""
        if set(self._file_candidates(*source)) & set(self._file_candidates(*destination)):
            raise StorageConflictError()
        return await self.get_download(*source)

    async def get_move_source(
        self, source: tuple[str, str, str], destination: tuple[str, str, str],
    ) -> tuple[StorageDownload, Callable[[], Awaitable[None]]]:
        """Capture the source identity; callers must hold the folder mutation locks."""
        download = await self.get_copy_source(source, destination)
        candidates = set(self._file_candidates(*source))
        if download.local_path is None:
            raise StorageConflictError()
        path = AsyncPath(download.local_path)

        def snapshot() -> tuple[int, int, int, int, int]:
            info = os.lstat(str(path))
            if not stat.S_ISREG(info.st_mode):
                raise StorageConflictError()
            if any(os.path.lexists(str(candidate)) for candidate in candidates if candidate != path):
                # Never remove an unseen legacy/current counterpart.
                raise StorageConflictError()
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

        identity = await to_thread.run_sync(snapshot)

        async def delete_source() -> None:
            def remove() -> None:
                try:
                    if snapshot() != identity:
                        raise StorageConflictError()
                    os.unlink(str(path))
                except FileNotFoundError as exc:
                    raise StorageConflictError() from exc
            await to_thread.run_sync(remove)

        return download, delete_source

    async def read_file(self, folder: str, subfolder: str, filename: str) -> bytes:
        """Read a file into memory. Used only for inline text responses."""
        file_path = await self._resolve_file_path(folder=folder, subfolder=subfolder, filename=filename)
        async with await open_file(file_path, "rb") as file_obj:
            return await file_obj.read()

    async def delete_file(self, folder: str, subfolder: str, filename: str) -> bool:
        """Delete a logical file, supporting both current and legacy storage names."""
        current, legacy = self._file_candidates(folder, subfolder, filename)
        await self._check_dir_exists(current.parent, folder, subfolder)

        deleted = False
        for file_path in {current, legacy}:
            if await file_path.exists():
                await file_path.unlink()
                deleted = True

        if not deleted:
            raise FileNotFoundError(f"File {filename} not found")

        logger.info("File deleted: '{}/{}/{}'", folder, subfolder, filename)
        return True

    async def _list_visible_file_paths(self, folder: str, subfolder: str) -> list[AsyncPath]:
        """Return sorted visible file paths for a logical folder."""
        target_dir = self._get_hashed_path(folder=folder, subfolder=subfolder)
        await self._check_dir_exists(target_dir, folder, subfolder)

        files: list[AsyncPath] = []
        async for file_path in target_dir.iterdir():
            if await file_path.is_file() and not file_path.name.startswith(".upload-"):
                files.append(file_path)

        return sorted(files, key=lambda item: item.name)

    @staticmethod
    def _page_file_paths(
        files: list[AsyncPath],
        *,
        limit: int,
        after: str | None,
    ) -> tuple[list[AsyncPath], bool]:
        """Slice one deterministic filename-ordered page plus a has-more flag."""
        names = [file_path.name for file_path in files]
        start = bisect_right(names, after) if after is not None else 0
        window = files[start : start + limit + 1]
        return window[:limit], len(window) > limit

    async def list_files(self, folder: str, subfolder: str) -> list[str]:
        """List logical filenames without exposing absolute server paths."""
        files = await self._list_visible_file_paths(folder=folder, subfolder=subfolder)
        return [file_path.name for file_path in files]

    async def list_files_page(
        self,
        folder: str,
        subfolder: str,
        *,
        limit: int,
        after: str | None,
    ) -> tuple[list[str], bool]:
        """List one cursor page of logical filenames."""
        files = await self._list_visible_file_paths(folder=folder, subfolder=subfolder)
        page, has_more = self._page_file_paths(files, limit=limit, after=after)
        return [file_path.name for file_path in page], has_more


    async def _calculate_sha256(self, file_path: AsyncPath) -> str:
        """Calculate SHA-256 without loading the whole file into memory."""
        digest = hashlib.sha256()
        async with await open_file(file_path, "rb") as file_obj:
            while chunk := await file_obj.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    async def _build_metadata(self, file_path: AsyncPath, logical_filename: str) -> dict[str, Any]:
        """Build public metadata for one resolved file path."""
        stat_result = await file_path.stat()
        content_type = mimetypes.guess_type(logical_filename)[0] or "application/octet-stream"
        modified_at = datetime.fromtimestamp(stat_result.st_mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        def read_attributes() -> dict[str, str]:
            try:
                with open_regular_file(str(file_path)) as fd:
                    if self._inventory_identity(os.fstat(fd)) != self._inventory_identity(stat_result):
                        raise StorageConflictError()
                    return read_local_metadata(fd)
            except FileNotFoundError:
                raise
            except OSError:
                raise StorageBackendError("Unable to read local custom metadata.") from None

        attributes = await to_thread.run_sync(read_attributes)
        sha256 = await self._calculate_sha256(file_path)
        if self._inventory_identity(await file_path.stat()) != self._inventory_identity(stat_result):
            raise StorageConflictError()
        return {
            "custom_metadata": attributes,
            "filename": logical_filename,
            "size": stat_result.st_size,
            "content_type": content_type,
            "modified_at": modified_at,
            "sha256": sha256,
        }

    async def replace_custom_metadata(
        self, folder: str, subfolder: str, filename: str, value: dict[str, str],
    ) -> None:
        current, legacy = self._file_candidates(folder, subfolder, filename)

        def update() -> None:
            try:
                with self._inventory_directory(str(self.base_dir)) as root_fd:
                    with self._inventory_directory(self._hash_value(folder), dir_fd=root_fd) as folder_fd:
                        with self._inventory_directory(self._hash_value(subfolder), dir_fd=folder_fd) as sub_fd:
                            for name in dict.fromkeys((current.name, legacy.name)):
                                opened = False
                                try:
                                    with open_regular_file(name, dir_fd=sub_fd) as fd:
                                        opened = True
                                        write_local_metadata(fd, value)
                                        info = os.stat(name, dir_fd=sub_fd, follow_symlinks=False)
                                        if not os.path.samestat(info, os.fstat(fd)):
                                            raise StorageConflictError()
                                        return
                                except FileNotFoundError:
                                    if opened:
                                        raise StorageConflictError() from None
                                    continue
            except FileNotFoundError:
                pass
            except OSError:
                raise StorageBackendError("Unable to update local custom metadata.") from None
            raise FileNotFoundError(filename)

        await to_thread.run_sync(update)

    async def get_file_metadata(self, folder: str, subfolder: str, filename: str) -> dict[str, Any]:
        """Return metadata for a logical file, including legacy storage resolution."""
        file_path = await self._resolve_file_path(folder=folder, subfolder=subfolder, filename=filename)
        return await self._build_metadata(file_path=file_path, logical_filename=filename)

    async def list_file_metadata(self, folder: str, subfolder: str) -> list[dict[str, Any]]:
        """Return metadata for every listable file in a logical folder."""
        files = await self._list_visible_file_paths(folder=folder, subfolder=subfolder)
        return [
            await self._build_metadata(file_path=file_path, logical_filename=file_path.name)
            for file_path in files
        ]

    async def list_file_metadata_page(
        self,
        folder: str,
        subfolder: str,
        *,
        limit: int,
        after: str | None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Return metadata for one page, hashing only files included in that page."""
        files = await self._list_visible_file_paths(folder=folder, subfolder=subfolder)
        page, has_more = self._page_file_paths(files, limit=limit, after=after)
        metadata = [
            await self._build_metadata(file_path=file_path, logical_filename=file_path.name)
            for file_path in page
        ]
        return metadata, has_more

    async def cleanup_old_files(self) -> int:
        """Delete files older than MAX_FILE_AGE_HOURS recursively and return the count."""
        await self._ensure_dir(self.base_dir)
        now = time.time()
        deleted_count = 0

        async for file_path in self.base_dir.rglob("*"):
            if await file_path.is_file():
                modified_time = (await file_path.stat()).st_mtime
                age_hours = (now - modified_time) / 3600
                if age_hours > settings.MAX_FILE_AGE_HOURS:
                    await file_path.unlink()
                    deleted_count += 1
                    logger.info("Deleted old file: {}", file_path)

        return deleted_count
