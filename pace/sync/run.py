"""`pace sync run`: rides from the enabled sources into Garmin Connect (spec, Run steps).

Per source, the session and the list of rides in its window; then the ledger drops the rides already
handled, and one Garmin lookup matches the rest against what Garmin already holds. Everything runs
inside one `pace.ratelimit.budget`, and source calls get the budget's time left.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Any

import pace.auth
from pace import ratelimit
from pace.api import safe_call
from pace.envelope import PaceError, log
from pace.sync.match import MAX_SPAN_S, find_match
from pace.sync.source import STATUSES, Listing, LoginStore, Source, SourceActivity, SourceError, login_hint
from pace.sync.state import (LOOKBACK_DAYS, MAX_ATTEMPTS, load_ledger, load_settings, run_lock, save_ledger,
                             tmp_dir, update_settings)

MAX_CALLS = 30
MAX_SECONDS = 240
RIDE_MIN_S = 20.0  # a ride starts only while this much of the budget's time is left
SOURCE_MARGIN_S = 10.0  # a source call gets the time left minus this
PENDING_GRACE = timedelta(days=1)  # a pending upload Garmin still does not list after this is failed

_DAY = timedelta(days=1)
_LOST = {"code": "not_found", "message": "Garmin did not list the upload a day after it was sent"}
_NOT_LISTED = "Not listed: the run's time ran out."


@dataclass(frozen=True)
class RunArgs:
    source: str | None = None
    from_: date | None = None
    to: date | None = None
    max_calls: int = MAX_CALLS
    max_seconds: float = MAX_SECONDS
    dry_run: bool = False


def _utc(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _aware(value: Any) -> datetime | None:
    """An ISO time with a timezone (as the ledger writes it), else None."""
    try:
        t = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return t if t.utcoffset() is not None else None


def _since(conf: dict) -> date | None:
    try:
        return date.fromisoformat(conf["since"])
    except (KeyError, TypeError, ValueError):
        return None


def _attempts(rec: Any) -> int:
    n = rec.get("attempts") if isinstance(rec, dict) else None
    return n if type(n) is int else 0


def _valid(a: Any) -> SourceActivity | None:
    """The ride when the core can match and record it: a string id, an aware start and a finite duration
    of 0 to 7 days (a title that is not a string is dropped); else None. Sources may be third-party."""
    if not isinstance(a, SourceActivity) or not isinstance(a.source_id, str) or not a.source_id:
        return None
    if not isinstance(a.start, datetime) or a.start.utcoffset() is None:
        return None
    d = a.duration_s
    if isinstance(d, bool) or not isinstance(d, (int, float)) or not 0 <= d <= MAX_SPAN_S:  # also rejects NaN
        return None
    return a if a.title is None or (isinstance(a.title, str) and a.title) else replace(a, title=None)


def _ride(a: SourceActivity) -> dict[str, Any]:
    return {"source_id": a.source_id, "start": _utc(a.start), "title": a.title}


def _type_key(row: dict) -> Any:
    kind = row.get("activityType")
    return kind.get("typeKey") if isinstance(kind, dict) else None


def _empty(path: Path) -> None:
    """Delete what a killed run left in tmp/; its `.gitignore` stays."""
    for p in path.iterdir():
        if p.name != ".gitignore" and not p.is_dir():
            p.unlink(missing_ok=True)


def _selected(name: str | None, sources: dict[str, Source], settings: dict[str, dict]) -> list[str]:
    """The sources this run syncs, in name order: `name`, or every enabled source (installed or not)."""
    enabled = sorted(n for n, conf in settings.items() if isinstance(conf, dict) and conf.get("enabled") is True)
    if name is None:
        return enabled
    if name not in sources:
        raise PaceError("bad_args", f"Unknown sync source {name!r}; known: {', '.join(sorted(sources)) or 'none'}.")
    if name not in enabled:
        raise PaceError("bad_args", f"Sync source {name!r} is not enabled; `pace sync enable {name}` turns it on"
                                    " (the athlete's yes for its uploads).")
    return [name]


@dataclass
class _Source:
    """One source's part of the run: its output entry, its window and the rides it listed."""

    name: str
    source: Source | None  # None: enabled but not installed
    first: date
    last: date
    entry: dict[str, Any]
    rides: list[SourceActivity] = field(default_factory=list)  # valid, in the window, one per source_id
    counted: set[str] = field(default_factory=set)  # source ids whose failure this run counted

    @property
    def store(self) -> LoginStore:
        return LoginStore(self.name)


