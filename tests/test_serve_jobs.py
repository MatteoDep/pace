"""pace.serve.jobs: what runs, in which order, when it runs again, and what the page is told."""

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from pace import pagerequests as pr
from pace.api import ApiError
from pace.envelope import PaceError
from pace.recipe import bundle_path
from pace.serve import jobs, pending

T0 = 1_800_000_000.0
APPLY, SYNC, EXPORT = "requests apply -", "sync run", "export"
REQ = {"id": "r1", "version": 1, "at": "2026-12-29T08:00:00.000Z", "op": "effort.set",
       "params": {"activity_id": 12345678901, "rpe": 6}}
LOGIN_HINT = "Ask the user to run `cd /athlete && pace auth login`"


def _ok(data):
    return {"ok": True, "data": data}


def _err(code, message="it failed", hint=None):
    return {"ok": False, "error": {"code": code, "http": None, "message": message, "hint": hint}}


def _result(status, code=None, rid="r1", reason=None):
    return {"id": rid, "op": "effort.set", "status": status, "code": code, "reason": reason, "did": []}


def _dataset(**over):
    return {"rows": 1, "calls": 1, "stale": False, "reason": None, "error": None, "day_errors": 0, "errors": [], **over}


def _export(**datasets):
    return _ok({"path": "bundle.json", "datasets": datasets})


def _sync(*sources, stopped=None):
    return _ok({"stopped": stopped, "sources": list(sources)})


class Harness:
    """A worker over a fake `run_pace`: `calls` is what it ran, `answers` what each command returns."""

    def __init__(self):
        self.now = T0
        self.calls = []
        self.stdins = {}
        self.timeouts = {}
        self.answers = {APPLY: _ok([_result("applied")]), SYNC: _sync(), EXPORT: _export()}
        self.during = {}  # command -> called while it runs
        self.worker = jobs.Worker(run=self.run, clock=lambda: self.now)

    def run(self, argv, stdin, timeout):
        cmd = " ".join(argv)
        self.calls.append(cmd)
        self.stdins[cmd], self.timeouts[cmd] = stdin, timeout
        if cmd in self.during:
            self.during.pop(cmd)()
        answer = self.answers[cmd]
        if callable(answer):
            answer = answer(stdin)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def drain(self):
        """Run every due job; the commands run by this call."""
        before = len(self.calls)
        for _ in range(20):
            if not self.worker.step():
                return self.calls[before:]
        raise AssertionError(f"the worker never rests: {self.calls}")

    def errors(self):
        return self.worker.status()["errors"]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr("pace.config.PACE_HOME", tmp_path)
    return tmp_path


@pytest.fixture
def w(home):
    """A harness whose last attempt was just now, so nothing is due."""
    bundle_path().parent.mkdir()
    bundle_path().write_text("{}")
    os.utime(bundle_path(), (T0, T0))
    return Harness()


def _press(rid="r1", **params):
    pending.add([{**REQ, "id": rid, "params": {**REQ["params"], **params}}], date(2026, 12, 29))


# --- order and merging ----------------------------------------------------------------------

def test_refresh_order_with_waiting_request(w):
    _press()
    assert w.worker.ask_refresh() is True
    assert w.drain() == [APPLY, SYNC, EXPORT]
    assert [r["id"] for r in json.loads(w.stdins[APPLY])] == ["r1"]
    assert w.stdins[SYNC] is None and w.stdins[EXPORT] is None
    assert w.timeouts == {APPLY: 300, SYNC: 300, EXPORT: 600}
    data = pending.load()
    assert data["waiting"] == [] and [r["status"] for r in data["outcomes"]] == ["applied"]


def test_refresh_without_waiting_skips_apply(w):
    w.worker.ask_refresh()
    assert w.drain() == [SYNC, EXPORT]


def test_press_goes_before_queued_export(w):
    w.worker.ask_refresh()
    assert w.worker.step() and w.calls == [SYNC]
    _press()
    w.worker.ask_press()
    assert w.drain() == [APPLY, EXPORT]


