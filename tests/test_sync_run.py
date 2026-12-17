"""`pace sync run` core: sources, window, ledger, the Garmin lookup and matching, the budget and the lock."""

import asyncio
import gzip
import hashlib
import re
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pace.api import ApiError
from pace.commands.schema import build_schema
from pace.envelope import PaceError
from pace.sync import state
from pace.sync.run import INVALIDATE, BadFile, RunArgs, parse_upload, prepare_file, run_sync
from pace.sync.source import Listing, SessionInfo, SourceActivity, SourceError, SourceFile, login_hint
from pace.sync.state import load_ledger, load_settings, run_lock, save_ledger, tmp_dir, update_settings

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=ZoneInfo("Europe/Rome"))
FIT = bytes(8) + b".FIT" + bytes(4)
UPLOADED = {"detailedImportResult": {"successes": [{"internalId": 1000000001}], "failures": []}}
PENDING = {"detailedImportResult": {"successes": [], "failures": []}}


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setattr("pace.config.PACE_HOME", tmp_path)
    monkeypatch.setattr("pace.config.CACHE_DB", tmp_path / "cache.db")
    monkeypatch.setattr("pace.auth.auth_status", lambda: {"authenticated": True})
    no_sleep.delays.clear()


class FakeSource:
    """A source holding `rides`; `list` returns them all (the core filters), `download` a FIT file."""

    def __init__(self, name: str, rides: list[SourceActivity], *, session: SessionInfo = SessionInfo(True, True, None),
                 list_error: Exception | None = None, download_errors: dict[str, Exception] | None = None,
                 files: dict[str, SourceFile] | None = None, on_list: Any = None, on_download: Any = None,
                 skipped: int = 0) -> None:
        self.name = name
        self.title = name.upper()
        self.rides = list(rides)
        self._session = session
        self.list_error = list_error
        self.download_errors = download_errors or {}
        self.files = files or {}
        self.on_list = on_list
        self.on_download = on_download
        self.skipped = skipped
        self.calls: list[tuple[str, tuple]] = []

    def login(self, store, remember):
        raise AssertionError("login is human-only")

    def session(self, store) -> SessionInfo:
        return self._session

    def list(self, store, start, end, timeout_s) -> Listing:
        self.calls.append(("list", (store, start, end, timeout_s)))
        if self.on_list:
            self.on_list()
        if self.list_error:
            raise self.list_error
        return Listing(list(self.rides), self.skipped)

    def download(self, store, activity, timeout_s) -> SourceFile:
        self.calls.append(("download", (store, activity, timeout_s)))
        if self.on_download:
            self.on_download()
        if activity.source_id in self.download_errors:
            raise self.download_errors[activity.source_id]
        return self.files.get(activity.source_id, SourceFile(FIT, "fit"))

    def logout(self, store) -> list[str]:
        return []


class Resp:
    """A `requests.Response` stand-in: `json()` returns `body`, or raises it when it is an exception."""

    def __init__(self, status_code: int, body: Any) -> None:
        self.status_code = status_code
        self.body = body

    def json(self) -> Any:
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


class Fake:
    """Garmin safe_call stand-in: answers per method (a value, an ApiError, or a callable of the call's args)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.answers: dict[str, Any] = {"get_activities_by_date": [], "upload_activity": Resp(201, UPLOADED),
                                        "set_activity_name": {}}

    async def __call__(self, name: str, /, *args: Any, **kwargs: Any):
        self.calls.append((name, args, kwargs))
        answer = self.answers[name]
        if callable(answer):
            answer = answer(*args, **kwargs)
        if isinstance(answer, ApiError):
            return False, None, answer
        return True, answer, None

    def methods(self) -> list[str]:
        return [c[0] for c in self.calls]


@pytest.fixture
def fake(monkeypatch) -> Fake:
    f = Fake()
    monkeypatch.setattr("pace.sync.run.safe_call", f)
    return f


@pytest.fixture
def invalidated(monkeypatch) -> list[str]:
    """The cache prefixes the run drops."""
    seen: list[str] = []
    monkeypatch.setattr("pace.sync.run.invalidate", lambda prefixes: seen.extend(prefixes))
    return seen


class Sleeper:
    """An async no-op sleep that records its delays."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


no_sleep = Sleeper()


def enable(name: str, since: str) -> None:
    update_settings(lambda s: s.update({name: {"enabled": True, "since": since, "last_run": None}}))


def ride(id: Any, start_utc: str, dur: float = 3600, title: Any = "T") -> SourceActivity:
    return SourceActivity(id, datetime.fromisoformat(start_utc).replace(tzinfo=UTC), dur, title)


def row(garmin_id: int, start_gmt: str, dur: float = 3600.0, name: str = "Al Ain Virtual Cycling") -> dict:
    return {"activityId": garmin_id, "activityName": name, "activityType": {"typeKey": "virtual_ride"},
            "startTimeGMT": start_gmt, "duration": dur}


def utc_iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def rec(status: str, start_utc: str, *, garmin_id: int | None = None, rename: str | None = None, attempts: int = 0,
        error: dict | None = None, at: datetime = NOW - timedelta(hours=2), title: str | None = "T") -> dict:
    return {"status": status, "start": start_utc + "Z", "title": title, "garmin_id": garmin_id, "rename": rename,
            "attempts": attempts, "error": error, "at": utc_iso(at)}


def seed(source: str, records: dict[str, dict]) -> None:
    ledger = load_ledger()
    ledger[source] = records
    save_ledger(ledger)


def go(*sources: FakeSource, clock=time.monotonic, sleep=no_sleep, **args: Any) -> dict:
    return asyncio.run(run_sync(RunArgs(**args), {s.name: s for s in sources}, now=NOW, clock=clock, sleep=sleep))


def ids(rides: list[dict]) -> list[str]:
    return [r["source_id"] for r in rides]


# --- which sources, which window ------------------------------------------------------------------

def test_no_enabled_source_makes_no_call(fake):
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")])
    assert go(src) == {"stopped": None, "sources": []}
    assert src.calls == [] and fake.calls == []


