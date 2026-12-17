"""`pace sync run` core: sources, window, ledger, the Garmin lookup and matching, the budget and the lock."""

import asyncio
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pace.api import ApiError
from pace.envelope import PaceError
from pace.sync import state
from pace.sync.run import RunArgs, run_sync
from pace.sync.source import Listing, SessionInfo, SourceActivity, SourceError, SourceFile, login_hint
from pace.sync.state import load_ledger, load_settings, run_lock, save_ledger, tmp_dir, update_settings

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=ZoneInfo("Europe/Rome"))
FIT = bytes(8) + b".FIT" + bytes(4)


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
                 files: dict[str, SourceFile] | None = None, on_list: Any = None, skipped: int = 0) -> None:
        self.name = name
        self.title = name.upper()
        self.rides = list(rides)
        self._session = session
        self.list_error = list_error
        self.download_errors = download_errors or {}
        self.files = files or {}
        self.on_list = on_list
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
        if activity.source_id in self.download_errors:
            raise self.download_errors[activity.source_id]
        return self.files.get(activity.source_id, SourceFile(FIT, "fit"))

    def logout(self, store) -> list[str]:
        return []


class Fake:
    """Garmin safe_call stand-in: answers per method (a value, an ApiError, or a callable of the call's args)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.answers: dict[str, Any] = {"get_activities_by_date": []}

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
    assert [(f["source_id"], f["attempts"], f["gave_up"], f["new"], f["code"]) for f in entry["failed"]] == [
        ("f1", 1, False, False, "rejected"), ("f3", 3, True, False, "rejected")]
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