def test_press_refused_does_not_export(w):
    _press()
    w.answers[APPLY] = _ok([_result("refused", "not_found")])
    w.worker.ask_press()
    assert w.drain() == [APPLY]
    assert pending.load()["waiting"] == []


def test_press_already_settled_runs_nothing(w):
    w.worker.ask_press()
    assert w.drain() == []


def test_press_waiting_from_before_a_restart_goes_at_once(w):
    _press()
    w.worker.start()
    try:
        _wait_for(lambda: w.calls == [APPLY, EXPORT])
    finally:
        w.worker.stop()


def test_start_with_nothing_waiting_runs_no_command(w):
    w.worker.start()
    try:
        _wait_for(lambda: w.worker.status()["running"] is None and not w.worker._asked)
    finally:
        w.worker.stop()
    assert w.calls == []


def test_asks_during_a_job_merge_into_one_run(w):
    def asks():
        for _ in range(3):
            w.worker.ask_refresh()

    w.during[SYNC] = asks
    w.worker.ask_refresh()
    assert w.drain() == [SYNC, SYNC, EXPORT]


# --- when a refresh is due ------------------------------------------------------------------

def test_open_within_15_minutes_of_a_failed_attempt_does_nothing(w):
    w.answers[SYNC] = w.answers[EXPORT] = _err("rate_limited")
    w.now += 1000
    assert w.worker.ask_refresh(900) is True
    w.drain()
    w.now += 899
    assert w.worker.ask_refresh(900) is False
    assert w.drain() == []
    w.now += 1
    assert w.worker.ask_refresh(900) is True


def test_due_after_an_hour(w):
    w.now += 3599
    assert w.drain() == []
    w.now += 1
    assert w.drain() == [SYNC, EXPORT]
    assert w.drain() == []


def test_due_by_wall_clock_after_sleep(w):
    w.now += 5 * 3600
    assert w.drain() == [SYNC, EXPORT]


def test_clock_moved_back_is_due(w):
    w.now -= 60
    assert w.drain() == [SYNC, EXPORT]
    assert w.drain() == []


def test_open_after_the_clock_moved_back_refreshes(w):
    w.now -= 60
    assert w.worker.ask_refresh(900) is True


def test_no_bundle_is_due_at_once(home):
    w = Harness()
    assert w.worker.status() == {"running": None, "last_refresh": None, "errors": []}
    assert w.drain() == [SYNC, EXPORT]
    assert w.worker.status()["last_refresh"] == "2027-01-15T08:00:00+00:00"


def _due_after_600(w):
    w.now += 599
    assert w.drain() == []
    w.now += 1
    assert SYNC in w.drain()


def test_network_failure_retries_after_10_minutes(w):
    w.answers[SYNC] = _err("network")
    w.worker.ask_refresh()
    w.drain()
    w.answers[SYNC] = _sync()
    _due_after_600(w)
    w.now += 3599  # the retry went well: back to the hour
    assert w.drain() == []


def test_press_failed_on_the_network_retries_after_10_minutes(w):
    _press()
    w.now += 1800
    w.answers[APPLY] = _ok([_result("failed", "network")])
    w.worker.ask_press()
    assert w.drain() == [APPLY]
    assert [r["id"] for r in pending.load()["waiting"]] == ["r1"]
    _due_after_600(w)


def _waits(w, count):
    """Seconds, in steps of 60, until each of the next refreshes starts."""
    out = []
    for _ in range(count):
        start = w.now
        while SYNC not in w.drain():
            w.now += 60
        out.append(w.now - start)
    return out


def test_lasting_press_failure_makes_the_retries_rarer(w):
    _press()
    w.answers[APPLY] = _ok([_result("failed", "network")])
    w.worker.ask_refresh()
    w.drain()
    assert _waits(w, 5) == [600, 1200, 2400, 3600, 3600]
    w.answers[APPLY] = _ok([_result("applied")])
    assert _waits(w, 2) == [3600, 3600]  # the last retry went well
    w.answers[SYNC] = _err("network")
    assert _waits(w, 3) == [3600, 600, 1200]


