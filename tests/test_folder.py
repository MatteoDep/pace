import json
import os
import subprocess
import sys
from pathlib import Path

from pace.folder import Paths, find_folder, resolve

ROOT = Path(__file__).resolve().parents[1]


def _folder(p: Path) -> Path:
    (p / ".pace").mkdir(parents=True)
    (p / ".pace" / "folder.json").write_text("{}")
    return p


def test_no_folder_uses_home_defaults(tmp_path):
    h = tmp_path / "h"
    assert resolve({}, tmp_path / "x", h) == Paths(h / ".pace", h / ".garminconnect", None)


def test_subdirectory_resolves_to_its_folder(tmp_path):
    ath = _folder(tmp_path / "ath")
    deep = ath / "notes" / "old"
    deep.mkdir(parents=True)
    assert resolve({}, deep, tmp_path / "h") == Paths(ath / ".pace", ath / ".pace" / "garmin", ath)


def test_nearest_folder_wins(tmp_path):
    outer = _folder(tmp_path / "a")
    inner = _folder(outer / "b")
    assert find_folder(inner / ".pace") == inner and find_folder(outer) == outer


def test_dot_pace_without_marker_is_not_a_folder(tmp_path):
    (tmp_path / "h" / ".pace").mkdir(parents=True)
    assert find_folder(tmp_path / "h") is None


def test_env_wins_each_path_on_its_own(tmp_path):
    ath = _folder(tmp_path / "ath")
    p = resolve({"PACE_HOME": str(tmp_path / "data")}, ath, tmp_path / "h")
    assert p.pace_home == tmp_path / "data" and p.token_store == ath / ".pace" / "garmin" and p.folder == ath


def test_empty_env_counts_as_unset(tmp_path):
    ath = _folder(tmp_path / "ath")
    assert resolve({"PACE_HOME": "", "GARMINTOKENS": ""}, ath, tmp_path / "h").pace_home == ath / ".pace"


def test_no_cwd_means_no_folder(tmp_path):
    assert resolve({}, None, tmp_path / "h").folder is None


def test_folder_owned_by_another_user_is_ignored(tmp_path, monkeypatch):
    ath = _folder(tmp_path / "ath")
    monkeypatch.setattr("os.getuid", lambda: (ath / ".pace").stat().st_uid + 1)
    assert find_folder(ath) is None


def test_symlinked_dot_pace_is_not_a_folder(tmp_path):
    """A `.pace` link planted in a shared directory and pointing at one of our own folders passes the uid check
    of its target: only a real directory counts, so the shared directory never becomes an athlete folder."""
    ath = _folder(tmp_path / "ath")
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / ".pace").symlink_to(ath / ".pace")
    assert find_folder(shared) is None and find_folder(ath) == ath


def test_process_started_in_a_subdirectory_uses_the_folder(tmp_path):
    ath = _folder(tmp_path / "ath")
    sub = ath / "notes"
    sub.mkdir()
    env = {k: v for k, v in os.environ.items() if k not in ("PACE_HOME", "GARMINTOKENS")} | {
        "HOME": str(tmp_path / "h"), "PYTHONPATH": str(ROOT)}  # ROOT = the worktree, not the editable install
    out = subprocess.run([sys.executable, "-m", "pace", "auth", "status"], cwd=sub, env=env,
                         capture_output=True, text=True, check=True)
    data = json.loads(out.stdout)["data"]
    assert data["token_store"] == str(ath / ".pace" / "garmin") and data["logged_in"] is False
