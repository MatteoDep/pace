"""Tests for the async rate limiter."""

import asyncio
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

import pytest

from pace import config, envelope
from pace.cache import Cache
from pace.ratelimit import Budget, BudgetExhausted, RateLimiter, active_budget, budget, slot


@pytest.mark.asyncio
async def test_first_call_immediate() -> None:
    rl = RateLimiter(min_interval=0.01, per_minute=10, per_hour=100, per_day=500)
    t0 = time.monotonic()
    await rl.acquire()
    assert time.monotonic() - t0 < 0.05


@pytest.mark.asyncio
async def test_min_interval_enforced() -> None:
    rl = RateLimiter(min_interval=0.1, per_minute=100, per_hour=1000, per_day=10000)
    await rl.acquire()
    t0 = time.monotonic()
    await rl.acquire()
    assert time.monotonic() - t0 >= 0.09


@pytest.mark.asyncio
async def test_per_minute_cap() -> None:
    rl = RateLimiter(min_interval=0.0, per_minute=3, per_hour=1000, per_day=10000)
    for _ in range(3):
        await rl.acquire()
    # 4th would block ~60s; assert by racing with timeout
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(rl.acquire(), timeout=0.2)


def test_limiter_and_slot_survive_a_second_event_loop() -> None:
    # min_interval > 0 so acquire waits on the lock (a 0.0 interval never binds the lock to a loop)
    rl = RateLimiter(min_interval=0.01, per_minute=1000, per_hour=1000, per_day=1000)

    async def burst():
        async def one():
            async with slot():
                await rl.acquire()
                await asyncio.sleep(0.01)

        await asyncio.gather(*(one() for _ in range(6)))  # contends: 6 > CONCURRENCY

    asyncio.run(burst())
    asyncio.run(burst())  # raised "bound to a different event loop" before
    assert len(rl._history) == 12  # one history across loops


def test_acquire_raises_instead_of_waiting_past_deadline() -> None:
    rl = RateLimiter(min_interval=5.0, per_minute=1000, per_hour=1000, per_day=1000)

    async def go():
        await rl.acquire()
        with pytest.raises(BudgetExhausted):
            await rl.acquire(budget=Budget(max_calls=10, deadline=time.monotonic() + 1.0))  # would wait ~5 s

    asyncio.run(go())


def test_budget_context_is_cleared_and_not_nested() -> None:
    with budget(2, 60) as b:
        assert active_budget() is b
        with pytest.raises(RuntimeError):
            with budget(1, 1):
                pass
        assert active_budget() is b
    assert active_budget() is None


# --- the history shared between processes ---------------------------------------------------

@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "cache.db"
    monkeypatch.setattr("pace.config.CACHE_DB", path)
    return path


def _shared(**limits) -> RateLimiter:
    return RateLimiter(**{"min_interval": 0.0, "shared": True, **limits})


def _rows(path) -> list[float]:
    with closing(sqlite3.connect(path)) as conn:
        return [at for (at,) in conn.execute("SELECT at FROM calls ORDER BY at")]


def _seed(path, *ages: float) -> None:
    """Put one call per age (seconds ago; negative is the future) in the history of an existing cache."""
    Cache(path).close()
    now = time.time()
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS calls (at REAL)")
        conn.executemany("INSERT INTO calls (at) VALUES (?)", [(now - age,) for age in ages])


def _timed(rl: RateLimiter, budget: Budget | None = None) -> float:
    t0 = time.monotonic()
    asyncio.run(rl.acquire(budget=budget))
    return time.monotonic() - t0


def test_two_limiters_share_one_history(db) -> None:
    a, b = _shared(per_minute=3), _shared(per_minute=3)  # two instances stand in for two processes

    async def go():
        await a.acquire()
        await b.acquire()
        await a.acquire()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(b.acquire(), timeout=0.2)

    asyncio.run(go())
    assert len(_rows(db)) == 3


def test_min_interval_is_shared(db) -> None:
    _timed(_shared(min_interval=0.3))
    _timed(_shared(min_interval=0.3))
    first, second = _rows(db)
    assert second - first >= 0.3


_WORKER = """
import asyncio, sys
from pathlib import Path
from pace import config
from pace.ratelimit import BudgetExhausted, RateLimiter
config.CACHE_DB = Path(sys.argv[1])
rl = RateLimiter(min_interval=0.0, per_minute=1000, per_hour=12, shared=True)
async def go():
    done = 0
    for _ in range(10):
        try:
            await rl.acquire()
            done += 1
        except BudgetExhausted:
            pass
    print(done)
asyncio.run(go())
"""