def test_two_failing_jobs_in_one_refresh_count_once(w):
    w.answers[SYNC] = w.answers[EXPORT] = _err("network")
    w.worker.ask_refresh()
    w.drain()
    assert _waits(w, 3) == [600, 1200, 2400]


def test_refresh_of_the_page_makes_the_retries_rarer_too(w):
    w.answers[SYNC] = _err("network")
    for _ in range(2):
        w.worker.ask_refresh()
        w.drain()
    assert _waits(w, 1) == [1200]


def test_second_ask_during_a_refresh_does_not_reset_the_wait(w):
    w.answers[SYNC] = _err("network")
    w.worker.ask_refresh()
    w.drain()
    w.worker.ask_refresh()
    w.worker.ask_refresh()  # before the jobs of the first one said anything
    w.during[SYNC] = w.worker.ask_refresh
    w.drain()
    assert _waits(w, 1)[0] >= 1200


@pytest.mark.parametrize("pressed_during_the_export", [False, True])
def test_press_failing_after_a_good_refresh_is_retried_after_10_minutes(w, pressed_during_the_export):
    def press_fails():
        _press()
        w.answers[APPLY] = _ok([_result("failed", "network")])
        w.worker.ask_press()

    w.answers[SYNC] = _err("network")
    w.worker.ask_refresh()
    w.drain()
    assert _waits(w, 3) == [600, 1200, 2400]
    w.answers[SYNC] = _sync()
    if pressed_during_the_export:
        w.during[EXPORT] = press_fails
    assert _waits(w, 1) == [3600]
    if not pressed_during_the_export:
        w.now += 300
        press_fails()
        assert w.drain() == [APPLY]
    assert _waits(w, 1) == [600]


def test_press_applied_during_an_outage_does_not_reset_the_wait(w):
    w.answers[SYNC] = _err("network")
    w.worker.ask_refresh()
    w.drain()
    assert _waits(w, 1) == [600]
    _press()
    w.worker.ask_press()
    assert w.drain() == [APPLY, EXPORT]
    assert _waits(w, 2) == [1200, 2400]


def test_sync_stopped_by_the_network_retries_after_10_minutes(w):
    w.answers[SYNC] = _sync(stopped="network")
    w.worker.ask_refresh()
    w.drain()
    assert w.errors() == []
    _due_after_600(w)


def test_press_survives_an_hour_of_server_errors(w, home, monkeypatch):
    """The real `requests apply` behind the worker, Garmin answering 503 to every write."""
    down, writes = True, []

    async def garmin(name, /, *args, **kwargs):
        if name == "connectapi":
            writes.append(kwargs["json"]["activityId"])
            if down:
                return False, None, ApiError("network", "HTTP error (503)", 503)
        return True, {"activityId": 1, "summaryDTO": {}}, None

    monkeypatch.setattr("pace.config.CACHE_DB", home / "cache.db")
    monkeypatch.setattr("pace.commands._helpers.safe_call", garmin)
    monkeypatch.setattr("pace.writes.safe_call", garmin)
    monkeypatch.setattr(pr, "_now", lambda: datetime.fromtimestamp(w.now, timezone.utc))
    w.answers[APPLY] = lambda stdin: _ok(asyncio.run(
        pr.apply_requests(json.loads(stdin), dry_run=False, today=date(2027, 1, 15))))
    _press("r1", activity_id=101)
    w.worker.ask_press()
    for n in range(12):  # every 5 minutes: a new press, and each second time the retry too
        w.drain()
        w.now += 300
        _press(f"other{n}", activity_id=200 + n)
        w.worker.ask_press()
    w.drain()
    assert writes.count(101) >= 13 and len(pending.load()["waiting"]) == 13
    down = False
    w.now += 3600
    w.drain()
    data = pending.load()
    assert data["waiting"] == [] and {r["status"] for r in data["outcomes"]} == {"applied"}


