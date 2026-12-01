"""Run independent bulk items concurrently and preserve conflicting item order."""
import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import TypeVar

from fastapi import HTTPException
from loguru import logger

from vsem_fms.app.exceptions.file_exceptions import (
    MoveIncompleteError, StorageBackendError, storage_error_status,
)
from vsem_fms.app.schemas.bulk_schemas import BulkItemResult, BulkResponse

MAX_BULK_CONCURRENCY = 4
T = TypeVar("T")


async def execute_bulk(
    items: Sequence[T],
    *,
    folders: Callable[[T], tuple[str, ...]],
    operation: Callable[[T], Awaitable[str]],
    success_status: int,
) -> BulkResponse:
    """Limit each batch to four active items; never roll back committed items."""
    semaphore = asyncio.Semaphore(MAX_BULK_CONCURRENCY)
    latest: dict[str, asyncio.Task[BulkItemResult]] = {}
    tasks: list[asyncio.Task[BulkItemResult]] = []

    async def run_item(index: int, item: T, previous: set[asyncio.Task[BulkItemResult]]) -> BulkItemResult:
        for task in previous:
            await task
        async with semaphore:
            try:
                path = await operation(item)
                return BulkItemResult(index=index, status_code=success_status, path=path)
            except HTTPException as exc:
                partial = exc.__cause__
                if isinstance(partial, MoveIncompleteError):
                    return BulkItemResult(index=index, status_code=exc.status_code,
                                          detail=partial.detail, path=partial.path, destination_saved=True)
                return BulkItemResult(index=index, status_code=exc.status_code,
                                      detail=exc.detail if isinstance(exc.detail, str) else "File operation failed.")
            except StorageBackendError as exc:
                return BulkItemResult(index=index, status_code=storage_error_status(exc), detail=exc.detail)
            except Exception as exc:
                # Do not expose provider details or local filesystem paths.
                logger.bind(bulk_index=index, error_type=type(exc).__name__).error("Bulk item failed")
                return BulkItemResult(index=index, status_code=500, detail="File operation failed.")

    # Dependencies always point backward, so overlapping folders cannot deadlock.
    # TaskGroup waits for cancellation cleanup rather than leaving orphan writes.
    async with asyncio.TaskGroup() as group:
        for index, item in enumerate(items):
            touched = set(folders(item))
            previous = {latest[folder] for folder in touched if folder in latest}
            task = group.create_task(run_item(index, item, previous))
            tasks.append(task)
            for folder in touched:
                latest[folder] = task

    results = [task.result() for task in tasks]
    succeeded = sum(200 <= item.status_code < 300 for item in results)
    return BulkResponse(succeeded=succeeded, failed=len(results) - succeeded, results=results)
