import json
import shlex
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pace import config
from pace.cli import app
from pace.envelope import PaceError
from pace.initfolder import init_folder

runner = CliRunner()


def _folder(tmp_path):
    ath = tmp_path / "ath"
    init_folder(ath, False, cwd=tmp_path, home=tmp_path / "h", env={})
    return ath


def test_auth_status_reports_folder_and_skill_freshness(tmp_path, monkeypatch):
    ath = _folder(tmp_path)
    monkeypatch.setattr(config, "FOLDER", ath)
    monkeypatch.setattr(config, "PACE_HOME", ath / ".pace")
    monkeypatch.setattr(config, "TOKEN_STORE", ath / ".pace" / "garmin")
    data = json.loads(runner.invoke(app, ["auth", "status"]).output)["data"]
    assert data["folder"] == str(ath)
    assert data["pace_home"] == str(ath / ".pace")
    assert data["skills_current"] is True
    managed = next((ath / ".claude" / "skills").rglob("SKILL.md"))
    managed.write_text(managed.read_text() + "\nlocal edit\n")
    data = json.loads(runner.invoke(app, ["auth", "status"]).output)["data"]
    assert data["skills_current"] is False
    monkeypatch.setattr(config, "FOLDER", None)
    data = json.loads(runner.invoke(app, ["auth", "status"]).output)["data"]
    assert data["folder"] is None
    assert data["skills_current"] is None


@pytest.mark.parametrize("case", ["folder_own_store", "folder_store_given_relative", "folder_env_elsewhere",
                                  "folder_env_relative", "no_folder", "no_folder_env"])
def test_login_command_logs_in_where_pace_reads_the_tokens(monkeypatch, tmp_path, case):
    """The hint and `auth status` give one command; with GARMINTOKENS winning, a `cd` would log in elsewhere."""
    ath = tmp_path / "my ath"
    own, elsewhere = ath / ".pace" / "garmin", tmp_path / "tok ens"
    monkeypatch.chdir(tmp_path)
    folder, env, store = {
        "folder_own_store": (ath, None, own),
        "folder_store_given_relative": (ath, "my ath/.pace/garmin", "my ath/.pace/garmin"),
        "folder_env_elsewhere": (ath, str(elsewhere), elsewhere),
        "folder_env_relative": (ath, "tok ens", "tok ens"),
        "no_folder": (None, None, tmp_path / ".garminconnect"),
        "no_folder_env": (None, str(elsewhere), elsewhere),
    }[case]
    monkeypatch.setattr(config, "FOLDER", folder)
    monkeypatch.setattr(config, "TOKEN_STORE", Path(store))  # as config resolves it: a relative value stays relative
    if env is None:
        monkeypatch.delenv("GARMINTOKENS", raising=False)
    else:
        monkeypatch.setenv("GARMINTOKENS", env)
    expected = {
        "folder_own_store": f"cd {shlex.quote(str(ath))} && pace auth login",
        "folder_store_given_relative": f"cd {shlex.quote(str(ath))} && pace auth login",
        "folder_env_elsewhere": f"GARMINTOKENS={shlex.quote(str(elsewhere))} pace auth login",
        "folder_env_relative": f"GARMINTOKENS={shlex.quote(str(elsewhere))} pace auth login",
        "no_folder": "pace auth login",
        "no_folder_env": f"GARMINTOKENS={shlex.quote(str(elsewhere))} pace auth login",
    }[case]
    assert PaceError("auth_required", "x").hint == (f"Ask the user to run `{expected}` in their own terminal "
                                                    "(interactive MFA). Do not run it yourself.")
    assert PaceError("auth_required", "x", hint="given").hint == "given"
    monkeypatch.setattr(config, "PACE_HOME", tmp_path / "data")
    assert json.loads(runner.invoke(app, ["auth", "status"]).output)["data"]["login_command"] == expected


def test_auth_required_hint_names_the_folder(monkeypatch, tmp_path):
    ath = tmp_path / "my ath"
    monkeypatch.delenv("GARMINTOKENS", raising=False)
    monkeypatch.setattr(config, "FOLDER", ath)
    assert f"cd {shlex.quote(str(ath))} && pace auth login" in PaceError("auth_required", "x").hint
    monkeypatch.setattr(config, "FOLDER", None)
    hint = PaceError("auth_required", "x").hint
    assert hint is not None
    assert "cd " not in hint
    assert "`pace auth login`" in hint


@pytest.mark.parametrize("inside", [True, False])
def test_login_says_which_folder(monkeypatch, tmp_path, capsys, inside):
    from pace.commands import auth as auth_cmd

    ath, store = tmp_path / "ath", tmp_path / "t"
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    monkeypatch.setattr(auth_cmd.auth_mod, "init_api", lambda *a, **k: object())
    monkeypatch.setattr(config, "FOLDER", ath if inside else None)
    monkeypatch.setattr(config, "TOKEN_STORE", store)
    result = runner.invoke(app, ["auth", "login"])
    out = result.output + capsys.readouterr().out
    assert str(store) in out
    assert (f"Athlete folder: {ath}" if inside else "Not inside an athlete folder") in out


