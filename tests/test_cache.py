"""Tests for the SQLite cache."""

from datetime import date, datetime, timedelta, timezone

import pytest

from pace.cache import Cache, CacheTracker, detail_ttl, ttl_for_day
from pace.commands import activity


@pytest.mark.asyncio
async def test_miss_then_hit(tmp_path) -> None:
    cache = Cache(tmp_path / "c.db")
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        return {"x": 1}

    assert (await cache.get_or_fetch("k", fetch, ttl=60))[0] == {"x": 1}
    assert (await cache.get_or_fetch("k", fetch, ttl=60))[0] == {"x": 1}
    assert calls == 1
    cache.close()


@pytest.mark.asyncio
async def test_ttl_expiry(tmp_path) -> None:
    cache = Cache(tmp_path / "c.db")
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        return calls

    await cache.get_or_fetch("k", fetch, ttl=0)
    await cache.get_or_fetch("k", fetch, ttl=0)
    assert calls == 2
    cache.close()


@pytest.mark.asyncio
async def test_clear(tmp_path) -> None:
    cache = Cache(tmp_path / "c.db")
    await cache.get_or_fetch("a", lambda: _ret(1), ttl=60)
    await cache.get_or_fetch("b", lambda: _ret(2), ttl=60)
    assert cache.stats()["entries"] == 2
    assert cache.clear() == 2
    assert cache.stats()["entries"] == 0
    cache.close()


async def _ret(v):
    return v


@pytest.mark.asyncio
async def test_get_or_fetch_reports_hit_and_age(tmp_path) -> None:
    cache = Cache(tmp_path / "c.db")
    v, hit, age = await cache.get_or_fetch("k", lambda: _ret(1), ttl=60)
    assert (v, hit, age) == (1, False, 0)
    v, hit, age = await cache.get_or_fetch("k", lambda: _ret(2), ttl=60)
    assert v == 1 and hit is True and 0 <= age < 5
    cache.close()


def test_tracker_report() -> None:
    t = CacheTracker()
    assert t.report() is None
    t.add(True, 30)
    assert t.report() == {"hit": True, "oldest_age_s": 30}
    t.add(False, 0)
    assert t.report() == {"hit": "partial", "oldest_age_s": 30}
    t2 = CacheTracker()
    t2.add(False, 0)
    assert t2.report() == {"hit": False, "oldest_age_s": 0}


@pytest.mark.asyncio
async def test_refresh_skips_read_and_overwrites(tmp_path) -> None:
    cache = Cache(tmp_path / "c.db")
    await cache.get_or_fetch("k", lambda: _ret(1), ttl=60)

    v, hit, age = await cache.get_or_fetch("k", lambda: _ret(2), ttl=60, refresh=True)
    assert (v, hit, age) == (2, False, 0)

    v, hit, age = await cache.get_or_fetch("k", lambda: _ret(3), ttl=60)
    assert v == 2 and hit is True
    cache.close()


def test_ttl_for_day() -> None:
    today = date(2026, 9, 4)
    assert ttl_for_day(today, 300, today) == 300
    assert ttl_for_day(today - timedelta(days=1), 300, today) == 86400
    assert ttl_for_day(today - timedelta(days=2), 300, today) == 604800


@pytest.mark.asyncio
async def test_invalidate_prefix_only(tmp_path) -> None:
    cache = Cache(tmp_path / "c.db")
    await cache.get_or_fetch("get_hydration_data:2026-09-06", lambda: _ret(1), ttl=600)
    await cache.get_or_fetch("get_hydration_data:2026-09-05", lambda: _ret(2), ttl=600)
    await cache.get_or_fetch("get_weigh_ins:2026-09-01:2026-09-06", lambda: _ret(3), ttl=600)
    assert cache.invalidate("get_hydration_data:2026-09-06") == 1
    assert cache.invalidate("get_weigh_ins:") == 1
    assert cache.stats()["entries"] == 1
    v, hit, _ = await cache.get_or_fetch("get_hydration_data:2026-09-05", lambda: _ret(9), ttl=600)
    assert v == 2 and hit is True
    cache.close()


@pytest.mark.asyncio
async def test_invalidate_escapes_like_wildcards(tmp_path) -> None:
    cache = Cache(tmp_path / "c.db")
    await cache.get_or_fetch("a_b:1", lambda: _ret(1), ttl=600)
    await cache.get_or_fetch("axb:1", lambda: _ret(2), ttl=600)
    assert cache.invalidate("a_b") == 1          # `_` must not act as a wildcard
    assert cache.stats()["entries"] == 1
    cache.close()


def _started(age_h: float) -> dict:
    start = datetime.now(timezone.utc) - timedelta(hours=age_h)
    return {"summaryDTO": {"startTimeGMT": start.strftime("%Y-%m-%dT%H:%M:%S.0")}}


@pytest.mark.parametrize("age_h, ttl", [(1, 600), (47, 600), (49, 86400)])
def test_detail_ttl(age_h, ttl) -> None:
    assert detail_ttl(_started(age_h)) == ttl
    assert activity.detail_ttl is detail_ttl


@pytest.mark.parametrize("bad", [None, [], {}, {"summaryDTO": None}, {"summaryDTO": {"startTimeGMT": "x"}},
                                 {"summaryDTO": {"startTimeGMT": 5}}])
def test_detail_ttl_unreadable(bad) -> None:
    assert detail_ttl(bad) == 86400


@pytest.mark.asyncio
async def test_callable_ttl_is_applied_to_the_fetched_value(tmp_path) -> None:
    cache = Cache(tmp_path / "c.db")
    await cache.get_or_fetch("k", lambda: _ret(7), ttl=lambda value: value * 100)
    assert cache._conn.execute("SELECT ttl FROM cache WHERE key = 'k'").fetchone()[0] == 700
    cache.close()


@pytest.mark.asyncio
async def test_peek_returns_expired_values(tmp_path) -> None:
    cache = Cache(tmp_path / "c.db")
    assert cache.peek("k") is None
    await cache.get_or_fetch("k", lambda: _ret([1]), ttl=0)
    assert cache.peek("k") == [1]
    cache.close()