@pytest.mark.parametrize("dataset", [
    _dataset(errors=[{"parent": {"id": 1}, "code": "network", "message": "no answer"}]),
    _dataset(stale=True, reason="error", error={"code": "network", "message": "no answer"}),
])
def test_foreach_network_error_retries_after_10_minutes(w, dataset):
    w.answers[EXPORT] = _export(shoes=dataset)
    w.worker.ask_refresh()
    w.drain()
    _due_after_600(w)


# --- errors ---------------------------------------------------------------------------------

def test_expired_login_keeps_requests_and_reports_the_hint(w):
    _press()
    w.answers[APPLY] = _err("auth_required", "No Garmin tokens", LOGIN_HINT)
    w.worker.ask_press()
    assert w.drain() == [APPLY]
    assert [r["id"] for r in pending.load()["waiting"]] == ["r1"]
    assert w.errors() == [{"step": "apply", "code": "auth_required", "message": "No Garmin tokens", "hint": LOGIN_HINT}]
    w.answers[APPLY] = _ok([_result("applied")])
    w.worker.ask_press()
    w.drain()
    assert w.errors() == []


NOT_ATTEMPTED = "not attempted: an earlier request for the same target failed in this run"


def test_press_that_keeps_failing_is_reported_until_a_run_without_it(w):
    for rid in ("r1", "r2", "r3", "r4"):
        _press(rid)
    w.answers[APPLY] = _ok([_result("refused", "not_found", "r1", "No such activity"),
                            _result("failed", None, "r2", NOT_ATTEMPTED),
                            _result("failed", "endpoint_unavailable", "r3", "HTTP error (403)"),
                            _result("failed", "network", "r4", "HTTP error (503)")])
    w.worker.ask_press()
    w.drain()
    [error] = w.errors()
    assert error == {"step": "apply", "code": "endpoint_unavailable", "hint": None,
                     "message": "3 changes wait and will be tried again: HTTP error (403)"}
    w.answers[APPLY] = _ok([_result("applied", rid=rid) for rid in ("r2", "r3", "r4")])
    w.worker.ask_press()
    w.drain()
    assert w.errors() == []


def test_deferred_presses_are_no_error(w):
    _press()
    w.answers[APPLY] = _ok([_result("failed", "deferred", reason="not attempted: Not sent: the budget is used up")])
    w.worker.ask_press()
    w.drain()
    assert w.errors() == []


def _stale(code, message):
    return _dataset(stale=True, reason="error", error={"code": code, "message": message})


@pytest.mark.parametrize("code, reason, export, shown", [
    # the address in the text differs for each call, the outage is the same
    ("network", "Connection issue: /a", _export(load=_stale("network", "Connection issue: /b")), ["apply"]),
    ("network", "Connection issue: /a", _err("network", "Connection issue: /b"), ["apply"]),
    ("internal", "KeyError: 'x'", _export(load=_stale("internal", "KeyError: 'x'")), ["apply"]),
    ("internal", "KeyError: 'x'", _export(load=_stale("internal", "KeyError: 'y'")), ["apply", "export"]),
    ("network", "HTTP error (503)", _export(load=_stale("rejected", "no")), ["apply", "export"]),
])
def test_same_problem_of_press_and_export_is_reported_once(w, code, reason, export, shown):
    _press()
    w.answers[APPLY], w.answers[EXPORT] = _ok([_result("failed", code, reason=reason)]), export
    w.worker.ask_refresh()
    w.drain()
    assert [e["step"] for e in w.errors()] == shown
    w.answers[APPLY] = _ok([_result("refused", "not_found")])
    w.worker.ask_press()
    w.drain()
    assert [e["step"] for e in w.errors()] == ["export"]  # still true, and now the only one to say it


def test_busy_is_not_reported(w):
    w.answers[EXPORT] = _err("internal", "bundle.json is busy")
    w.worker.ask_refresh()
    w.drain()
    assert w.errors() == []
    w.now += 3600
    assert w.drain() == [SYNC, EXPORT]


