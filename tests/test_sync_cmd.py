"""`pace sync` commands: envelope shapes, argument handling, human-only login."""

import json
from datetime import UTC, date, datetime, timedelta

import pytest
from typer.testing import CliRunner

from pace.cli import app
from pace.commands.schema import build_schema
from pace.sync.source import STATUSES, Listing, LoginStore, SessionInfo, SourceError
from pace.sync.state import load_ledger, save_ledger, update_settings

runner = CliRunner()


class FakeSource:
    def __init__(self, name, session=SessionInfo(True, True, None), login_error=None, login_raises=None):
        self.name = name
        self.title = name.upper()
        self._session = session
        self.login_error = login_error
        self.login_raises = login_raises
        self.logins = []

    def login(self, store, remember):
        self.logins.append(remember)
        if self.login_raises:
            raise self.login_raises
        if self.login_error:
            raise self.login_error

    def session(self, store):
        if isinstance(self._session, Exception):
            raise self._session
        return self._session

    def list(self, store, start, end, timeout_s):
        return Listing([])

    def download(self, store, activity, timeout_s):
        raise AssertionError

    def logout(self, store):
        return [f for f in ("session.json", "password.json") if store.delete(f)]


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setattr("pace.config.PACE_HOME", tmp_path)
    monkeypatch.setattr("pace.config.CACHE_DB", tmp_path / "cache.db")
    monkeypatch.setattr("pace.auth.auth_status", lambda: {"authenticated": True})
    monkeypatch.setattr("pace.sync.registry.available", lambda: {"fake": FakeSource("fake")})
    monkeypatch.setattr("pace.commands.sync.registry.available", lambda: {"fake": FakeSource("fake")})


def invoke(*args) -> dict:
    res = runner.invoke(app, list(args))
    assert res.exit_code == 0, res.output
    assert res.stdout.count("\n") == 1, res.stdout
    return json.loads(res.stdout)


def test_enable_disable_sources_logout():
    doc = invoke("sync", "enable", "fake", "--since", "2026-12-01")
    assert doc["data"] == {"source": "fake", "enabled": True, "since": "2026-12-01", "logged_in": True, "hint": None}
    assert invoke("sync", "enable", "fake")["data"]["since"] == "2026-12-01"  # kept
    assert invoke("sync", "disable", "fake")["data"] == {"source": "fake", "enabled": False}
    row = invoke("sync", "sources")["data"][0]
    assert {"name", "title", "builtin", "enabled", "since", "logged_in", "remembered", "expires_at",
            "last_run", "gave_up"} <= set(row)
    LoginStore("fake").write("device.json", {"device_id": "d"})
    LoginStore("fake").write("session.json", {})
    assert invoke("sync", "logout", "fake")["data"]["removed"] == ["session.json"]
    assert LoginStore("fake").read("device.json") == {"device_id": "d"}


def test_unknown_source_is_bad_args():
    res = runner.invoke(app, ["sync", "enable", "nope"])
    assert res.exit_code == 2 and json.loads(res.stdout)["error"]["code"] == "bad_args"


def test_run_passes_its_arguments(monkeypatch):
    seen = {}

    async def fake_run(args, sources, *, now, clock=None):
        seen["args"] = args
        return {"stopped": None, "sources": []}

    monkeypatch.setattr("pace.commands.sync.run_sync", fake_run)
    invoke("sync", "run", "--from", "2026-12-10", "--to", "2026-12-01", "--max-seconds", "60", "--dry-run")
    a = seen["args"]
    assert (a.from_, a.to, a.max_seconds, a.max_calls, a.dry_run) == (date(2026, 12, 1), date(2026, 12, 10), 60, 30, True)


def test_login_is_plain_text_and_not_in_schema():
    res = runner.invoke(app, ["sync", "login", "nope"])
    assert res.exit_code == 2 and not res.stdout.startswith("{")
    names = {c["name"] for c in build_schema("sync")["commands"]}
    assert names == {"sync sources", "sync enable", "sync disable", "sync logout", "sync run"}


def test_enable_before_login_carries_the_hint(monkeypatch):
    monkeypatch.setattr("pace.commands.sync.registry.available",
                        lambda: {"fake": FakeSource("fake", SessionInfo(False, False, None))})
    data = invoke("sync", "enable", "fake")["data"]
    assert data["logged_in"] is False and data["hint"].endswith("pace sync login fake --remember")
    assert date.fromisoformat(data["since"]) == date.today() - timedelta(days=14)


