"""Process-local rolling request budgets for authenticated API keys."""
from collections import deque
from math import ceil
from threading import Lock
from time import monotonic
from typing import Callable


_WINDOW_SECONDS = 60.0


class SlidingWindowRateLimiter:
    """Admit at most the configured number of requests per rolling minute.

    State is allocated only for authenticated configured identities with a
    positive limit. A lock makes admission atomic even across event loops.
    """

    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self._clock = clock
        self._lock = Lock()
        self._windows: dict[tuple[bool, str], deque[float]] = {}

    def check(self, identity: tuple[bool, str], limit: int) -> int | None:
        """Return None on admission or whole seconds to wait on rejection."""
        if limit == 0:
            return None

        with self._lock:
            now = self._clock()
            window = self._windows.setdefault(identity, deque())
            cutoff = now - _WINDOW_SECONDS
            while window and window[0] <= cutoff:
                window.popleft()
            if len(window) >= limit:
                # If the configured limit was reduced, several entries may
                # need to expire before there is room for a new request.
                next_slot = window[len(window) - limit] + _WINDOW_SECONDS
                return max(1, ceil(next_slot - now))
            window.append(now)
            return None