def test_source_login_needed_is_reported(w):
    def source(status, message, hint=None, title="MyWhoosh"):
        return {"name": title.lower(), "title": title, "status": status, "message": message, "hint": hint}

    w.answers[SYNC] = _sync(source("auth_required", "MyWhoosh refused the login", "pace sync login mywhoosh"),
                            source("not_logged_in", "No login stored", title="Other"),
                            source("in_use", "open elsewhere"), source("ok", None), stopped="deferred")
    w.worker.ask_refresh()
    w.drain()
    assert w.errors() == [
        {"step": "sync", "code": "auth_required", "message": "MyWhoosh refused the login", "hint": "pace sync login mywhoosh"},
        {"step": "sync", "code": "not_logged_in", "message": "Other: No login stored", "hint": None}]


def test_stale_dataset_is_reported_unless_deferred(w):
    w.answers[EXPORT] = _export(
        sleep=_dataset(stale=True, reason="error", error={"code": "rejected", "message": "no"}),
        weight=_dataset(stale=True, reason="deferred", error={"code": "deferred", "message": "later"}),
        splits=_dataset(stale=True, reason="error", error={"code": "deferred", "message": "Not run: 'runs' failed"}))
    w.worker.ask_refresh()
    w.drain()
    assert w.errors() == [{"step": "export", "code": "rejected", "message": "sleep: no", "hint": None}]


def test_damaged_pending_file_skips_only_the_apply(w):
    pending.path().write_text("{broken")
    w.worker.ask_refresh()
    assert w.drain() == [SYNC, EXPORT]
    assert [(e["step"], e["code"]) for e in w.errors()] == [("apply", "internal")]
    pending.path().unlink()  # repaired, with nothing waiting: the error goes at the next refresh
    w.worker.ask_refresh()
    assert w.drain() == [SYNC, EXPORT]
    assert w.errors() == []


def test_settle_failure_is_an_apply_error_and_still_exports(w, monkeypatch):
    def full(results, now):
        raise OSError("disk full")

    _press()
    monkeypatch.setattr(pending, "settle", full)
    w.worker.ask_press()
    assert w.drain() == [APPLY, EXPORT]
    assert [(e["step"], e["message"]) for e in w.errors()] == [("apply", "OSError: disk full")]
    assert [r["id"] for r in pending.load()["waiting"]] == ["r1"]


@pytest.mark.parametrize("answer", [RuntimeError("boom"), _ok("not a result")])
def test_job_exception_does_not_end_the_worker(w, answer):
    w.answers[SYNC] = answer
    w.worker.ask_refresh()
    assert w.drain() == [SYNC, EXPORT]
    assert [(e["step"], e["code"]) for e in w.errors()] == [("sync", "internal")]
    assert w.worker.status()["running"] is None


# --- the thread -----------------------------------------------------------------------------

def _wait_for(check, seconds=5.0):
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_asks_and_status_do_not_wait_for_a_running_job(w):
    entered, release = threading.Event(), threading.Event()

    def block():
        entered.set()
        assert release.wait(5)

    w.during[SYNC] = block
    w.worker.start()
    try:
        started = time.monotonic()
        w.worker.ask_refresh()  # wakes the sleeping thread, long before its 30 s check
        assert entered.wait(5)
        assert w.worker.status()["running"] == "sync"
        w.worker.ask_press()
        assert w.worker.ask_refresh(900) is False
        assert time.monotonic() - started < 2
        release.set()
        _wait_for(lambda: w.calls == [SYNC, EXPORT] and w.worker.status()["running"] is None)
    finally:
        release.set()
        w.worker.stop()


def _alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


#: Starts a sleeping child of its own, writes both pids, then sleeps.
FAMILY = """
import os, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
with open("pids.tmp", "w") as fh:
    fh.write(f"{os.getpid()} {child.pid}")
os.rename("pids.tmp", "pids")
time.sleep(60)
"""


