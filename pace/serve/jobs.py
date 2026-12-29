"""The one worker of `pace serve`: applies the saved presses, syncs rides, exports the dashboard's data.

Each job is a `pace` subprocess, one at a time: `pace export` redirects the whole process's stdout, and a
new process picks up code changes. Presses go first, so one waits for at most the command that is running.
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any

from pace.envelope import PaceError
from pace.pagerequests import cut_reason
from pace.recipe import bundle_path
from pace.serve import pending

#: The steps, in the order they are served.
STEPS = ("apply", "sync", "export")
JOB_TIMEOUT_S = 300
EXPORT_TIMEOUT_S = 600
REFRESH_S = 3600
#: The next refresh after a job that could not reach Garmin: a computer that just woke has no network yet.
#: It doubles, up to REFRESH_S, with each refresh in a row that fails so: one press Garmin keeps failing must not
#: spend the day's calls.
RETRY_S = 600
#: Longest wait between two looks at the wall clock; the clock behind the wait stops while the computer sleeps.
CHECK_S = 30
STOP_S = 5
#: Source states of `sync run` the athlete can do something about.
SOURCE_ERRORS = ("auth_required", "not_logged_in", "error")
#: Failures of Garmin or the way to it: two steps that meet one have the same problem, though the texts differ.
OUTAGE_CODES = ("network", "rate_limited")
#: -P: a folder named `pace` in the athlete folder must not be imported.
PACE = [sys.executable, "-P", "-m", "pace"]

#: Thread id -> the subprocess it waits for, so that `Worker.stop` can end it.
_processes: dict[int, subprocess.Popen] = {}


# --- one command ----------------------------------------------------------------------------

def _kill(proc: subprocess.Popen) -> None:
    """End the command and everything it started; it leads its own process group."""
    if proc.returncode is None:  # not reaped yet, so its id is still its own
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)


def _internal(message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": "internal", "message": message, "hint": None}}


def _envelope(out: str) -> dict[str, Any] | None:
    """The envelope on the last line of `out`, or None."""
    lines = out.strip().splitlines()
    try:
        doc = json.loads(lines[-1]) if lines else None
    except (ValueError, RecursionError):
        return None
    if not isinstance(doc, dict):
        return None
    err = doc.get("error")
    failed = (doc.get("ok") is False and isinstance(err, dict) and isinstance(err.get("code"), str)
              and isinstance(err.get("message"), str))
    return doc if doc.get("ok") is True or failed else None


def run_pace(argv: list[str], stdin: str | None, timeout: float) -> dict[str, Any]:
    """Run `pace <argv>` and return its envelope; anything else it does is an `internal` error envelope.

    It runs in this process's directory and environment, where it finds the same data directory and login.
    Its stderr goes to this process's."""
    name = " ".join(["pace", *argv])
    env = {k: v for k, v in os.environ.items() if k not in ("EMAIL", "PASSWORD")}
    thread = threading.get_ident()
    try:
        with subprocess.Popen([*PACE, *argv], stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
                              stdout=subprocess.PIPE, env=env, encoding="utf-8", errors="replace",
                              start_new_session=True) as proc:
            _processes[thread] = proc
            try:
                out, _ = proc.communicate(stdin, timeout=timeout)
            except BaseException:
                _kill(proc)
                raise
            finally:
                del _processes[thread]
    except subprocess.TimeoutExpired:
        return _internal(f"{name} did not finish in {timeout:g} s and was stopped.")
    except Exception as exc:  # noqa: BLE001 -- the caller always gets an envelope
        return _internal(f"{name} could not run: {type(exc).__name__}: {exc}")
    return _envelope(out) or _internal(f"{name} gave no result (exit code {proc.returncode}); see the server's log.")


# --- the worker -----------------------------------------------------------------------------

def _something_waits() -> bool:
    """Whether the apply step has work; a file it cannot read counts, so that the step reports it."""
    try:
        return bool(pending.load()["waiting"])
    except Exception:  # noqa: BLE001
        return True


