"""Bound readiness response latency without spawning duplicate storage checks."""
import asyncio
from collections.abc import Callable

from loguru import logger

from vsem_fms.app.storage.base import StorageBackend


class StorageReadiness:
    """Share a single active check within one asyncio application worker."""

    def __init__(self) -> None:
        self._task: asyncio.Task[bool] | None = None

    @staticmethod
    async def _probe(resolve_backend: Callable[[], StorageBackend]) -> bool:
        try:
            await resolve_backend().check_ready()
            return True
        except Exception as exc:
            # Never expose paths, bucket names, credentials or SDK error messages.
            logger.bind(storage_error=type(exc).__name__).warning("Storage readiness check failed")
            return False

    async def check(self, resolve_backend: Callable[[], StorageBackend], timeout: float) -> bool:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._probe(resolve_backend))
        try:
            # A request deadline or cancellation must not cancel a shared probe.
            return await asyncio.wait_for(asyncio.shield(self._task), timeout=timeout)
        except TimeoutError:
            return False

    async def drain(self) -> None:
        """Wait for the active probe before the storage client is closed."""
        if self._task is not None:
            await asyncio.shield(self._task)
            self._task = None
