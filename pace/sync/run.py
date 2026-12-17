"""`pace sync run`: rides from the enabled sources into Garmin Connect (spec, Run steps).

Per source, the session and the list of rides in its window; then the ledger drops the rides already
handled, and one Garmin lookup matches the rest against what Garmin already holds. Pending renames go
out next, then the uploads, newest first, each renamed at once; uploads Garmin had not listed yet are
looked up again after a short wait. Everything runs inside one `pace.ratelimit.budget`, and source
calls get the budget's time left.
"""

import asyncio
import gzip
import hashlib
import io
import re
import time
import zlib
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Any

import pace.auth
from pace import ratelimit
from pace.api import ApiError, ends_budget, safe_call
from pace.envelope import PaceError, log
from pace.sync.match import MAX_SPAN_S, find_match
from pace.sync.source import (EXTS, MAX_FILE_BYTES, STATUSES, Listing, LoginStore, Source, SourceActivity,
                              SourceError, SourceFile, login_hint)
from pace.sync.state import (LOOKBACK_DAYS, MAX_ATTEMPTS, load_ledger, load_settings, run_lock, save_ledger,
                             tmp_dir, update_settings)
from pace.writes import invalidate

MAX_CALLS = 30
MAX_SECONDS = 240
RIDE_MIN_S = 20.0  # a ride starts only while this much of the budget's time is left
SOURCE_MARGIN_S = 10.0  # a source call gets the time left minus this
PENDING_GRACE = timedelta(days=1)  # a pending upload Garmin still does not list after this is failed
RESOLVE_WAITS_S = (5.0, 10.0)  # waits before looking this run's pending uploads up again
TEMP_ID_MAX = 64  # a longer source id is cut to 48 characters plus a hash in the temp file name
#: Cached activity lists an upload makes stale; a rename adds `get_activity:<id>`.
INVALIDATE = ("get_activities_by_date:", "activities:", "get_last_activity")
#: Garmin refusing the call itself: a refused rename is not retried. Uploads also count `internal`.
REFUSALS = ("rejected", "not_found", "endpoint_unavailable", "bad_args")

_DAY = timedelta(days=1)
_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")
_LOST = {"code": "not_found", "message": "Garmin did not list the upload a day after it was sent"}
_NOT_LISTED = "Not listed: the run's time ran out."


class BadFile(Exception):
    """A file pace will not upload; its message says why (and never holds the file's content)."""