_Rides = list[tuple[_Source, SourceActivity]]


class _Run:
    def __init__(self, args: RunArgs, now: datetime, clock: Callable[[], float],
                 ledger: dict[str, dict[str, dict]]) -> None:
        self.args = args
        self.now = now
        self.tz = now.tzinfo
        self.today = now.date()
        self.at = _utc(now)
        self.clock = clock
        self.deadline = clock() + args.max_seconds
        self.ledger = ledger
        self.runs: list[_Source] = []
        self.stopped: str | None = None

    def left(self) -> float:
        return self.deadline - self.clock()

    def day(self, t: datetime) -> date:
        """The local calendar day a time falls on."""
        return t.astimezone(self.tz).date()

    def midnight(self, day: date) -> datetime:
        """Local midnight starting `day`, in UTC."""
        return datetime.combine(day, dtime(), tzinfo=self.tz).astimezone(UTC)

    def held(self, s: _Source, source_id: str) -> dict | None:
        rec = self.ledger.get(s.name, {}).get(source_id)
        return rec if isinstance(rec, dict) else None

    def record(self, s: _Source, ride: SourceActivity, status: str, **fields: Any) -> dict:
        rec = {"status": status, "start": _utc(ride.start), "title": ride.title, "garmin_id": None, "rename": None,
               "attempts": 0, "error": None, "at": self.at, **fields}
        self.ledger.setdefault(s.name, {})[ride.source_id] = rec
        return rec

    # step 1: sessions and lists

    def add(self, name: str, source: Source | None, conf: dict) -> _Source:
        a = self.args
        lookback = self.today - timedelta(days=LOOKBACK_DAYS)
        since = _since(conf)
        first = a.from_ or (max(since, lookback) if since else lookback)
        last = a.to or self.today
        entry = {"source": name, "title": str(getattr(source, "title", name)), "status": "ok",
                 "window": {"from": first.isoformat(), "to": last.isoformat()},
                 "uploaded": [], "matched": [], "renamed": [], "planned": [], "failed": [], "remaining": [],
                 "skipped": 0, "hint": None, "message": None}
        s = _Source(name, source, first, last, entry)
        if source is None:
            entry.update(status="error", message=f"{name} is enabled but not installed.")
        self.runs.append(s)
        return s

    def source_failed(self, s: _Source, exc: Exception) -> bool:
        """A source call raised: the source's status, or the budget running out when too little time is left
        (True, and only the exception's class name is logged)."""
        if isinstance(exc, SourceError):
            status = exc.status if exc.status in STATUSES and exc.status != "ok" else "error"
            message, hint = exc.message, exc.hint
        else:  # its text may hold a signed URL or a token
            status, message, hint = "error", f"{s.entry['title']} failed: {type(exc).__name__}", None
        if status == "error" and self.left() < SOURCE_MARGIN_S:
            self.stopped = self.stopped or "budget"
            log(f"sync: {s.name}: {type(exc).__name__} with under {SOURCE_MARGIN_S:.0f} s left; counted as the budget")
            return True
        if status == "auth_required" and not hint:
            hint = login_hint(s.name)
        s.entry.update(status=status, message=message, hint=hint)
        return False

    async def list_rides(self, s: _Source) -> None:
        if s.source is None:
            return
        try:
            if not s.source.session(s.store).logged_in:
                s.entry.update(status="not_logged_in", hint=login_hint(s.name))
                return
            if s.first > s.last:
                return
            timeout_s = self.left() - SOURCE_MARGIN_S
            if self.stopped or timeout_s <= 0:  # listing stops only when the time runs out
                self.stopped = self.stopped or "budget"
                s.entry["message"] = _NOT_LISTED
                return
            listing = await asyncio.to_thread(s.source.list, s.store, self.midnight(s.first),
                                              self.midnight(s.last + _DAY), timeout_s)
        except Exception as exc:  # noqa: BLE001 -- one broken source must not stop the others
            if self.source_failed(s, exc):
                s.entry["message"] = _NOT_LISTED
            return
        if not isinstance(listing, Listing) or not isinstance(listing.activities, (list, tuple)):
            s.entry.update(status="error", message=f"{s.entry['title']} failed: no activity list")
            return
        skipped = listing.skipped if type(listing.skipped) is int and listing.skipped > 0 else 0
        seen: set[str] = set()
        for item in listing.activities:
            ride = _valid(item)
            if ride is None:
                skipped += 1
            elif ride.source_id not in seen and s.first <= self.day(ride.start) <= s.last:
                seen.add(ride.source_id)
                s.rides.append(ride)
        s.entry["skipped"] = skipped

    # step 2: the ledger

    def sort(self) -> tuple[_Rides, _Rides]:
        """(new, pending), newest first: the rides to look up and upload, and the uploads Garmin had not
        listed yet (looked up only). Rides on Garmin, uploaded with an id or given up are dropped; an
        explicit range retries the given-up ones."""
        explicit = self.args.from_ is not None or self.args.to is not None
        new: _Rides = []
        pending: _Rides = []
        for s in self.runs:
            for ride in s.rides:
                rec = self.held(s, ride.source_id) or {}
                status = rec.get("status")
                if status == "on_garmin":
                    continue
                if status == "uploaded":
                    if rec.get("garmin_id") is None:
                        pending.append((s, ride))
                    continue
                if status == "failed" and _attempts(rec) >= MAX_ATTEMPTS and not explicit:
                    continue
                new.append((s, ride))
        new.sort(key=lambda p: p[1].start, reverse=True)
        pending.sort(key=lambda p: p[1].start, reverse=True)
        return new, pending

    # step 3: one Garmin lookup

    async def lookup(self, rides: _Rides) -> list[dict] | None:
        """Garmin's activities over the rides' local days plus one on each side, uncached; None when the
        lookup failed and stopped the run. Raises PaceError(auth_required)."""
        days = [self.day(ride.start) for _, ride in rides]
        ok, rows, err = await safe_call("get_activities_by_date", (min(days) - _DAY).isoformat(),
                                        (max(days) + _DAY).isoformat(), None)
        if not ok:
            assert err is not None
            if err.code == "auth_required":
                raise PaceError.from_api(err)
            self.stopped = "budget" if err.code == "deferred" else err.code
            return None
        if not isinstance(rows, list):  # not "no activities": the rides may be on Garmin already
            self.stopped = "internal"
            return None
        return [r for r in rows if isinstance(r, dict) and type(r.get("activityId")) is int]

    def match(self, new: _Rides, pending: _Rides, rows: list[dict]) -> _Rides:
        """Record what Garmin already holds; return the new rides it does not."""
        for s, ride in pending:
            rec = self.held(s, ride.source_id)
            assert rec is not None
            row = find_match(ride, rows)
            if row is not None:
                rec.update(garmin_id=row["activityId"], rename="pending" if rec.get("title") else None, at=self.at)
            else:
                sent = _aware(rec.get("at"))
                if sent is None or self.now - sent >= PENDING_GRACE:
                    rec.update(status="failed", rename=None, attempts=_attempts(rec) + 1, error=dict(_LOST),
                               at=self.at)
                    s.counted.add(ride.source_id)
        left = []
        for s, ride in new:
            row = find_match(ride, rows)
            if row is None:
                left.append((s, ride))
                continue
            # Never renamed: the athlete may have named it.
            self.record(s, ride, "on_garmin", garmin_id=row["activityId"],
                        attempts=_attempts(self.held(s, ride.source_id)))
            s.entry["matched"].append({**_ride(ride), "garmin_id": row["activityId"],
                                       "garmin_name": row.get("activityName"), "garmin_type": _type_key(row)})
        return left

    # output

    def failed(self, s: _Source) -> list[dict]:
        """Every ride the ledger holds as failed inside the window, newest first; `new` when this run counted it."""
        out: list[tuple[datetime, dict]] = []
        for sid, rec in self.ledger.get(s.name, {}).items():
            start = _aware(rec.get("start")) if isinstance(rec, dict) and rec.get("status") == "failed" else None
            if start is None or not s.first <= self.day(start) <= s.last:
                continue
            err = rec["error"] if isinstance(rec.get("error"), dict) else {}
            n = _attempts(rec)
            out.append((start, {"source_id": sid, "start": rec["start"], "title": rec.get("title"),
                                "code": err.get("code"), "message": err.get("message"), "attempts": n,
                                "gave_up": n >= MAX_ATTEMPTS, "new": sid in s.counted}))
        out.sort(key=lambda p: p[0], reverse=True)
        return [f for _, f in out]

    def result(self) -> dict[str, Any]:
        for s in self.runs:
            s.entry["failed"] = self.failed(s)
        return {"stopped": self.stopped, "sources": [s.entry for s in self.runs]}

    def last_run(self) -> None:
        """Record each source's outcome in sources.json; informative only, so a failure here is logged."""
        done = {s.name: {"at": self.now.isoformat(), "status": s.entry["status"],
                         "uploaded": len(s.entry["uploaded"])} for s in self.runs}

        def change(settings: dict[str, dict]) -> None:
            for name, run in done.items():
                if isinstance(settings.get(name), dict):
                    settings[name]["last_run"] = run

        try:
            update_settings(change)
        except PaceError as err:
            log(f"sync: last_run not recorded: {err.message}")

    async def go(self, sources: dict[str, Source], settings: dict[str, dict], names: list[str]) -> None:
        for name in names:
            await self.list_rides(self.add(name, sources.get(name), settings[name]))
        new, pending = self.sort()
        if (new or pending) and not self.stopped:
            rows = await self.lookup(new + pending)
            if rows is not None:
                new = self.match(new, pending, rows)
                if not self.args.dry_run:
                    save_ledger(self.ledger)
        # Step 5, the upload decision: a dry run plans the rides left; no upload is tried yet, so they remain.
        target = "planned" if self.args.dry_run and not self.stopped else "remaining"
        for s, ride in new:
            s.entry[target].append(_ride(ride))


async def run_sync(args: RunArgs, sources: dict[str, Source], *, now: datetime,
                   clock: Callable[[], float] = time.monotonic,
                   sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> dict[str, Any]:
    """Sync the enabled sources (or `args.source`); `now` is aware local time, whose tzinfo defines the days.

    Returns `{"stopped", "sources": [entry, ...]}`, one entry per source in name order. Raises PaceError:
    bad_args for an unknown or disabled `args.source`, auth_required without Garmin tokens or when Garmin
    refuses them, internal ("busy") when another run holds the lock. A dry run takes no lock and writes
    nothing."""
    settings = load_settings()
    names = _selected(args.source, sources, settings)
    if not names:
        return {"stopped": None, "sources": []}
    if not pace.auth.auth_status()["authenticated"]:
        raise PaceError("auth_required", "No Garmin tokens; no ride was synced.")
    with nullcontext() if args.dry_run else run_lock():
        if not args.dry_run:
            _empty(tmp_dir())  # a killed run leaves its file
        ledger = load_ledger()
        with ratelimit.budget(args.max_calls, args.max_seconds):
            run = _Run(args, now, clock, ledger)
            try:
                await run.go(sources, settings, names)
            finally:
                if not args.dry_run:
                    run.last_run()
    return run.result()