def test_two_real_processes_never_pass_the_cap(db) -> None:
    # Proves the cap, not the need for IMMEDIATE: the prune takes the write lock before the read anyway.
    procs = [subprocess.Popen([sys.executable, "-c", _WORKER, str(db)], stdout=subprocess.PIPE, text=True)
             for _ in range(2)]
    done = [int(p.communicate(timeout=30)[0]) for p in procs]
    assert [p.returncode for p in procs] == [0, 0]
    assert sum(done) == 12 and len(_rows(db)) == 12


def test_hour_limit_without_budget_raises_at_once(db) -> None:
    _seed(db, *[1770.0] * 100)  # free in 1830 s: a slow machine still reads 31 min
    t0 = time.monotonic()
    with pytest.raises(BudgetExhausted, match=r"^the limit of 100 calls an hour is reached; free again in 31 min$"):
        asyncio.run(_shared().acquire())
    assert time.monotonic() - t0 < 1.0
    assert len(_rows(db)) == 100


def test_day_limit_is_named_when_it_is_the_longer_wait(db) -> None:
    _seed(db, *[7200.0] * 400, *[60.0] * 100)
    with pytest.raises(BudgetExhausted, match="500 calls a day"):
        asyncio.run(_shared().acquire())


def test_a_long_wait_raises_inside_a_budget_too(db) -> None:
    _seed(db, *[3400.0] * 100)  # free in 200 s, well inside the budget's time
    b = Budget(max_calls=10, deadline=time.monotonic() + 480)
    with pytest.raises(BudgetExhausted, match="100 calls an hour"):
        asyncio.run(_shared().acquire(budget=b))
    assert b.calls == 0


def test_a_refused_budget_leaves_no_row(db) -> None:
    b = Budget(max_calls=1, deadline=time.monotonic() + 60)
    _timed(_shared(), budget=b)
    with pytest.raises(BudgetExhausted, match="call budget of 1 spent"):
        _timed(_shared(), budget=b)
    assert b.calls == 1 and len(_rows(db)) == 1


def test_unshared_limiter_ignores_max_wait_and_the_database(db) -> None:
    rl = RateLimiter(min_interval=0.0, per_hour=1, max_wait=0.0)

    async def go():
        await rl.acquire()
        with pytest.raises(asyncio.TimeoutError):  # waits, as it always did
            await asyncio.wait_for(rl.acquire(), timeout=0.1)

    asyncio.run(go())
    assert not db.exists()


def test_future_and_day_old_rows_are_dropped(db) -> None:
    _seed(db, -3600.0, 86500.0)
    assert _timed(_shared(min_interval=2.0, per_day=1)) < 1.0
    (at,) = _rows(db)
    assert abs(at - time.time()) < 5


def test_cache_clear_keeps_the_history(db) -> None:
    _timed(_shared())
    cache = Cache(db)
    cache._put("k", 1, 60)
    assert cache.clear() == 1
    cache.close()
    assert len(_rows(db)) == 1


def test_unusable_database_falls_back(db, monkeypatch, capsys) -> None:
    monkeypatch.setattr(envelope, "VERBOSE", True)
    db.mkdir()
    rl = _shared(per_hour=1)
    assert _timed(rl) < 1.0
    assert len(rl._history) == 1
    assert "call history" in capsys.readouterr().err
    with pytest.raises(BudgetExhausted, match="1 calls an hour"):  # its own history still caps it
        _timed(rl)


def test_calls_made_before_the_database_failed_still_count(db) -> None:
    rl = _shared(per_hour=1)
    _timed(rl)
    db.unlink()
    db.mkdir()
    with pytest.raises(BudgetExhausted, match="1 calls an hour"):
        _timed(rl)


def test_a_locked_database_does_not_block_the_event_loop(db) -> None:
    _seed(db)
    lock = sqlite3.connect(db, isolation_level=None)
    lock.execute("BEGIN IMMEDIATE")

    async def go():
        call = asyncio.create_task(_shared().acquire())
        t0 = time.monotonic()
        await asyncio.sleep(0.2)
        assert time.monotonic() - t0 < 1.0 and not call.done()
        lock.execute("ROLLBACK")
        await call

    asyncio.run(go())
    lock.close()
    assert len(_rows(db)) == 1


def test_the_real_limiter_is_shared(db) -> None:
    from pace.ratelimit import limiter

    assert limiter.shared and config.CACHE_DB == db