def prepare_file(f: SourceFile) -> bytes:
    """The bytes to upload: gunzipped when gzipped, otherwise as the source made them. Raises BadFile for
    a type other than EXTS, broken gzip data, a file over MAX_FILE_BYTES or a FIT file without `.FIT`."""
    if not isinstance(f, SourceFile) or f.ext not in EXTS:
        raise BadFile("Unsupported file type: pace uploads FIT, GPX and TCX files.")
    data = f.data
    if not isinstance(data, bytes):
        raise BadFile("The source gave no file data.")
    if data[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as z:
                data = z.read(MAX_FILE_BYTES + 1)  # no further: a small archive may unpack to gigabytes
        except (OSError, EOFError, zlib.error) as exc:
            raise BadFile("Broken gzip data.") from exc
    if len(data) > MAX_FILE_BYTES:
        raise BadFile(f"File over {MAX_FILE_BYTES // 2**20} MB.")
    if f.ext == "fit" and data[8:12] != b".FIT":
        raise BadFile("Not a FIT file: no .FIT header.")
    return data


def _dicts(value: Any) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def parse_upload(resp: Any) -> tuple[str, int | None, str | None]:
    """Garmin's 2xx answer to an upload (garth raises on 4xx and 5xx): ("uploaded", id, None),
    ("pending", None, None) while Garmin still processes the file (its usual answer, also for a body
    without an import result), ("duplicate", id or None, None) or ("refused", None, message)."""
    try:
        body = resp.json()
    except (AttributeError, TypeError, ValueError):  # not JSON
        return "pending", None, None
    result = body.get("detailedImportResult") if isinstance(body, dict) else None
    if not isinstance(result, dict):
        return "pending", None, None
    for done in _dicts(result.get("successes")):
        if type(done.get("internalId")) is int:
            return "uploaded", done["internalId"], None
    failures = _dicts(result.get("failures"))
    messages: list[str] = []
    for failure in failures:
        texts = [m["content"] for m in _dicts(failure.get("messages")) if isinstance(m.get("content"), str)]
        if any("duplicate" in t.lower() for t in texts):
            found = failure.get("internalId")
            return "duplicate", found if type(found) is int else None, None
        messages += texts
    if failures:
        return "refused", None, "; ".join(messages) or "Garmin refused the file."
    return "pending", None, None


def _trouble(err: ApiError) -> str | None:
    """The `stopped` code when every later Garmin call would fail too: the budget spent (`deferred`), or
    an error that stops the budget in safe_call (Garmin throttling or not answering); else None."""
    if err.code == "deferred":
        return "budget"
    return err.code if ends_budget(err) else None


def _temp_name(source: str, source_id: str, ext: str) -> str:
    """`<source>-<id>.<ext>` with every character outside [A-Za-z0-9_-] replaced, so it stays in tmp/; an id
    longer than TEMP_ID_MAX keeps its first 48 characters and 12 hex digits of its sha256."""
    safe = _UNSAFE.sub("_", source_id)
    if len(safe) > TEMP_ID_MAX:
        safe = f"{safe[:48]}-{hashlib.sha256(safe.encode()).hexdigest()[:12]}"
    return f"{_UNSAFE.sub('_', source)}-{safe}.{ext}"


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


def _status(exc: Exception) -> str:
    """The source status a source call's exception stands for: a SourceError's own (`ok` or an unknown one read
    as `error`), else `error`."""
    if isinstance(exc, SourceError) and exc.status in STATUSES and exc.status != "ok":
        return exc.status
    return "error"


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
    download_failed: bool = False  # its last download raised: one more in a row stops the source

    @property
    def store(self) -> LoginStore:
        return LoginStore(self.name)


_Rides = list[tuple[_Source, SourceActivity]]


class _Run:
    def __init__(self, args: RunArgs, now: datetime, clock: Callable[[], float],
                 sleep: Callable[[float], Awaitable[None]], ledger: dict[str, dict[str, dict]]) -> None:
        self.args = args
        self.now = now
        self.tz = now.tzinfo
        self.today = now.date()
        self.at = _utc(now)
        self.clock = clock
        self.sleep = sleep
        self.deadline = clock() + args.max_seconds
        self.ledger = ledger
        self.runs: list[_Source] = []
        self.stopped: str | None = None
        self.waiting: list[tuple[SourceActivity, dict, dict]] = []  # this run's pending uploads: ledger, output
        self.server_errors = 0  # upload answers in a row that were a 5xx
        self.sent = False  # Garmin took an upload
        self.found = False  # step 3 found an earlier upload: cached lists made before Garmin listed it lack it
        self.renamed: list[int] = []  # ids of the activities renamed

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

    def save(self) -> None:
        save_ledger(self.ledger)

    def on_garmin(self, s: _Source, ride: SourceActivity, garmin_id: int | None, row: dict | None) -> None:
        """Record a ride Garmin already holds (earlier attempts kept). Never renamed: the athlete may have named it."""
        self.record(s, ride, "on_garmin", garmin_id=garmin_id, attempts=_attempts(self.held(s, ride.source_id)))
        row = row or {}
        s.entry["matched"].append({**_ride(ride), "garmin_id": garmin_id, "garmin_name": row.get("activityName"),
                                   "garmin_type": _type_key(row)})

    def fail(self, s: _Source, ride: SourceActivity, code: str, message: str | None) -> None:
        """A refusal, counted: ledger `failed` with attempts plus one; given up at MAX_ATTEMPTS."""
        self.record(s, ride, "failed", attempts=_attempts(self.held(s, ride.source_id)) + 1,
                    error={"code": code, "message": message})
        s.counted.add(ride.source_id)
        self.save()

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
        status = _status(exc)
        if isinstance(exc, SourceError):
            message, hint = exc.message, exc.hint
        else:  # its text may hold a signed URL or a token
            message, hint = f"{s.entry['title']} failed: {type(exc).__name__}", None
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
        valid = 0
        seen: set[str] = set()
        for item in listing.activities:
            ride = _valid(item)
            if ride is None:
                skipped += 1
                continue
            valid += 1
            if ride.source_id not in seen and s.first <= self.day(ride.start) <= s.last:
                seen.add(ride.source_id)
                s.rides.append(ride)
        s.entry["skipped"] = skipped
        if skipped and not valid:  # not "nothing new": the source's answer may have changed shape
            rides = "ride" if skipped == 1 else "rides"
            s.entry.update(status="error", message=f"{skipped} {s.entry['title']} {rides} could not be read.")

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

    async def lookup(self, rides: list[SourceActivity], *, strict: bool = True) -> list[dict] | None:
        """Garmin's activities over the rides' local days plus one on each side, uncached; None when the
        lookup failed. A failure stops the run when `strict` (step 3: nothing is uploaded unchecked), else
        only when Garmin is in trouble. Raises PaceError(auth_required)."""
        days = [self.day(ride.start) for ride in rides]
        ok, rows, err = await safe_call("get_activities_by_date", (min(days) - _DAY).isoformat(),
                                        (max(days) + _DAY).isoformat(), None)
        if not ok:
            assert err is not None
            if err.code == "auth_required":
                raise PaceError.from_api(err)
            self.stopped = self.stopped or _trouble(err) or (err.code if strict else None)
            return None
        if not isinstance(rows, list):  # not "no activities": the rides may be on Garmin already
            if strict:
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
                self.found = True
            elif not self.args.dry_run:  # a dry run counts nothing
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
            else:
                self.on_garmin(s, ride, row["activityId"], row)
        return left

    # step 4: renames

    async def rename(self, rec: dict) -> bool:
        """Send a pending rename: `done`, `refused` on a 4xx (never retried), else still `pending` for a later
        run, and Garmin trouble stops the run. True when the call went out. The caller saves the ledger before
        (auth_required raises PaceError) and after."""
        ok, _, err = await safe_call("set_activity_name", rec["garmin_id"], rec["title"])
        if ok:
            rec["rename"] = "done"
            self.renamed.append(rec["garmin_id"])
            return True
        assert err is not None
        if err.code == "auth_required":
            raise PaceError.from_api(err)
        if err.code in REFUSALS:
            rec["rename"] = "refused"
        self.stopped = self.stopped or _trouble(err)
        return err.code != "deferred"

    async def send_renames(self) -> None:
        """The renames left pending by step 3 or an earlier run, in the ledger of this run's sources (inside
        the window or not), newest first; each one sent is reported in `renamed`."""
        todo = [(s, sid, rec) for s in self.runs for sid, rec in self.ledger.get(s.name, {}).items()
                if isinstance(rec, dict) and rec.get("status") == "uploaded" and rec.get("rename") == "pending"
                and type(rec.get("garmin_id")) is int and isinstance(rec.get("title"), str) and rec["title"]]
        todo.sort(key=lambda t: str(t[2].get("start")), reverse=True)
        for s, sid, rec in todo:
            if self.stopped:
                return
            sent = await self.rename(rec)
            self.save()
            if sent:
                s.entry["renamed"].append({"source_id": sid, "start": rec.get("start"), "title": rec["title"],
                                           "garmin_id": rec["garmin_id"], "rename": rec["rename"]})

    # step 5: uploads

    async def upload_all(self, new: _Rides) -> None:
        """Each ride newest first, while the budget lasts and its source works; the rest go to `remaining`."""
        for s, ride in new:
            settled = False
            if not self.stopped and s.entry["status"] == "ok":
                if self.left() < RIDE_MIN_S:
                    self.stopped = "budget"
                else:
                    settled = await self.upload(s, ride)
            if not settled:
                s.entry["remaining"].append(_ride(ride))

    async def upload(self, s: _Source, ride: SourceActivity) -> bool:
        """Download one ride and upload it. True when the ledger holds the outcome; False when the ride goes to
        `remaining`, uncounted (a failed download, a 5xx, Garmin trouble). Raises PaceError(auth_required)."""
        assert s.source is not None  # a source not installed lists no ride
        try:
            file = await asyncio.to_thread(s.source.download, s.store, ride, self.left() - SOURCE_MARGIN_S)
        except Exception as exc:  # noqa: BLE001 -- the ride or its source stops for this run, the others go on
            self.download_failed(s, exc)
            return False
        s.download_failed = False
        try:
            data = prepare_file(file)
        except BadFile as exc:
            self.fail(s, ride, "bad_file", str(exc))
            return True
        path = tmp_dir() / _temp_name(s.name, ride.source_id, file.ext)
        try:
            try:
                path.write_bytes(data)
            except OSError as exc:  # disk full or the like: every later ride would meet it too
                log(f"sync: temp file not written: {type(exc).__name__}: {exc.strerror}")
                self.stopped = self.stopped or "internal"
                return False
            ok, resp, err = await safe_call("upload_activity", str(path))
        finally:
            path.unlink(missing_ok=True)
        server = err is not None and err.code == "network" and err.http is not None  # a 5xx (or 408)
        self.server_errors = self.server_errors + 1 if server else 0
        if ok:
            kind, garmin_id, message = parse_upload(resp)
        else:
            assert err is not None
            if err.code == "auth_required":
                raise PaceError.from_api(err)
            if err.code == "rejected" and err.http == 409:
                kind, garmin_id, message = "duplicate", None, None
            elif err.code in REFUSALS or err.code == "internal":
                self.fail(s, ride, err.code, err.message)
                return True
            else:  # a 5xx is one file Garmin cannot take now; a second in a row means Garmin is in trouble
                if not server or self.server_errors >= 2:
                    self.stopped = self.stopped or _trouble(err) or err.code
                return False
        if kind == "refused":
            self.fail(s, ride, "rejected", message)
        elif kind == "duplicate":
            await self.duplicate(s, ride, garmin_id)
        else:
            await self.uploaded(s, ride, garmin_id)
        return True

    def download_failed(self, s: _Source, exc: Exception) -> None:
        """A download raised. A first `error` in a row of this source leaves only that ride for the next run (a file
        not ready yet, one file the source cannot give), as a Garmin 5xx does; a second in a row, or any other
        status, stops the source; with too little time left it is the budget (source_failed)."""
        if _status(exc) == "error" and not s.download_failed and self.left() >= SOURCE_MARGIN_S:
            s.download_failed = True
            why = exc.message if isinstance(exc, SourceError) else type(exc).__name__  # never an exception's text
            log(f"sync: {s.name}: a download failed ({why}); the ride waits for the next run")
            return
        self.source_failed(s, exc)

    async def duplicate(self, s: _Source, ride: SourceActivity, garmin_id: int | None) -> None:
        """Garmin already holds the ride: `on_garmin`, with its id looked up by time when the answer had none
        (null when not found)."""
        row = None
        if garmin_id is None:
            rows = await self.lookup([ride], strict=False)
            row = find_match(ride, rows) if rows else None
            garmin_id = row["activityId"] if row else None
        self.on_garmin(s, ride, garmin_id, row)
        self.save()

    async def uploaded(self, s: _Source, ride: SourceActivity, garmin_id: int | None) -> None:
        """Garmin took the file: ledger `uploaded`, renamed at once when the source gave a title. Without an
        id (Garmin still processing the file) the resolve step, or step 3 of a later run, looks it up."""
        self.sent = True
        rec = self.record(s, ride, "uploaded", garmin_id=garmin_id, rename="pending" if ride.title else None,
                          attempts=_attempts(self.held(s, ride.source_id)))
        self.save()
        out = {**_ride(ride), "garmin_id": garmin_id, "rename": rec["rename"]}
        s.entry["uploaded"].append(out)
        if garmin_id is None:
            self.waiting.append((ride, rec, out))
        else:
            await self.rename_new(rec, out)

    async def rename_new(self, rec: dict, out: dict) -> None:
        """Rename a ride uploaded in this run, now that it has its id; its `uploaded` entry follows."""
        if rec["rename"] == "pending" and not self.stopped:
            await self.rename(rec)
            self.save()
        out.update(garmin_id=rec["garmin_id"], rename=rec["rename"])

    async def resolve(self) -> None:
        """This run's pending uploads: wait, look them up by time, record and rename the ones Garmin lists; once
        per RESOLVE_WAITS_S, only while the budget allows. Step 3 of a later run finds the rest."""
        for delay in RESOLVE_WAITS_S:
            if not self.waiting or self.stopped or self.left() - delay < RIDE_MIN_S:
                return
            await self.sleep(delay)
            rows = await self.lookup([ride for ride, _, _ in self.waiting], strict=False)
            if rows is None:
                continue
            still = []
            for ride, rec, out in self.waiting:
                row = find_match(ride, rows)
                if row is None:
                    still.append((ride, rec, out))
                    continue
                rec["garmin_id"] = row["activityId"]
                self.save()
                await self.rename_new(rec, out)
            self.waiting = still

    def drop_cache(self) -> None:
        """Step 6: after an upload, a rename or an earlier upload found in step 3, drop the cached activity lists
        and the renamed activities."""
        if self.sent or self.found or self.renamed:
            invalidate(INVALIDATE + tuple(f"get_activity:{i}" for i in self.renamed))

    # output

    def failed(self, s: _Source) -> list[dict]:
        """Every ride the ledger holds as failed inside the window, newest first; `new` when this run counted it,
        `at` the record's time (ISO UTC: when it last failed, so for a given-up ride when it was given up)."""
        out: list[tuple[datetime, dict]] = []
        for sid, rec in self.ledger.get(s.name, {}).items():
            start = _aware(rec.get("start")) if isinstance(rec, dict) and rec.get("status") == "failed" else None
            if start is None or not s.first <= self.day(start) <= s.last:
                continue
            err = rec["error"] if isinstance(rec.get("error"), dict) else {}
            n = _attempts(rec)
            out.append((start, {"source_id": sid, "start": rec["start"], "title": rec.get("title"),
                                "code": err.get("code"), "message": err.get("message"), "attempts": n,
                                "gave_up": n >= MAX_ATTEMPTS, "new": sid in s.counted, "at": rec.get("at")}))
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
            rows = await self.lookup([ride for _, ride in new + pending])
            if rows is not None:
                new = self.match(new, pending, rows)
                if not self.args.dry_run:
                    self.save()
        if self.args.dry_run:  # the rides left are what a real run would upload
            for s, ride in new:
                s.entry["remaining" if self.stopped else "planned"].append(_ride(ride))
            return
        if not self.stopped:
            await self.send_renames()
        await self.upload_all(new)
        await self.resolve()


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
            run = _Run(args, now, clock, sleep, ledger)
            try:
                await run.go(sources, settings, names)
            finally:  # also after auth_required: what was uploaded is on Garmin
                if not args.dry_run:
                    run.drop_cache()
                    run.last_run()
    return run.result()