def test_window_is_local_days(fake):
    enable("a", "2026-11-01")  # older than the 30-day lookback
    src = FakeSource("a", [ride("in", "2026-11-15T23:30:00"), ride("out", "2026-11-15T22:30:00"),
                           ride("late", "2026-12-16T23:30:00")])  # 00:30 on Dec 17 in Rome: after `to`
    entry = go(src, dry_run=True)["sources"][0]
    assert set(entry) == {"source", "title", "status", "window", "uploaded", "matched", "renamed", "planned",
                          "failed", "remaining", "skipped", "hint", "message"}
    assert entry["window"] == {"from": "2026-11-16", "to": "2026-12-16"}
    _, start, end, _ = src.calls[0][1]  # ("list", (store, start, end, timeout_s))
    assert start == datetime(2026, 11, 15, 23, 0, tzinfo=UTC) and end == datetime(2026, 12, 16, 23, 0, tzinfo=UTC)
    assert ids(entry["planned"]) == ["in"]
    assert entry["planned"][0] == {"source_id": "in", "start": "2026-11-15T23:30:00Z", "title": "T"}


def test_explicit_from_may_precede_since(fake):
    enable("a", "2026-12-10")
    assert go(FakeSource("a", []), dry_run=True)["sources"][0]["window"]["from"] == "2026-12-10"
    entry = go(FakeSource("a", []), dry_run=True, from_=date(2026, 10, 1))["sources"][0]
    assert entry["window"]["from"] == "2026-10-01"


def test_bad_source_args(fake):
    for args in ({"source": "nope"}, {"source": "off"}):  # unknown; known but disabled
        with pytest.raises(PaceError) as err:
            go(FakeSource("off", []), **args)
        assert err.value.code == "bad_args"


def test_no_garmin_tokens_is_auth_required(fake, monkeypatch):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")])
    monkeypatch.setattr("pace.auth.auth_status", lambda: {"authenticated": False})
    with pytest.raises(PaceError) as err:
        go(src)
    assert err.value.code == "auth_required" and src.calls == []


def test_busy_lock(fake, monkeypatch):
    monkeypatch.setattr("pace.sync.run.run_lock", lambda: state.run_lock(timeout_s=0.1))
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")])
    with run_lock():
        with pytest.raises(PaceError) as err:
            go(src)
        assert "busy" in err.value.message
        assert len(go(src, dry_run=True)["sources"][0]["planned"]) == 1  # dry runs take no lock


# --- what the source returns ----------------------------------------------------------------------

def test_duplicate_rows_count_once(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00"), ride("r1", "2026-12-15T16:00:00")])
    assert len(go(src, dry_run=True)["sources"][0]["planned"]) == 1


def test_bad_source_rides_are_skipped(fake):
    enable("a", "2026-12-01")
    aware = "2026-12-15T16:00:00"
    src = FakeSource("a", [
        SourceActivity("naive", datetime(2026, 12, 15, 16), 3600),
        ride("nan", aware, dur=float("nan")), ride("inf", aware, dur=float("inf")),
        ride("neg", aware, dur=-1), ride("long", aware, dur=8 * 86400), ride(7, aware),
        ride("ok", aware, title=7),  # kept, but a title that is not a string is dropped
    ], skipped=2)
    entry = go(src, dry_run=True)["sources"][0]
    assert entry["skipped"] == 8 and entry["planned"] == [{"source_id": "ok", "start": aware + "Z", "title": None}]
    assert entry["status"] == "ok" and entry["message"] is None  # some rides read: the source works


def test_a_listing_with_no_readable_ride_is_an_error(fake):
    for name in ("a", "b", "c"):
        enable(name, "2026-12-01")
    gave_up = rec("failed", "2026-12-14T16:00:00", attempts=3, error={"code": "rejected", "message": "bad"})
    seed("a", {"f": gave_up})
    unreadable = FakeSource("a", [], skipped=3)  # the source could read none of its rows
    invalid = FakeSource("b", [ride("nan", "2026-12-15T16:00:00", dur=float("nan"))])  # nor could the core
    empty = FakeSource("c", [])  # no ride at all is fine
    a, b, c = go(unreadable, invalid, empty)["sources"]
    assert (a["status"], a["message"], a["skipped"]) == ("error", "3 A rides could not be read.", 3)
    assert (b["status"], b["message"], b["skipped"]) == ("error", "1 B rides could not be read.", 1)
    assert all(e[k] == [] for e in (a, b) for k in ("uploaded", "matched", "renamed", "planned", "remaining"))
    assert [(f["source_id"], f["new"]) for f in a["failed"]] == [("f", False)]  # nothing counted
    assert (c["status"], c["message"], c["skipped"]) == ("ok", None, 0)
    assert fake.calls == [] and load_ledger()["a"] == {"f": gave_up} and "b" not in load_ledger()
    assert load_settings()["a"]["last_run"]["status"] == "error"


def test_source_problems_stay_in_their_entry(fake):
    for name in ("a", "b", "c"):
        enable(name, "2026-12-01")
    bad = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")], list_error=SourceError("auth_required", "expired", "HINT"))
    good = FakeSource("b", [ride("r1", "2026-12-15T16:00:00")])
    out = FakeSource("c", [ride("r1", "2026-12-15T16:00:00")], session=SessionInfo(False, False, None))
    data = go(bad, good, out, dry_run=True)
    a, b, c = data["sources"]
    assert (a["status"], a["hint"], a["message"]) == ("auth_required", "HINT", "expired")
    assert b["status"] == "ok" and len(b["planned"]) == 1
    assert c["status"] == "not_logged_in" and c["hint"] == login_hint("c") and out.calls == []
    assert data["stopped"] is None


def test_in_use_and_unexpected_source_errors(fake):
    enable("a", "2026-12-01")
    enable("b", "2026-12-01")
    busy = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")], list_error=SourceError("in_use", "riding"))
    broken = FakeSource("b", [ride("r1", "2026-12-15T16:00:00")],
                        list_error=KeyError("https://x?X-Amz-Signature=SECRET"))
    a, b = go(busy, broken)["sources"]
    assert a["status"] == "in_use" and a["planned"] == a["remaining"] == []
    assert b["status"] == "error" and "KeyError" in b["message"] and "SECRET" not in b["message"]
    assert load_settings()["b"]["last_run"]["status"] == "error"
    assert fake.calls == []


def test_list_failure_near_the_deadline_is_the_budget(fake, monkeypatch, capsys):
    monkeypatch.setattr("pace.envelope.VERBOSE", True)
    enable("a", "2026-12-01")
    enable("b", "2026-12-01")
    t = [0.0]
    a = FakeSource("a", [], list_error=SourceError("error", "MyWhoosh did not answer"),
                   on_list=lambda: t.__setitem__(0, 235.0))
    b = FakeSource("b", [ride("r1", "2026-12-15T16:00:00")])
    data = go(a, b, clock=lambda: t[0])
    assert data["stopped"] == "budget" and [e["status"] for e in data["sources"]] == ["ok", "ok"]
    assert [e["message"] for e in data["sources"]] == ["Not listed: the run's time ran out."] * 2
    assert b.calls == [] and fake.calls == []  # 5 s left: too little to list another source
    logged = capsys.readouterr().err
    assert "SourceError" in logged and "did not answer" not in logged  # the class name, never the text


def test_enabled_source_not_installed_is_an_error(fake):
    enable("a", "2026-12-01")
    enable("gone", "2026-12-01")
    src = FakeSource("a", [])
    a, gone = go(src)["sources"]
    assert a["status"] == "ok" and [c[0] for c in src.calls] == ["list"]
    assert {k: gone[k] for k in ("source", "title", "status", "message")} == {
        "source": "gone", "title": "gone", "status": "error", "message": "gone is enabled but not installed."}
    assert all(gone[k] == [] for k in ("uploaded", "matched", "renamed", "planned", "failed", "remaining"))
    assert fake.calls == [] and load_settings()["gone"]["last_run"]["status"] == "error"


# --- ledger and Garmin lookup ---------------------------------------------------------------------

def test_ledger_skips_known_rides_and_given_up_unless_explicit(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("new", "2026-12-15T16:00:00"), ride("f1", "2026-12-14T16:00:00"),
                           ride("g", "2026-12-13T16:00:00"), ride("u", "2026-12-12T16:00:00"),
                           ride("f3", "2026-12-11T16:00:00")])
    refused = {"code": "rejected", "message": "bad"}
    seed("a", {"g": rec("on_garmin", "2026-12-13T16:00:00", garmin_id=1000000001),
               "u": rec("uploaded", "2026-12-12T16:00:00", garmin_id=1000000002, rename="done"),
               "f3": rec("failed", "2026-12-11T16:00:00", attempts=3, error=refused),
               "f1": rec("failed", "2026-12-14T16:00:00", attempts=1, error=refused)})
    entry = go(src, dry_run=True)["sources"][0]
    assert ids(entry["planned"]) == ["new", "f1"]  # newest first
    seeded = utc_iso(NOW - timedelta(hours=2))  # `at` is the ledger record's, not the run's
    assert [(f["source_id"], f["attempts"], f["gave_up"], f["new"], f["code"], f["at"]) for f in entry["failed"]] == [
        ("f1", 1, False, False, "rejected", seeded), ("f3", 3, True, False, "rejected", seeded)]
    entry = go(src, dry_run=True, from_=date(2026, 12, 1), to=date(2026, 12, 16))["sources"][0]
    assert "f3" in ids(entry["planned"])


