import json
import shlex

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


def test_auth_required_hint_names_the_folder(monkeypatch, tmp_path):
    ath = tmp_path / "my ath"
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
    monkeypatch.setattr(auth_cmd.auth_mod, "init_api", lambda *a, **k: object())
    monkeypatch.setattr(config, "FOLDER", ath if inside else None)
    monkeypatch.setattr(config, "TOKEN_STORE", store)
    result = runner.invoke(app, ["auth", "login"])
    out = result.output + capsys.readouterr().out
    assert str(store) in out
    assert (f"Athlete folder: {ath}" if inside else "Not inside an athlete folder") in out
