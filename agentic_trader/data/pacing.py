"""Client-side request pacing shared across the scan's worker threads.

Grants are evenly spaced, not bursty: at most ``max_per_minute`` per 60 s. The pacer is acquired inside a
read (once per HTTP request), so a read's wait is bounded by the reservations ahead of it.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable


WINDOW_SECONDS = 60.0


class RequestPacer:
    """Evenly spaced limiter with FIFO slot reservation.

    ``acquire`` reserves the next slot under the lock (``max(now, next_slot)``, then ``next_slot`` moves one
    interval, ``60 / max_per_minute``, later) and sleeps until it outside the lock. The first acquire after an
    idle period is immediate; idle time builds no burst credit beyond that one grant.
    """

    def __init__(
        self,
        max_per_minute: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if max_per_minute < 1:
            raise ValueError("max_per_minute must be positive")
        self.max_per_minute = max_per_minute
        self._interval = WINDOW_SECONDS / max_per_minute
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()
        self._next_slot = float("-inf")

    def acquire(self) -> None:
        with self._lock:
            now = self._clock()
            slot = max(now, self._next_slot)
            self._next_slot = slot + self._interval
        wait = slot - now
        if wait > 0:
            self._sleep(wait)