def _half_adopted(tmp_path, monkeypatch):
    ath = _folder(tmp_path)
    (ath / ".pace" / "adopting.json").write_text(json.dumps({"folder": str(ath)}))
    monkeypatch.setattr(config, "FOLDER", ath)
    monkeypatch.setattr(config, "PACE_HOME", ath / ".pace")
    monkeypatch.setattr(config, "TOKEN_STORE", ath / ".pace" / "garmin")
    return ath


def test_half_adopted_folder_refuses_every_command_but_init_and_schema(tmp_path, monkeypatch):
    ath = _half_adopted(tmp_path, monkeypatch)
    # export builds its own envelope and the wellness commands come from the factory: none goes around the check
    for argv in (["auth", "status"], ["diary", "show"], ["export", "--init"], ["wellness", "sleep"]):
        res = runner.invoke(app, argv)
        doc = json.loads(res.stdout)
        assert res.exit_code == 2 and doc["error"]["code"] == "bad_args", argv
        assert "did not finish" in doc["error"]["message"]
        assert f"pace init {shlex.quote(str(ath))} --adopt" in doc["error"]["message"]
        assert "yourself" in doc["error"]["hint"]
    assert not (ath / ".pace" / "dashboard").exists()
    schema = json.loads(runner.invoke(app, ["schema"]).stdout)
    assert schema["ok"] and schema["data"]["folder"]["adopt_journal"] == ".pace/adopting.json"
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    monkeypatch.delenv("PACE_HOME", raising=False)
    monkeypatch.delenv("GARMINTOKENS", raising=False)
    monkeypatch.chdir(ath)
    doc = json.loads(runner.invoke(app, ["init"]).stdout)
    assert doc["ok"] and "did not finish" in doc["data"]["notes"][0]


def test_login_stops_in_a_half_adopted_folder(tmp_path, monkeypatch):
    from pace.commands import auth as auth_cmd

    ath = _half_adopted(tmp_path, monkeypatch)
    monkeypatch.setattr(auth_cmd.auth_mod, "init_api", lambda *a, **k: pytest.fail("logged in"))
    res = runner.invoke(app, ["auth", "login"])
    assert res.exit_code == 2 and f"pace init {shlex.quote(str(ath))} --adopt" in res.output
    assert not (ath / ".pace" / "garmin").exists()


def test_outside_a_folder_the_source_side_of_an_unfinished_adopt_is_refused(tmp_path, monkeypatch):
    """pace run outside any folder uses ~/.pace, which holds the journal while the adopt is unfinished."""
    ath, data = tmp_path / "ath", tmp_path / "h" / ".pace"
    data.mkdir(parents=True)
    (data / "adopting.json").write_text(json.dumps({"folder": str(ath)}))
    monkeypatch.setattr(config, "FOLDER", None)
    monkeypatch.setattr(config, "PACE_HOME", data)
    doc = json.loads(runner.invoke(app, ["diary", "show"]).stdout)
    assert doc["error"]["code"] == "bad_args" and f"pace init {shlex.quote(str(ath))} --adopt" in doc["error"]["message"]
    monkeypatch.setattr(config, "PACE_HOME", tmp_path / "elsewhere")  # PACE_HOME set elsewhere touches neither side
    assert json.loads(runner.invoke(app, ["diary", "show"]).stdout)["ok"]


def test_login_hints_at_adopt_while_the_default_locations_hold_data(tmp_path, monkeypatch):
    from pace.commands import auth as auth_cmd

    ath = _folder(tmp_path)
    h = tmp_path / "h"
    (h / ".garminconnect").mkdir(parents=True)
    (h / ".garminconnect" / "oauth1_token.json").write_text('{"synthetic": 1}')
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.delenv("PACE_HOME", raising=False)
    monkeypatch.delenv("GARMINTOKENS", raising=False)
    monkeypatch.setattr(config, "FOLDER", ath)
    monkeypatch.setattr(config, "TOKEN_STORE", ath / ".pace" / "garmin")
    monkeypatch.setattr(auth_cmd.auth_mod, "init_api", lambda *a, **k: object())
    res = runner.invoke(app, ["auth", "login"])
    assert res.exit_code == 0 and f"pace init {shlex.quote(str(ath))} --adopt" in res.output
    assert str(h / ".garminconnect") in res.output


def test_help_passes_the_half_adopted_refusal(tmp_path, monkeypatch):
    _half_adopted(tmp_path, monkeypatch)
    argv = ["diary", "show", "--help"]
    monkeypatch.setattr("sys.argv", ["pace", *argv])  # the root callback reads argv: it runs before --help parses
    res = runner.invoke(app, argv)
    assert res.exit_code == 0 and "Usage" in res.output