def _last_export() -> float | None:
    try:
        return bundle_path().stat().st_mtime
    except OSError:
        return None


def _is_busy(err: dict[str, Any]) -> bool:
    """Another pace process holds the file: nothing to tell the athlete, the next refresh tries again."""
    return err["code"] == "internal" and "busy" in err["message"]


def _same_problem(export: dict[str, Any], press: dict[str, Any]) -> bool:
    return export["code"] == press["code"] and (export["code"] in OUTAGE_CODES
                                                or export.get("cause") == press["cause"])


class Worker:
    """Runs the asked jobs in one thread, and a refresh every hour. The lock is never held during a job, so
    `status` and the `ask_*` methods answer at once."""

    def __init__(self, run: Callable[[list[str], str | None, float], dict[str, Any]] = run_pace,
                 clock: Callable[[], float] = time.time) -> None:
        self._run = run
        self._clock = clock
        self._changed = threading.Condition()  # guards everything below
        self._asked: set[str] = set()
        self._running: str | None = None
        self._errors: dict[str, list[dict[str, Any]]] = {}
        self._attempt = _last_export()  # when the last refresh was asked for
        self._retry_at: float | None = None  # set by a network failure since the last refresh
        self._retry_wait = RETRY_S
        self._stopping = False
        self._thread = threading.Thread(target=self._loop, name="pace-serve-worker", daemon=True)

    def start(self) -> None:
        self._ask("apply")  # presses left from before a restart do not wait for the next refresh
        self._thread.start()

    def stop(self) -> None:
        """End the running job and start no other; returns within STOP_S."""
        with self._changed:
            self._stopping = True
            self._changed.notify_all()
        deadline = time.monotonic() + STOP_S
        while self._thread.is_alive() and time.monotonic() < deadline:
            # again on each turn: the job may be about to start its command
            if (proc := _processes.get(self._thread.ident or 0)) is not None:
                _kill(proc)
            self._thread.join(0.05)

    def ask_press(self) -> None:
        """Apply the waiting requests as soon as the running job ends."""
        self._ask("apply")

    def ask_refresh(self, if_older_than_s: int | None = None) -> bool:
        """Ask for a refresh; with `if_older_than_s`, only when the last attempt is at least that old."""
        waits = _something_waits()
        with self._changed:
            now = self._clock()
            if (if_older_than_s is not None and self._attempt is not None
                    and 0 <= now - self._attempt < if_older_than_s):
                return False
            if self._retry_at is not None:
                self._retry_wait = min(2 * self._retry_wait, REFRESH_S)
            self._attempt, self._retry_at = now, None
            # an old apply error with nothing waiting: the step runs no command and clears it
            self._ask("sync", "export", *(["apply"] if waits or self._errors.get("apply") else []))
        return True

    def status(self) -> dict[str, Any]:
        """What the page shows. `last_refresh` is when the last refresh was asked for, successful or not (after
        a restart, the time of the bundle file); it is not the age of the data."""
        with self._changed:
            press = next((e for e in self._errors.get("apply", []) if "cause" in e), None)
            errors = [(step, e) for step in STEPS for e in self._errors.get(step, [])
                      if not (press and step == "export" and _same_problem(e, press))]
            last = None if self._attempt is None else self._time(self._attempt).isoformat(timespec="seconds")
            return {"running": self._running, "last_refresh": last,
                    "errors": [{"step": step, **{k: e[k] for k in ("code", "message", "hint")}} for step, e in errors]}

    def step(self) -> bool:
        """Run one job; False when nothing is due."""
        if self._due():
            self.ask_refresh()
        with self._changed:
            name = next((s for s in STEPS if s in self._asked), None)
            if name is None or self._stopping:
                return False
            self._asked.remove(name)  # before the job starts: an ask from now on is one more run
            self._running = name
        ok = False
        try:
            errors = {"apply": self._apply, "sync": self._sync, "export": self._export}[name]()
            ok = True
        except PaceError as err:
            errors = [{"code": err.code, "message": err.message, "hint": err.hint}]
            if err.code == "network":
                self._retry_soon()
        except Exception as exc:  # noqa: BLE001 -- one broken job must not end the thread
            errors = [{"code": "internal", "message": f"{type(exc).__name__}: {exc}", "hint": None}]
        errors = [e for e in errors if not _is_busy(e)]
        with self._changed:
            self._running = None
            if ok or errors:
                self._errors[name] = errors
            # no refresh is under way (a press may be queued) and the last one met no network failure
            if self._retry_at is None and not self._asked - {"apply"}:
                self._retry_wait = RETRY_S
        return True

    # the thread and its flags

    def _loop(self) -> None:
        while True:
            ran = self.step()
            with self._changed:
                if self._stopping:
                    return
                if not ran and not self._asked:
                    self._changed.wait(CHECK_S)

    def _ask(self, *steps: str) -> None:
        with self._changed:
            self._asked.update(steps)
            self._changed.notify_all()

    def _due(self) -> bool:
        with self._changed:
            now = self._clock()
            if self._attempt is None or now < self._attempt:  # the clock was set back
                return True
            return now >= self._attempt + REFRESH_S or (self._retry_at is not None and now >= self._retry_at)

    def _retry_soon(self) -> None:
        with self._changed:
            self._retry_at = self._clock() + self._retry_wait

    @staticmethod
    def _time(at: float) -> datetime:
        return datetime.fromtimestamp(at, timezone.utc)

    # the jobs: each returns the errors to show after a run that went through, and raises when it did not;
    # `cause` is an error's text as Garmin's client gave it, for `_same_problem`

    def _pace(self, argv: list[str], stdin: str | None = None, timeout: float = JOB_TIMEOUT_S) -> Any:
        """The command's data; its error as PaceError, with the hint it gave."""
        env = self._run(argv, stdin, timeout)
        if env["ok"]:
            return env["data"]
        err = PaceError(env["error"]["code"], env["error"]["message"])
        err.hint = env["error"].get("hint")  # not the default one of this process
        raise err

    def _apply(self) -> list[dict[str, Any]]:
        waiting = pending.load()["waiting"]
        if not waiting:
            return []
        results = self._pace(["requests", "apply", "-"], json.dumps(waiting))
        if any(r["status"] == "applied" for r in results):
            self._ask("export")
        if any(r["status"] == "failed" and r["code"] == "network" for r in results):
            self._retry_soon()
        # when this fails the requests wait on, and the next run answers "already applied"
        pending.settle(results, self._time(self._clock()))
        failed = [r for r in results if r["status"] == "failed"]
        # without a code: not attempted, because of another one here
        first = next((r for r in failed if r["code"] not in (None, "deferred")), None)
        if first is None:
            return []
        wait = "1 change waits" if len(failed) == 1 else f"{len(failed)} changes wait"
        return [{"code": first["code"], "message": f"{wait} and will be tried again: {first['reason']}", "hint": None,
                 "cause": first["reason"]}]

    def _sync(self) -> list[dict[str, Any]]:
        result, errors = self._pace(["sync", "run"]), []
        if result["stopped"] == "network":
            self._retry_soon()
        for source in result["sources"]:
            if source["status"] in SOURCE_ERRORS:
                title, message = source["title"], source["message"] or source["status"]
                errors.append({"code": source["status"], "hint": source["hint"],
                               "message": message if title in message else f"{title}: {message}"})
        return errors

    def _export(self) -> list[dict[str, Any]]:
        errors = []
        for name, ds in self._pace(["export"], timeout=EXPORT_TIMEOUT_S)["datasets"].items():
            failure = ds["error"]
            if any(e["code"] == "network" for e in [*ds["errors"], *([failure] if failure else [])]):
                self._retry_soon()
            # deferred with reason "error": a foreach dataset whose parent was deferred
            if ds["stale"] and ds["reason"] == "error" and failure["code"] != "deferred":
                errors.append({"code": failure["code"], "message": f"{name}: {failure['message']}", "hint": None,
                               "cause": cut_reason(failure["message"])})
        return errors