def test_sources_rows(monkeypatch):
    expires = datetime(2026, 12, 20, tzinfo=UTC)
    monkeypatch.setattr("pace.commands.sync.registry.available", lambda: {
        "fake": FakeSource("fake", SessionInfo(True, True, expires)), "bad": FakeSource("bad", RuntimeError("x"))})
    update_settings(lambda s: s.update({"fake": {"enabled": True, "since": "2026-12-01",
                                                  "last_run": {"at": "t", "status": "ok", "uploaded": 1}}}))
    failed = {"status": "failed", "attempts": 3, "start": "s", "title": "T", "garmin_id": None, "rename": None,
              "at": "t", "error": {"code": "rejected", "message": "m"}}
    save_ledger({"fake": {"r1": failed, "r2": {**failed, "attempts": 1}, "r3": {**failed, "status": "uploaded"}}})
    rows = {r["name"]: r for r in invoke("sync", "sources")["data"]}
    assert rows["fake"]["expires_at"] == expires.isoformat() and rows["fake"]["last_run"]["uploaded"] == 1
    assert rows["fake"]["gave_up"] == [{"source_id": "r1", "start": "s", "title": "T", "code": "rejected",
                                        "message": "m", "at": "t"}]
    help_ = {c["name"]: c["help"] for c in build_schema("sync")["commands"]}["sync sources"]
    assert "each {" + ", ".join(rows["fake"]["gave_up"][0]) + "}" in help_
    assert rows["bad"] | {} == {"name": "bad", "title": "BAD", "builtin": False, "enabled": False, "since": None,
                                "logged_in": False, "remembered": False, "expires_at": None, "last_run": None,
                                "gave_up": []}
    assert load_ledger()["fake"]["r1"] == failed


def test_sources_skips_ledger_records_it_cannot_read(monkeypatch):
    monkeypatch.setattr("pace.commands.sync.registry.available",
                        lambda: {"fake": FakeSource("fake"), "other": FakeSource("other")})
    failed = {"status": "failed", "attempts": 3, "start": "s", "title": "T", "at": "t",
              "error": {"code": "rejected", "message": "m"}}
    save_ledger({"fake": {"r1": failed, "r2": "junk", "r3": None, "r4": ["x"], "r5": {**failed, "error": "oops"},
                          "r6": {**failed, "attempts": "3"}, "r7": {**failed, "attempts": True}},
                 "other": ["not", "a", "map"]})
    rows = {r["name"]: r for r in invoke("sync", "sources")["data"]}  # a hand-edited ledger is no internal error
    assert [(g["source_id"], g["code"], g["message"]) for g in rows["fake"]["gave_up"]] == [
        ("r1", "rejected", "m"), ("r5", None, None)]
    assert rows["other"]["gave_up"] == []


def test_login_outcomes(monkeypatch):
    src = FakeSource("fake", login_error=SourceError("error", "Bad password.", "try again"))
    monkeypatch.setattr("pace.commands.sync.registry.available", lambda: {"fake": src})
    res = runner.invoke(app, ["sync", "login", "fake", "--remember"])
    assert res.exit_code == 1 and "Bad password." in res.stderr and "try again" in res.stderr
    assert src.logins == [True]
    for exc, code in ((KeyboardInterrupt(), 130), (EOFError(), 1)):
        src.login_error, src.login_raises = None, exc
        res = runner.invoke(app, ["sync", "login", "fake"])
        assert res.exit_code == code and "Login cancelled." in res.stderr
    src.login_raises = None
    assert runner.invoke(app, ["sync", "login", "fake"]).exit_code == 0


def test_schema_sync_block():
    data = build_schema(None)
    assert data["sync"] == {"dir": "$PACE_HOME/sync", "statuses": list(STATUSES),
                            "max_attempts": 3, "since_days_default": 14, "lookback_days": 30, "max_calls": 30,
                            "max_seconds": 240, "entry_point": "pace.sources", "builtin": ["mywhoosh"]}
    assert "sync" in data["groups"]
    entry = {c["name"]: c for c in data["commands"]}["sync run"]
    assert entry["write"] is True
    assert entry["flags"] == ["--source", "--from", "--to", "--max-calls", "--max-seconds", "--dry-run"]
    assert runner.invoke(app, ["schema", "sync"]).exit_code == 0
