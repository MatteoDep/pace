"""Async rate limiter -- sliding window with per-minute/hour/day caps."""

import asyncio
import math
import sqlite3
import time
import weakref
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from pace import config


class BudgetExhausted(Exception):
    """The active budget, or the shared hourly or daily limit, forbids another Garmin call."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class Budget:
    """Call and time cap for a batch of commands; `deadline` is on the `time.monotonic()` clock."""

    max_calls: int
    deadline: float
    calls: int = 0
    stopped: str | None = None

    def check(self, wait: float = 0.0) -> None:
        """Raise BudgetExhausted if a call that starts after `wait` seconds is not allowed."""
        if self.stopped:
            raise BudgetExhausted(f"stopped after {self.stopped}")
        if self.calls >= self.max_calls:
            raise BudgetExhausted(f"call budget of {self.max_calls} spent")
        if time.monotonic() + wait > self.deadline:
            raise BudgetExhausted("time budget spent")

    def check_started(self) -> None:
        """Raise BudgetExhausted if a call already counted must still not go out (budget stopped or
        deadline passed while it waited for a slot). The call count is not re-checked."""
        if self.stopped:
            raise BudgetExhausted(f"stopped after {self.stopped}")
        if time.monotonic() > self.deadline:
            raise BudgetExhausted("time budget spent")

    def stop(self, code: str) -> None:
        self.stopped = code


_DAY = 86400.0
#: How long a call waits for another process that is registering one, before it counts on its own.
_DB_TIMEOUT = 10.0


class RateLimiter:
    """Async sliding-window rate limiter.

    Enforces a minimum interval between calls plus rolling caps over
    1-minute, 1-hour, and 1-day windows.

    With `shared`, the calls of every pace process on the same data directory count together: their
    times are in the `calls` table of config.CACHE_DB. A wait over `max_wait` seconds (the hourly or
    daily cap) then raises BudgetExhausted instead of sleeping.
    """

    def __init__(
        self,
        min_interval: float = 2.0,
        per_minute: int = 10,
        per_hour: int = 100,
        per_day: int = 500,
        shared: bool = False,
        max_wait: float = 90.0,
    ) -> None:
        self.min_interval = min_interval
        self.per_minute = per_minute
        self.per_hour = per_hour
        self.per_day = per_day
        self.shared = shared
        self.max_wait = max_wait
        # This process's own calls (monotonic clock); with `shared`, used only if the database fails.
        self._history: deque[float] = deque()
        # asyncio primitives bind to the loop that first waits on them; `pace export` runs one
        # asyncio.run per command, so keep one lock per running loop and one shared history.
        self._locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
            weakref.WeakKeyDictionary()
        )

    def _lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._locks.get(loop)
        if lock is None:
            lock = self._locks[loop] = asyncio.Lock()
        return lock

    def _check(self, calls: Sequence[float], now: float, budget: Budget | None) -> float:
        """Seconds until the next call is permitted after `calls` (oldest first); 0 when it is now.
        Raise BudgetExhausted when that wait is not allowed."""
        wait, limit = 0.0, f"one call every {self.min_interval:g} s"
        if calls:
            wait = max(wait, self.min_interval - (now - calls[-1]))
        for cap, window, unit in ((self.per_minute, 60.0, "a minute"), (self.per_hour, 3600.0, "an hour"),
                                  (self.per_day, _DAY, "a day")):
            if len(calls) >= cap and now - calls[-cap] <= window:
                free = window - (now - calls[-cap]) + 0.1
                if free > wait:
                    wait, limit = free, f"{cap} calls {unit}"
        if self.shared and wait > self.max_wait:
            raise BudgetExhausted(f"the limit of {limit} is reached; free again in {math.ceil(wait / 60)} min")
        if budget is not None:
            budget.check(wait)
        return wait

    def _try_own(self, budget: Budget | None) -> float:
        """Register a call in this process's history if it is permitted now; else return the wait."""
        now = time.monotonic()
        while self._history and now - self._history[0] > _DAY:
            self._history.popleft()
        wait = self._check(self._history, now, budget)
        if wait <= 0:
            self._history.append(now)
        return wait

    def _try_shared(self, path: Path, budget: Budget | None) -> float:
        """`_try_own` on the shared history, in one transaction. Blocks while another process holds the
        database, so it runs in a thread."""
        path.parent.mkdir(parents=True, exist_ok=True)
        # Closing the connection rolls back whatever an exception left open.
        with closing(sqlite3.connect(path, timeout=_DB_TIMEOUT, isolation_level=None)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE TABLE IF NOT EXISTS calls (at REAL NOT NULL)")
            now = time.time()  # after the lock: another process may have registered a call meanwhile
            # A row well in the future means the clock moved back; kept, it would block calls until then.
            conn.execute("DELETE FROM calls WHERE at < ? OR at > ?", (now - _DAY, now + 60.0))
            calls = [min(at, now) for (at,) in conn.execute("SELECT at FROM calls ORDER BY at")]
            wait = self._check(calls, now, budget)
            if wait <= 0:
                conn.execute("INSERT INTO calls (at) VALUES (?)", (now,))
            conn.execute("COMMIT")
        return wait

    async def _try(self, budget: Budget | None) -> float:
        if self.shared:
            try:
                wait = await asyncio.to_thread(self._try_shared, config.CACHE_DB, budget)
            except (sqlite3.Error, OSError) as exc:
                from pace.envelope import log  # local import: pace.envelope imports pace.api, which imports this

                log(f"ratelimit: shared call history unusable, counting this process only: {exc}")
            else:
                if wait <= 0:
                    self._history.append(time.monotonic())
                return wait
        return self._try_own(budget)

    async def acquire(self, budget: Budget | None = None) -> None:
        """Block until a call is permitted, then register it.

        With a budget, raise BudgetExhausted instead of sleeping past its limits, and count the
        call when it is registered."""
        async with self._lock():
            while (wait := await self._try(budget)) > 0:
                await asyncio.sleep(wait)
            if budget is not None:
                budget.calls += 1


#: Maximum Garmin calls in flight at once (a day fan-out is gathered, not serialized).
CONCURRENCY = 3

limiter = RateLimiter(shared=True)

_slots: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


def slot() -> asyncio.Semaphore:
    """The CONCURRENCY-slot semaphore of the running event loop (one per loop)."""
    loop = asyncio.get_running_loop()
    sem = _slots.get(loop)
    if sem is None:
        sem = _slots[loop] = asyncio.Semaphore(CONCURRENCY)
    return sem


_active: Budget | None = None


def active_budget() -> Budget | None:
    return _active


@contextmanager
def budget(max_calls: int, max_seconds: float) -> Iterator[Budget]:
    """Make a new Budget the active one for the block. Budgets do not nest."""
    global _active
    if _active is not None:
        raise RuntimeError("a budget is already active")
    b = Budget(max_calls=max_calls, deadline=time.monotonic() + max_seconds)
    _active = b
    try:
        yield b
    finally:
        _active = None