@pytest.fixture
def family(tmp_path, monkeypatch):
    """`run_pace` runs FAMILY; the value gives its two pids, and what is left of them is killed."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(jobs, "PACE", [sys.executable, "-c", FAMILY])
    pids = tmp_path / "pids"
    yield lambda: [int(p) for p in pids.read_text().split()] if pids.exists() else []
    for pid in [int(p) for p in pids.read_text().split()] if pids.exists() else []:
        if _alive(pid):
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def test_stop_ends_the_running_job_and_starts_nothing_more(w, family):
    worker = jobs.Worker(clock=lambda: T0)
    worker.ask_refresh()
    worker.start()
    try:
        _wait_for(family, 30)
    finally:
        started = time.monotonic()
        worker.stop()
    assert time.monotonic() - started < 3
    _wait_for(lambda: not any(map(_alive, family())))
    worker.ask_refresh()
    assert worker.step() is False


# --- run_pace -------------------------------------------------------------------------------

def _script(monkeypatch, code):
    monkeypatch.setattr(jobs, "PACE", [sys.executable, "-c", code])


def _internal(env):
    assert env["ok"] is False and env["error"]["code"] == "internal" and env["error"]["hint"] is None
    return env["error"]["message"]


def test_run_pace_timeout_kills_the_group(family, monkeypatch):
    alive = []

    class Started(subprocess.Popen):
        """The time runs from when the grandchild does, however slow the machine."""

        def communicate(self, input=None, timeout=None):
            _wait_for(family, 30)
            alive.extend(map(_alive, family()))
            return super().communicate(input, timeout)

    monkeypatch.setattr(subprocess, "Popen", Started)
    assert "0.2 s" in _internal(jobs.run_pace(["export"], None, 0.2))
    assert alive == [True, True]
    _wait_for(lambda: not any(map(_alive, family())))


def test_run_pace_ignores_a_pace_folder_in_cwd(tmp_path, monkeypatch):
    (tmp_path / "pace").mkdir()
    (tmp_path / "pace" / "__init__.py").write_text("raise RuntimeError('the wrong pace')")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PACE_HOME", str(tmp_path / "home"))
    env = jobs.run_pace(["schema"], None, 60)
    assert env["ok"] is True and env["command"] == "schema"


def test_run_pace_passes_stdin_and_hides_the_credentials(monkeypatch):
    monkeypatch.setenv("EMAIL", "a@example.com")
    monkeypatch.setenv("PASSWORD", "x")
    _script(monkeypatch, "import json, os, sys; print('a warning'); print(json.dumps({'ok': True, 'data': "
                         "[sys.argv[1:], sys.stdin.read(), 'EMAIL' in os.environ, 'PASSWORD' in os.environ]}))")
    assert jobs.run_pace(["a", "-"], "[1]", 30)["data"] == [["a", "-"], "[1]", False, False]
    assert jobs.run_pace(["a"], None, 30)["data"][1] == ""


@pytest.mark.parametrize("code", ["raise SystemExit(7)", "print('hello')", "print('[1]')", "print('{\"ok\": false}')",
                                  "import sys; sys.stdout.buffer.write(b'\\xff\\n')"])
def test_run_pace_without_an_envelope_is_internal(monkeypatch, code):
    _script(monkeypatch, code)
    assert "pace export" in _internal(jobs.run_pace(["export"], None, 30))


def test_run_pace_that_cannot_start_is_internal(monkeypatch, tmp_path):
    monkeypatch.setattr(jobs, "PACE", [str(tmp_path / "no-python")])
    assert "FileNotFoundError" in _internal(jobs.run_pace(["export"], None, 30))


def test_run_pace_returns_the_error_envelope_of_a_failed_command(monkeypatch):
    err = _err("auth_required", "No Garmin tokens", LOGIN_HINT)
    _script(monkeypatch, f"import json; print(json.dumps({err!r})); raise SystemExit(3)")
    assert jobs.run_pace(["export"], None, 30) == err


def test_busy_settle_is_retried_not_reported(w, monkeypatch):
    def busy(results, now):
        raise PaceError("internal", "requests-pending.json is busy")

    _press()
    with monkeypatch.context() as m:
        m.setattr(pending, "settle", busy)
        w.worker.ask_press()
        assert w.drain() == [APPLY, EXPORT]
    assert w.errors() == []
    w.now += 3600
    assert w.drain() == [APPLY, SYNC, EXPORT]
    assert pending.load()["waiting"] == []