def test_matches_go_to_the_ledger_and_are_never_renamed(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-14T16:00:00"), ride("r2", "2026-12-15T16:00:00")])
    fake.answers["get_activities_by_date"] = [row(1000000001, "2026-12-14 16:00:00"),
                                              row(1000000002, "2026-12-15 16:05:00", name="Indoor Cycling")]
    data = go(src)
    assert fake.methods() == ["get_activities_by_date"]  # no upload, no rename
    assert fake.calls[0][1] == ("2026-12-13", "2026-12-16", None)  # local dates minus and plus one day
    rec_ = load_ledger()["a"]["r1"]
    assert (rec_["status"], rec_["garmin_id"], rec_["rename"]) == ("on_garmin", 1000000001, None)
    assert set(rec_) == {"status", "start", "title", "garmin_id", "rename", "attempts", "error", "at"}
    assert (rec_["start"], rec_["at"]) == ("2026-12-14T16:00:00Z", "2026-12-16T08:00:00Z")
    matched = data["sources"][0]["matched"]
    assert ids(matched) == ["r2", "r1"]
    assert matched[0] == {"source_id": "r2", "start": "2026-12-15T16:00:00Z", "title": "T",
                          "garmin_id": 1000000002, "garmin_name": "Indoor Cycling", "garmin_type": "virtual_ride"}
    assert data["sources"][0]["remaining"] == [] and data["stopped"] is None


def test_dry_run_writes_nothing(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-14T16:00:00"), ride("r2", "2026-12-15T16:00:00")])
    fake.answers["get_activities_by_date"] = [row(1000000001, "2026-12-14 16:00:00")]
    (tmp_dir() / "a-old.fit").write_bytes(FIT)  # a killed run's file: only a real run empties tmp/
    entry = go(src, dry_run=True)["sources"][0]
    assert ids(entry["matched"]) == ["r1"] and ids(entry["planned"]) == ["r2"]
    assert load_ledger() == {} and load_settings()["a"]["last_run"] is None
    assert (tmp_dir() / "a-old.fit").read_bytes() == FIT
    assert not any(c[0] == "download" for c in src.calls) and "upload_activity" not in fake.methods()


def test_dry_run_counts_no_lost_upload(fake, invalidated):
    enable("a", "2026-12-01")
    seed("a", {"lost": rec("uploaded", "2026-12-14T16:00:00", rename="pending", at=NOW - timedelta(days=2)),
               "found": rec("uploaded", "2026-12-15T16:00:00", rename="pending")})
    before = load_ledger()
    fake.answers["get_activities_by_date"] = [row(1000000001, "2026-12-15 16:00:00")]
    src = FakeSource("a", [ride("lost", "2026-12-14T16:00:00"), ride("found", "2026-12-15T16:00:00")])
    entry = go(src, dry_run=True)["sources"][0]
    assert entry["failed"] == [] and entry["planned"] == []  # a real run fails `lost`, and uploads it later
    assert load_ledger() == before and invalidated == []


def test_pending_upload_found_later_or_failed_after_a_day(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("p1", "2026-12-15T16:00:00"), ride("p2", "2026-12-14T16:00:00"),
                           ride("p3", "2026-12-13T16:00:00")])
    seed("a", {"p1": rec("uploaded", "2026-12-15T16:00:00", rename="pending"),
               "p2": rec("uploaded", "2026-12-14T16:00:00", rename="pending", at=NOW - timedelta(days=2)),
               "p3": rec("uploaded", "2026-12-13T16:00:00", rename="pending")})
    fake.answers["get_activities_by_date"] = [row(1000000001, "2026-12-15 16:00:00")]
    data = go(src)
    led = load_ledger()["a"]
    assert led["p1"]["garmin_id"] == 1000000001 and led["p1"]["rename"] in ("pending", "done")  # Task 4 sends it
    assert led["p2"]["status"] == "failed" and led["p2"]["attempts"] == 1  # uploaded by a later run, not this one
    assert led["p3"]["status"] == "uploaded" and led["p3"]["garmin_id"] is None
    entry = data["sources"][0]
    assert [(f["source_id"], f["new"]) for f in entry["failed"]] == [("p2", True)]
    assert entry["matched"] == entry["remaining"] == []


def test_a_pending_upload_found_drops_the_cached_lists(fake, invalidated):
    # untitled, so no rename follows: the lookup alone tells that the cached lists may lack the ride
    enable("a", "2026-12-01")
    seed("a", {"p": rec("uploaded", "2026-12-15T16:00:00", title=None)})
    fake.answers["get_activities_by_date"] = [row(1000000001, "2026-12-15 16:00:00")]
    go(FakeSource("a", [ride("p", "2026-12-15T16:00:00", title=None)]))
    assert fake.methods() == ["get_activities_by_date"] and set(INVALIDATE) <= set(invalidated)
    assert (load_ledger()["a"]["p"]["garmin_id"], load_ledger()["a"]["p"]["rename"]) == (1000000001, None)
    invalidated.clear()
    go(FakeSource("a", [ride("p", "2026-12-15T16:00:00", title=None)]))  # nothing found, nothing sent
    assert invalidated == []


def test_garmin_lookup_failure_stops_the_run(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-14T16:00:00"), ride("r2", "2026-12-15T16:00:00")])
    fake.answers["get_activities_by_date"] = ApiError("rate_limited", "429", 429)
    data = go(src)
    assert data["stopped"] == "rate_limited" and ids(data["sources"][0]["remaining"]) == ["r2", "r1"]
    fake.answers["get_activities_by_date"] = ApiError("deferred", "Not sent: time budget spent")
    assert go(src)["stopped"] == "budget"
    fake.answers["get_activities_by_date"] = ApiError("auth_required", "401", 401)
    with pytest.raises(PaceError) as err:
        go(src)
    assert err.value.code == "auth_required"
    assert load_settings()["a"]["last_run"]["status"] == "ok" and load_ledger() == {}


def test_nothing_new_makes_no_garmin_call(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")])
    seed("a", {"r1": rec("on_garmin", "2026-12-15T16:00:00", garmin_id=1000000001)})
    go(src)
    assert fake.calls == []


# --- files and Garmin's upload answer -------------------------------------------------------------

def test_prepare_file():
    assert prepare_file(SourceFile(gzip.compress(FIT), "fit")) == FIT
    assert prepare_file(SourceFile(b"<gpx/>", "gpx")) == b"<gpx/>"
    assert prepare_file(SourceFile(gzip.compress(b"<gpx/>"), "gpx")) == b"<gpx/>"
    text: Any = "<gpx/>"  # a third-party source may hand over a str
    for bad in (SourceFile(b"not a fit file", "fit"), SourceFile(FIT, "zip"), SourceFile(FIT, "FIT"),
                SourceFile(b"\x1f\x8b" + b"not gzip at all", "fit"), SourceFile(text, "gpx")):
        with pytest.raises(BadFile):
            prepare_file(bad)


def test_prepare_file_stops_at_the_size_cap(monkeypatch):
    monkeypatch.setattr("pace.sync.run.MAX_FILE_BYTES", len(FIT) + 10)
    assert prepare_file(SourceFile(gzip.compress(FIT + bytes(10)), "fit")) == FIT + bytes(10)
    for data in (gzip.compress(FIT + bytes(11)), FIT + bytes(11)):
        with pytest.raises(BadFile):
            prepare_file(SourceFile(data, "fit"))


def test_parse_upload():
    ok = {"detailedImportResult": {"successes": [{"internalId": 1000000001}], "failures": []}}
    dup = {"detailedImportResult": {"successes": [], "failures": [
        {"internalId": 1000000003, "messages": [{"code": 202, "content": "Duplicate Activity."}]}]}}
    bad = {"detailedImportResult": {"successes": [], "failures": [
        {"messages": [{"code": 400, "content": "File contains no data."}]}]}}
    assert parse_upload(Resp(201, ok)) == ("uploaded", 1000000001, None)
    assert parse_upload(Resp(202, {"detailedImportResult": {"successes": [], "failures": []}})) == ("pending", None, None)
    assert parse_upload(Resp(202, dup)) == ("duplicate", 1000000003, None)
    assert parse_upload(Resp(202, bad)) == ("refused", None, "File contains no data.")
    assert parse_upload(Resp(202, ValueError("no json"))) == ("pending", None, None)
    for body in ({}, {"detailedImportResult": None}, ["x"], None):  # no import result: Garmin is still on it
        assert parse_upload(Resp(202, body)) == ("pending", None, None)
    nameless = {"detailedImportResult": {"successes": [], "failures": [
        {"messages": [{"content": "Duplicate Activity."}]}]}}
    assert parse_upload(Resp(202, nameless)) == ("duplicate", None, None)
    two = {"detailedImportResult": {"successes": [], "failures": [{"messages": [{"content": "A."}, {"content": "B."}]}]}}
    assert parse_upload(Resp(202, two)) == ("refused", None, "A.; B.")


# --- uploads --------------------------------------------------------------------------------------

def test_upload_then_rename_at_once(fake, invalidated):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00", title="MyWhoosh - Zone 2")],
                     files={"r1": SourceFile(gzip.compress(FIT), "fit")})
    sent: list[bytes] = []
    fake.answers["upload_activity"] = lambda path: (sent.append(Path(path).read_bytes()), Resp(201, UPLOADED))[1]
    data = go(src)
    assert fake.methods() == ["get_activities_by_date", "upload_activity", "set_activity_name"]
    assert fake.calls[2][1] == (1000000001, "MyWhoosh - Zone 2")
    assert sent == [FIT]  # gunzipped, otherwise as the source made it
    rec_ = load_ledger()["a"]["r1"]
    assert (rec_["status"], rec_["garmin_id"], rec_["rename"]) == ("uploaded", 1000000001, "done")
    assert data["sources"][0]["uploaded"] == [{"source_id": "r1", "start": "2026-12-15T16:00:00Z",
                                               "title": "MyWhoosh - Zone 2", "garmin_id": 1000000001, "rename": "done"}]
    assert [p.name for p in tmp_dir().iterdir()] == [".gitignore"]
    assert set(INVALIDATE) <= set(invalidated) and "get_activity:1000000001" in invalidated


def test_untitled_ride_is_not_renamed(fake):
    enable("a", "2026-12-01")
    go(FakeSource("a", [ride("r1", "2026-12-15T16:00:00", title=None)]))
    assert "set_activity_name" not in fake.methods() and load_ledger()["a"]["r1"]["rename"] is None


def test_newest_first_across_sources(fake):
    enable("a", "2026-12-01")
    enable("b", "2026-12-01")
    a = FakeSource("a", [ride("a14", "2026-12-14T16:00:00"), ride("a16", "2026-12-16T07:00:00")])
    b = FakeSource("b", [ride("b15", "2026-12-15T16:00:00")])
    go(a, b)
    assert [Path(c[1][0]).name for c in fake.calls if c[0] == "upload_activity"] == [
        "a-a16.fit", "b-b15.fit", "a-a14.fit"]


def test_temp_name_stays_in_tmp(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("../x/y", "2026-12-15T16:00:00")])
    go(src)
    path = Path(next(c[1][0] for c in fake.calls if c[0] == "upload_activity"))
    assert path.parent == tmp_dir() and path.name == "a-___x_y.fit"
    assert load_ledger()["a"]["../x/y"]["status"] == "uploaded"


def test_long_ids_get_a_short_temp_name(fake):
    enable("a", "2026-12-01")
    long_id = "x/" * 50  # 100 characters
    go(FakeSource("a", [ride("y" * 64, "2026-12-14T16:00:00"), ride(long_id, "2026-12-15T16:00:00")]))
    safe = "x_" * 50
    assert [Path(c[1][0]).name for c in fake.calls if c[0] == "upload_activity"] == [
        f"a-{safe[:48]}-{hashlib.sha256(safe.encode()).hexdigest()[:12]}.fit", "a-" + "y" * 64 + ".fit"]


def test_temp_write_failure_stops_the_run(fake, monkeypatch):
    enable("a", "2026-12-01")
    tmp, write = tmp_dir(), Path.write_bytes

    def disk_full(path: Path, data: bytes) -> int:
        if path.parent != tmp:
            return write(path, data)
        write(path, data[:1])  # a partial file is left behind
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "write_bytes", disk_full)
    src = FakeSource("a", [ride("r1", "2026-12-14T16:00:00"), ride("r2", "2026-12-15T16:00:00")])
    data = go(src)
    entry = data["sources"][0]
    assert data["stopped"] == "internal" and ids(entry["remaining"]) == ["r2", "r1"] and entry["failed"] == []
    assert "upload_activity" not in fake.methods() and load_ledger().get("a", {}) == {}
    assert [p.name for p in tmp.iterdir()] == [".gitignore"]


def test_duplicate_is_on_garmin(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")])
    fake.answers["upload_activity"] = ApiError("rejected", "Duplicate Activity", 409)
    lookups = iter([[], [row(1000000002, "2026-12-15 16:00:00")]])
    fake.answers["get_activities_by_date"] = lambda *_: next(lookups)
    data = go(src)
    rec_ = load_ledger()["a"]["r1"]
    assert (rec_["status"], rec_["garmin_id"]) == ("on_garmin", 1000000002)
    assert "set_activity_name" not in fake.methods()
    assert fake.calls[2][1] == ("2026-12-14", "2026-12-16", None)
    entry = data["sources"][0]
    assert entry["uploaded"] == [] and [(m["source_id"], m["garmin_id"]) for m in entry["matched"]] == [
        ("r1", 1000000002)]


def test_duplicate_not_found_is_on_garmin_without_id(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-14T16:00:00"), ride("r2", "2026-12-15T16:00:00")])
    fake.answers["upload_activity"] = lambda path: (
        ApiError("rejected", "Duplicate Activity", 409) if Path(path).name == "a-r2.fit" else Resp(201, UPLOADED))
    lookups = iter([[], ApiError("network", "Server error (503)", 503)])
    fake.answers["get_activities_by_date"] = lambda *_: next(lookups)
    data = go(src)  # the lookup after the duplicate fails: the ride is on Garmin all the same, the run goes on
    led = load_ledger()["a"]
    assert (led["r2"]["status"], led["r2"]["garmin_id"]) == ("on_garmin", None)
    assert led["r1"]["status"] == "uploaded" and data["stopped"] is None


def test_duplicate_answer_with_its_id_needs_no_lookup(fake):
    enable("a", "2026-12-01")
    dup = {"detailedImportResult": {"successes": [], "failures": [
        {"internalId": 1000000003, "messages": [{"code": 202, "content": "Duplicate Activity."}]}]}}
    fake.answers["upload_activity"] = Resp(202, dup)
    go(FakeSource("a", [ride("r1", "2026-12-15T16:00:00")]))
    assert fake.methods() == ["get_activities_by_date", "upload_activity"]
    rec_ = load_ledger()["a"]["r1"]
    assert (rec_["status"], rec_["garmin_id"], rec_["rename"]) == ("on_garmin", 1000000003, None)


def test_pending_upload_resolved_in_the_same_run(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")])
    fake.answers["upload_activity"] = Resp(202, PENDING)
    lookups = iter([[], [], [row(1000000001, "2026-12-15 16:00:00")]])
    fake.answers["get_activities_by_date"] = lambda *_: next(lookups)
    recorder = Sleeper()
    data = go(src, sleep=recorder)
    assert recorder.delays == [5.0, 10.0]
    assert fake.methods() == ["get_activities_by_date", "upload_activity", "get_activities_by_date",
                              "get_activities_by_date", "set_activity_name"]
    uploaded = data["sources"][0]["uploaded"][0]
    assert (uploaded["garmin_id"], uploaded["rename"]) == (1000000001, "done")
    rec_ = load_ledger()["a"]["r1"]
    assert (rec_["garmin_id"], rec_["rename"]) == (1000000001, "done")


def test_pending_upload_left_for_a_later_run(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")])
    fake.answers["upload_activity"] = Resp(202, PENDING)
    data = go(src)  # Garmin never lists it in this run
    rec_ = load_ledger()["a"]["r1"]
    assert (rec_["status"], rec_["garmin_id"], rec_["rename"]) == ("uploaded", None, "pending")
    assert "set_activity_name" not in fake.methods() and fake.methods().count("get_activities_by_date") == 3
    assert data["sources"][0]["uploaded"][0]["garmin_id"] is None and data["stopped"] is None


def test_resolve_looks_up_only_this_runs_uploads(fake):
    enable("a", "2026-12-01")
    seed("a", {"old": rec("uploaded", "2026-12-05T16:00:00", rename="pending")})  # sent 2 h ago, not listed yet
    src = FakeSource("a", [ride("old", "2026-12-05T16:00:00"), ride("r1", "2026-12-15T16:00:00")])
    fake.answers["upload_activity"] = Resp(202, PENDING)
    go(src)
    lookups = [c[1] for c in fake.calls if c[0] == "get_activities_by_date"]
    assert lookups[0] == ("2026-12-04", "2026-12-16", None)  # step 3 covers both
    assert lookups[1:] == [("2026-12-14", "2026-12-16", None)] * 2  # the resolve step only the new upload
    led = load_ledger()["a"]
    assert (led["old"]["status"], led["old"]["garmin_id"]) == ("uploaded", None)
    assert ids(go(src, dry_run=True)["sources"][0]["planned"]) == []  # neither is uploaded again


def test_resolve_waits_only_while_time_is_left(fake):
    enable("a", "2026-12-01")
    t = [0.0]

    async def sleep(delay: float) -> None:
        t[0] += delay

    fake.answers["upload_activity"] = Resp(202, PENDING)
    go(FakeSource("a", [ride("r1", "2026-12-15T16:00:00")]), clock=lambda: t[0], sleep=sleep, max_seconds=30)
    assert t[0] == 5.0  # 25 s left after the first wait: the second (10 s) would leave under 20
    assert fake.methods() == ["get_activities_by_date", "upload_activity", "get_activities_by_date"]


def test_refusals_count_then_give_up(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")])
    fake.answers["upload_activity"] = ApiError("rejected", "Garmin rejected the request (400): bad", 400)
    for attempt in (1, 2, 3):
        failed = go(src)["sources"][0]["failed"][0]
        assert (failed["attempts"], failed["new"], failed["gave_up"]) == (attempt, True, attempt == 3)
        assert (failed["code"], failed["message"]) == ("rejected", "Garmin rejected the request (400): bad")
    assert failed == {"source_id": "r1", "start": "2026-12-15T16:00:00Z", "title": "T", "code": "rejected",
                      "message": "Garmin rejected the request (400): bad", "attempts": 3, "gave_up": True, "new": True,
                      "at": "2026-12-16T08:00:00Z"}  # when this run gave it up
    src.calls.clear()
    failed = go(src)["sources"][0]["failed"][0]
    assert (failed["new"], failed["gave_up"]) == (False, True)
    assert not any(c[0] == "download" for c in src.calls)
    go(src, from_=date(2026, 12, 1), to=date(2026, 12, 16))  # an explicit range tries again
    assert load_ledger()["a"]["r1"]["attempts"] == 4


def test_refused_upload_answer_is_counted(fake):
    enable("a", "2026-12-01")
    fake.answers["upload_activity"] = Resp(202, {"detailedImportResult": {"successes": [], "failures": [
        {"messages": [{"code": 400, "content": "File contains no data."}]}]}})
    failed = go(FakeSource("a", [ride("r1", "2026-12-15T16:00:00")]))["sources"][0]["failed"]
    assert [(f["code"], f["message"], f["attempts"]) for f in failed] == [("rejected", "File contains no data.", 1)]


def test_bad_file_is_a_refusal(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")], files={"r1": SourceFile(b"junk", "fit")})
    assert go(src)["sources"][0]["failed"][0]["code"] == "bad_file"
    assert "upload_activity" not in fake.methods()


def downloads(src: FakeSource) -> list[str]:
    return [c[1][1].source_id for c in src.calls if c[0] == "download"]


def test_a_failed_download_skips_only_that_ride(fake, monkeypatch, capsys):
    monkeypatch.setattr("pace.envelope.VERBOSE", True)
    enable("a", "2026-12-01")
    enable("b", "2026-12-01")
    secret = KeyError("https://x?X-Amz-Signature=SECRET")
    a = FakeSource("a", [ride("a2", "2026-12-15T16:00:00"), ride("a1", "2026-12-13T16:00:00")],
                   download_errors={"a2": SourceError("error", "The MyWhoosh file is not ready yet.")})
    b = FakeSource("b", [ride("b3", "2026-12-14T16:00:00"), ride("b2", "2026-12-12T16:00:00"),
                         ride("b1", "2026-12-11T16:00:00")], download_errors={"b3": secret, "b1": secret})
    data = go(a, b)
    ea, eb = data["sources"]
    # a2 goes to remaining uncounted, and a1 goes out; in b a success between two failures resets the count
    assert (ea["status"], ea["message"], ids(ea["remaining"]), ids(ea["uploaded"])) == ("ok", None, ["a2"], ["a1"])
    assert (eb["status"], eb["message"], ids(eb["remaining"]), ids(eb["uploaded"])) == ("ok", None, ["b3", "b1"],
                                                                                         ["b2"])
    assert downloads(a) == ["a2", "a1"] and downloads(b) == ["b3", "b2", "b1"]
    assert ea["failed"] == eb["failed"] == [] and set(load_ledger()["a"]) == {"a1"} and data["stopped"] is None
    assert set(load_ledger()["b"]) == {"b2"} and "SECRET" not in capsys.readouterr().err


def test_a_second_failed_download_in_a_row_stops_the_source(fake):
    for name in ("a", "b", "c", "d"):
        enable(name, "2026-12-01")
    late = SourceError("error", "The MyWhoosh file is not ready yet.")
    # newest first across sources: a3, b2 (fine), a2, c2, d2, a1, c1, d1
    a = FakeSource("a", [ride("a3", "2026-12-15T16:00:00"), ride("a2", "2026-12-13T16:00:00"),
                         ride("a1", "2026-12-10T16:00:00")],
                   download_errors={"a3": late, "a2": SourceError("error", "MyWhoosh did not answer")})
    b = FakeSource("b", [ride("b2", "2026-12-14T16:00:00")])
    c = FakeSource("c", [ride("c2", "2026-12-12T16:00:00"), ride("c1", "2026-12-09T16:00:00")],
                   download_errors={"c2": KeyError("https://x?X-Amz-Signature=SECRET"),
                                    "c1": KeyError("https://x?X-Amz-Signature=SECRET")})
    d = FakeSource("d", [ride("d2", "2026-12-11T16:00:00"), ride("d1", "2026-12-08T16:00:00")],
                   download_errors={"d2": SourceError("auth_required", "expired")})  # stops its source at once
    ea, eb, ec, ed = go(a, b, c, d)["sources"]
    assert (ea["status"], ea["message"], ids(ea["remaining"])) == ("error", "MyWhoosh did not answer",
                                                                   ["a3", "a2", "a1"])
    assert downloads(a) == ["a3", "a2"] and ea["failed"] == []  # another source's ride between keeps the row
    assert ids(eb["uploaded"]) == ["b2"] and eb["status"] == "ok"
    assert ec["status"] == "error" and "KeyError" in ec["message"] and "SECRET" not in ec["message"]
    assert ids(ec["remaining"]) == ["c2", "c1"] and downloads(c) == ["c2", "c1"]
    assert (ed["status"], ed["hint"], ids(ed["remaining"]), downloads(d)) == (
        "auth_required", login_hint("d"), ["d2", "d1"], ["d2"])
    assert set(load_ledger()) == {"b"}


@pytest.mark.parametrize("err,stopped", [(ApiError("rate_limited", "429", 429), "rate_limited"),
                                         (ApiError("network", "Connection issue: x"), "network"),
                                         (ApiError("deferred", "Not sent: time budget spent"), "budget")])
def test_garmin_trouble_stops_the_run(fake, err, stopped):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-14T16:00:00"), ride("r2", "2026-12-15T16:00:00")])
    fake.answers["upload_activity"] = err
    data = go(src)
    assert data["stopped"] == stopped and ids(data["sources"][0]["remaining"]) == ["r2", "r1"]
    assert fake.methods().count("upload_activity") == 1
    assert all(r["status"] != "failed" for r in load_ledger().get("a", {}).values())


def test_one_server_error_skips_the_ride_two_stop_the_run(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-13T16:00:00"), ride("r2", "2026-12-14T16:00:00"),
                           ride("r3", "2026-12-15T16:00:00")])
    server = ApiError("network", "Server error (503)", 503)
    fake.answers["upload_activity"] = lambda path: Resp(201, UPLOADED) if Path(path).name == "a-r2.fit" else server
    data = go(src)
    assert data["stopped"] is None and ids(data["sources"][0]["remaining"]) == ["r3", "r1"]
    assert ids(data["sources"][0]["uploaded"]) == ["r2"] and data["sources"][0]["failed"] == []
    fake.answers["upload_activity"] = server  # next run: r3 is skipped, then r1 fails too and stops the run
    data = go(src)
    assert data["stopped"] == "network" and ids(data["sources"][0]["remaining"]) == ["r3", "r1"]
    assert set(load_ledger()["a"]) == {"r2"}


def test_internal_upload_error_is_counted(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-14T16:00:00"), ride("r2", "2026-12-15T16:00:00")])
    fake.answers["upload_activity"] = ApiError("internal", "Unexpected error: bad format")
    data = go(src)  # both are tried and counted
    assert data["stopped"] is None and [f["attempts"] for f in data["sources"][0]["failed"]] == [1, 1]
    assert {f["code"] for f in data["sources"][0]["failed"]} == {"internal"}


def test_source_failure_near_the_deadline_is_the_budget(fake):
    enable("a", "2026-12-01")
    t = [0.0]
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")],
                     download_errors={"r1": SourceError("error", "MyWhoosh did not answer")},
                     on_download=lambda: t.__setitem__(0, 235.0))
    data = go(src, clock=lambda: t[0])
    assert data["stopped"] == "budget" and data["sources"][0]["status"] == "ok"
    assert ids(data["sources"][0]["remaining"]) == ["r1"] and data["sources"][0]["message"] is None


def test_too_little_time_starts_no_ride(fake):
    enable("a", "2026-12-01")
    t = [0.0]
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")], on_list=lambda: t.__setitem__(0, 225.0))
    data = go(src, clock=lambda: t[0])  # 15 s of 240 left once the list is back
    assert data["stopped"] == "budget" and not any(c[0] == "download" for c in src.calls)
    assert len(data["sources"][0]["remaining"]) == 1


def test_source_gets_the_time_left(fake):
    enable("a", "2026-12-01")
    t = [0.0]
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")], on_list=lambda: t.__setitem__(0, 30.0))
    go(src, clock=lambda: t[0], max_seconds=60)
    # timeout_s is the last argument of list and download: the time left minus 10 s
    assert [(c[0], c[1][-1]) for c in src.calls] == [("list", 50.0), ("download", 20.0)]


# --- renames --------------------------------------------------------------------------------------

def test_rename_outcomes(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")])
    fake.answers["set_activity_name"] = ApiError("rejected", "bad title", 400)
    assert go(src)["sources"][0]["uploaded"][0]["rename"] == "refused"
    assert load_ledger()["a"]["r1"]["rename"] == "refused"
    # a new ride r2 whose rename is deferred: pending, and the run stops
    src.rides.append(ride("r2", "2026-12-16T07:00:00"))
    fake.answers["set_activity_name"] = ApiError("deferred", "Not sent: time budget spent")
    assert go(src)["stopped"] == "budget" and load_ledger()["a"]["r2"]["rename"] == "pending"
    # the next run has nothing to look up or upload: it only sends the pending rename
    fake.answers["set_activity_name"] = {}
    fake.calls.clear()
    data = go(src)
    assert fake.methods() == ["set_activity_name"]
    assert load_ledger()["a"]["r2"]["rename"] == "done" and data["sources"][0]["renamed"][0]["source_id"] == "r2"
    assert load_ledger()["a"]["r1"]["rename"] == "refused"   # never retried


def test_found_pending_upload_is_renamed_in_the_same_run(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("p1", "2026-12-15T16:00:00")])
    seed("a", {"p1": rec("uploaded", "2026-12-15T16:00:00", rename="pending")})
    fake.answers["get_activities_by_date"] = [row(1000000001, "2026-12-15 16:00:00")]
    data = go(src)
    assert fake.methods() == ["get_activities_by_date", "set_activity_name"]
    assert load_ledger()["a"]["p1"]["rename"] == "done"
    assert data["sources"][0]["renamed"] == [{"source_id": "p1", "start": "2026-12-15T16:00:00Z", "title": "T",
                                              "garmin_id": 1000000001, "rename": "done"}]


def test_pending_renames_outside_the_window_are_sent(fake, invalidated):
    enable("a", "2026-12-01")
    seed("a", {"old": rec("uploaded", "2026-10-01T16:00:00", garmin_id=1000000004, rename="pending"),
               "nameless": rec("uploaded", "2026-10-02T16:00:00", garmin_id=1000000005, rename="pending", title=None),
               "lost": rec("uploaded", "2026-10-03T16:00:00", rename="pending")})
    data = go(FakeSource("a", []))
    assert [(c[0], c[1]) for c in fake.calls] == [("set_activity_name", (1000000004, "T"))]
    assert ids(data["sources"][0]["renamed"]) == ["old"] and "get_activity:1000000004" in invalidated
    seed("a", {"old": rec("uploaded", "2026-10-01T16:00:00", garmin_id=1000000004, rename="pending")})
    fake.answers["set_activity_name"] = ApiError("deferred", "Not sent: time budget spent")
    data = go(FakeSource("a", []))  # not sent: not reported, still pending
    assert data["stopped"] == "budget" and data["sources"][0]["renamed"] == []
    assert load_ledger()["a"]["old"]["rename"] == "pending"


@pytest.mark.parametrize("err", [ApiError("network", "Server error (503)", 503),
                                 ApiError("internal", "Unexpected error: x")])
def test_rename_error_keeps_going(fake, err):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-14T16:00:00"), ride("r2", "2026-12-15T16:00:00")])
    fake.answers["set_activity_name"] = err
    data = go(src)
    assert data["stopped"] is None and len(data["sources"][0]["uploaded"]) == 2
    assert {r["rename"] for r in load_ledger()["a"].values()} == {"pending"}


def test_rename_throttled_ends_the_loop(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-14T16:00:00"), ride("r2", "2026-12-15T16:00:00")])
    fake.answers["set_activity_name"] = ApiError("rate_limited", "429", 429)
    data = go(src)
    assert data["stopped"] == "rate_limited" and ids(data["sources"][0]["remaining"]) == ["r1"]
    assert fake.methods().count("upload_activity") == 1 and load_ledger()["a"]["r2"]["rename"] == "pending"


def test_auth_required_mid_run_keeps_earlier_rides(fake, invalidated):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-14T16:00:00"), ride("r2", "2026-12-15T16:00:00")])
    fake.answers["upload_activity"] = lambda path: (
        Resp(201, UPLOADED) if Path(path).name == "a-r2.fit" else ApiError("auth_required", "401", 401))
    with pytest.raises(PaceError) as err:
        go(src)
    assert err.value.code == "auth_required" and load_ledger()["a"]["r2"]["status"] == "uploaded"
    assert set(INVALIDATE) <= set(invalidated) and load_settings()["a"]["last_run"] is not None
    assert [p.name for p in tmp_dir().iterdir()] == [".gitignore"]


def test_auth_required_on_a_rename_keeps_the_upload(fake):
    enable("a", "2026-12-01")
    fake.answers["set_activity_name"] = ApiError("auth_required", "401", 401)
    with pytest.raises(PaceError):
        go(FakeSource("a", [ride("r1", "2026-12-15T16:00:00")]))
    rec_ = load_ledger()["a"]["r1"]
    assert (rec_["status"], rec_["garmin_id"], rec_["rename"]) == ("uploaded", 1000000001, "pending")


def test_tmp_is_emptied_before_a_run(fake):
    enable("a", "2026-12-01")
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")])
    tmp_dir().mkdir(parents=True, exist_ok=True)
    (tmp_dir() / "a-old.fit").write_bytes(FIT)
    go(src)
    assert [p.name for p in tmp_dir().iterdir()] == [".gitignore"]


def test_schema_help_names_every_entry_shape(fake):
    help_ = next(c["help"] for c in build_schema("sync")["commands"] if c["name"] == "sync run")
    shapes = {name: set(keys.split(", ")) for name, keys in re.findall(r"(\w+) \[\{([a-z_, ]+)\}\]", help_)}
    assert set(shapes) == {"uploaded", "matched", "renamed", "failed", "remaining", "planned"}
    entry_keys = re.search(r"Each source entry: \{source, title, status", help_)
    assert entry_keys, "the help names the entry's keys"
    enable("a", "2026-12-01")
    seed("a", {"old": rec("uploaded", "2026-10-01T16:00:00", garmin_id=1000000004, rename="pending")})
    src = FakeSource("a", [ride("m", "2026-12-13T16:00:00"), ride("u", "2026-12-14T16:00:00"),
                           ride("f", "2026-12-15T16:00:00")], files={"f": SourceFile(b"junk", "fit")})
    fake.answers["get_activities_by_date"] = [row(1000000001, "2026-12-13 16:00:00")]
    entry = go(src)["sources"][0]
    seen = {k: entry[k][0] for k in ("uploaded", "matched", "renamed", "failed")}
    src.rides.append(ride("n", "2026-12-16T07:00:00"))
    seen["planned"] = go(src, dry_run=True)["sources"][0]["planned"][0]
    fake.answers["get_activities_by_date"] = ApiError("rate_limited", "429", 429)
    seen["remaining"] = go(src)["sources"][0]["remaining"][0]
    assert {k: set(v) for k, v in seen.items()} == shapes
    for key in entry:  # every entry key is named in the help
        assert re.search(rf"\b{key}\b", help_), key


def test_last_run_recorded(fake):
    enable("a", "2026-12-01")
    go(FakeSource("a", [ride("r1", "2026-12-15T16:00:00")]))
    assert load_settings()["a"]["last_run"] == {"at": NOW.isoformat(), "status": "ok", "uploaded": 1}
