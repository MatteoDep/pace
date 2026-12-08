"""`pace init`: create, refresh and adopt athlete folders. HOME, cwd and env always point into tmp_path."""

import fcntl
import json
import os
import shlex
import shutil
from datetime import date
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pace import initfolder
from pace.cli import app
from pace.envelope import PaceError
from pace.folder import adopt_pending, find_folder
from pace.initfolder import init_folder, skills_current

runner = CliRunner()

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "pace" / "skills"
TEMPLATE = (ROOT / "pace" / "templates" / "athlete-claude.md").read_text()


def _init(tmp_path: Path, target: Path | None, cwd: Path | None = None) -> dict:
    return init_folder(target, False, cwd=cwd or tmp_path, home=tmp_path / "h", env={})


def _snapshot(root: Path) -> dict[str, bytes | str | None]:
    """Every path under root: a symlink's target, a file's bytes, or None for a directory."""
    return {str(p.relative_to(root)): f"-> {p.readlink()}" if p.is_symlink() else p.read_bytes() if p.is_file() else None
            for p in sorted(root.rglob("*"))}


def _home_data(tmp_path: Path) -> Path:
    """A home with default data (two lock files, one nested) and a synthetic Garmin login."""
    h = tmp_path / "h"
    data = h / ".pace"
    (data / "dashboard").mkdir(parents=True)
    (data / "fit").mkdir()
    (data / "diary.json").write_text('{"entries": []}')
    (data / "plan.json").write_text("{}")
    (data / "dashboard" / "recipe.json").write_text("{}")
    (data / "diary.json.lock").touch()
    (data / "fit" / "no_rr.json.lock").touch()
    (h / ".garminconnect").mkdir()
    (h / ".garminconnect" / "oauth1_token.json").write_text('{"synthetic": 1}')
    return h


def test_new_folder_layout(tmp_path):
    ath = tmp_path / "ath"
    r = _init(tmp_path, ath)
    assert r == {"folder": str(ath), "created": True, "skills": "written", "replaced_links": [],
                 "claude_md": "written", "adopted": None, "left_behind": [], "notes": []}
    assert (ath / ".pace").stat().st_mode & 0o777 == 0o700
    assert not (ath / ".pace" / "garmin").exists()
    assert (ath / ".pace" / ".gitignore").read_text().split() == ["garmin/", "cache.db*", "*.lock", "*.tmp"]
    marker = json.loads((ath / ".pace" / "folder.json").read_text())
    assert list(marker) == ["created"] and date.fromisoformat(marker["created"])
    assert (ath / "CLAUDE.md").read_text() == TEMPLATE
    assert skills_current(ath) is True and find_folder(ath) == ath


def test_second_run_keeps_claude_md_and_changes_nothing(tmp_path):
    ath = tmp_path / "ath"
    _init(tmp_path, ath)
    (ath / "CLAUDE.md").write_text("my own notes\n")
    before = _snapshot(ath)
    r = _init(tmp_path, ath)
    assert (r["created"], r["skills"], r["replaced_links"], r["claude_md"]) == (False, "unchanged", [], "kept")
    assert (ath / "CLAUDE.md").read_text() == "my own notes\n"
    assert _snapshot(ath) == before


def test_refresh_from_inside_restores_edited_skills_and_spares_other_skills(tmp_path):
    ath = tmp_path / "ath"
    _init(tmp_path, ath)
    skills = ath / ".claude" / "skills"
    (skills / "pace" / "SKILL.md").write_text("edited\n")
    (skills / "pace" / "extra.md").write_text("extra\n")
    (skills / "mine").mkdir()
    (skills / "mine" / "SKILL.md").write_text("mine\n")
    (ath / "notes").mkdir()
    assert skills_current(ath) is False
    r = _init(tmp_path, None, cwd=ath / "notes")
    assert (r["folder"], r["created"], r["skills"], r["replaced_links"]) == (str(ath), False, "refreshed", [])
    assert not (skills / "pace" / "extra.md").exists()
    assert (skills / "mine" / "SKILL.md").read_text() == "mine\n"
    assert skills_current(ath) is True


def test_skills_current_ignores_dot_names_and_pycache_but_not_extra_files(tmp_path):
    ath = tmp_path / "ath"
    _init(tmp_path, ath)
    pace_skill = ath / ".claude" / "skills" / "pace"
    (pace_skill / ".DS_Store").write_text("x")
    (pace_skill / "__pycache__").mkdir()
    (pace_skill / "__pycache__" / "x.pyc").write_text("x")
    assert skills_current(ath) is True
    (pace_skill / "notes.md").write_text("x")
    assert skills_current(ath) is False
    (pace_skill / "notes.md").unlink()
    (pace_skill / "reference.md").unlink()
    assert skills_current(ath) is False


@pytest.mark.parametrize("level", [".claude", ".claude/skills", ".claude/skills/pace"])
def test_symlinked_skills_dir_is_replaced_not_followed(tmp_path, level):
    elsewhere = tmp_path / "elsewhere"
    below = elsewhere / Path(".claude/skills/pace").relative_to(level)  # the pace skill as seen through the link
    below.mkdir(parents=True)
    (below / "SKILL.md").write_text("sentinel")
    ath = tmp_path / "ath"
    (ath / level).parent.mkdir(parents=True)
    (ath / level).symlink_to(elsewhere)  # absolute link, as in ~/training
    before = _snapshot(elsewhere)
    r = _init(tmp_path, ath)
    assert (r["skills"], r["replaced_links"]) == ("refreshed", [str(ath / level)])
    assert not (ath / level).is_symlink() and (ath / level).is_dir()
    assert skills_current(ath) is True
    assert (below / "SKILL.md").read_text() == "sentinel" and _snapshot(elsewhere) == before


def test_link_to_identical_skills_is_still_replaced(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    shutil.copytree(SKILLS, elsewhere)
    ath = tmp_path / "ath"
    (ath / ".claude").mkdir(parents=True)
    (ath / ".claude" / "skills").symlink_to(elsewhere)  # the ~/training case: a link into the repo
    before = _snapshot(elsewhere)
    assert skills_current(ath) is False
    r = _init(tmp_path, ath)
    assert (r["skills"], r["replaced_links"]) == ("refreshed", [str(ath / ".claude" / "skills")])
    assert not (ath / ".claude" / "skills").is_symlink() and skills_current(ath) is True
    assert _snapshot(elsewhere) == before


def test_dangling_claude_md_link_is_kept(tmp_path):
    ath = tmp_path / "ath"
    (ath / ".pace").mkdir(parents=True)
    (ath / "CLAUDE.md").symlink_to(tmp_path / "missing.md")
    assert _init(tmp_path, ath)["claude_md"] == "kept"
    assert not (tmp_path / "missing.md").exists()
    assert (ath / "CLAUDE.md").is_symlink()


@pytest.mark.parametrize(("name", "kind"), [("folder.json", "dir"), ("folder.json", "dangling"), ("folder.json", "fifo"),
                                            (".gitignore", "dir"), (".gitignore", "dangling"), (".gitignore", "link")])
def test_marker_or_gitignore_that_is_not_a_regular_file_is_refused(tmp_path, name, kind):
    """A marker that is not a file would leave a folder pace never finds; git does not follow a .gitignore link."""
    ath = tmp_path / "ath"
    p = ath / ".pace" / name
    p.parent.mkdir(parents=True)
    (tmp_path / "real").write_text("garmin/\n")
    if kind == "dir":
        p.mkdir()
    elif kind == "fifo":
        os.mkfifo(p)
    else:
        p.symlink_to(tmp_path / ("missing" if kind == "dangling" else "real"))
    before = _snapshot(tmp_path)
    with pytest.raises(PaceError) as err:
        _init(tmp_path, ath)
    assert err.value.code == "bad_args" and str(p) in err.value.message
    assert _snapshot(tmp_path) == before


def test_marker_link_to_a_file_still_makes_a_folder(tmp_path):
    ath = tmp_path / "ath"
    (ath / ".pace").mkdir(parents=True)
    (tmp_path / "marker.json").write_text("{}")
    (ath / ".pace" / "folder.json").symlink_to(tmp_path / "marker.json")
    assert _init(tmp_path, ath)["created"] is False
    assert find_folder(ath) == ath


def test_relative_target_resolves_against_the_given_cwd(tmp_path, monkeypatch):
    process_cwd, given_cwd = tmp_path / "process", tmp_path / "given"
    process_cwd.mkdir()
    given_cwd.mkdir()
    monkeypatch.chdir(process_cwd)
    r = init_folder(Path("ath"), False, cwd=given_cwd, home=tmp_path / "h", env={})
    assert r["folder"] == str(given_cwd / "ath") and list(process_cwd.iterdir()) == []


def test_special_file_at_a_managed_skill_path_is_replaced(tmp_path):
    ath = tmp_path / "ath"
    (ath / ".claude" / "skills").mkdir(parents=True)
    os.mkfifo(ath / ".claude" / "skills" / "pace")
    _init(tmp_path, ath)
    assert skills_current(ath) is True


@pytest.mark.parametrize("below", ["inner", "d/inner"])
def test_athlete_folder_up_to_two_levels_below_is_refused(tmp_path, below):
    outer = tmp_path / "outer"
    _init(tmp_path, outer / below)
    before = _snapshot(tmp_path)
    with pytest.raises(PaceError) as err:
        _init(tmp_path, outer)
    assert err.value.code == "bad_args" and str(outer / below) in err.value.message
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("where", ["three_levels", "under_a_dot_dir", "behind_a_link"])
def test_athlete_folder_deeper_hidden_or_linked_below_does_not_block(tmp_path, where):
    outer = tmp_path / "outer"
    if where == "behind_a_link":
        _init(tmp_path, tmp_path / "elsewhere" / "inner")
        outer.mkdir()
        (outer / "link").symlink_to(tmp_path / "elsewhere" / "inner")
    else:
        _init(tmp_path, outer / ("a/b/inner" if where == "three_levels" else ".x/inner"))
    assert _init(tmp_path, outer)["created"] is True


def test_refresh_does_not_look_below(tmp_path):
    outer = tmp_path / "outer"
    _init(tmp_path, outer)
    (outer / "inner" / ".pace").mkdir(parents=True)  # moved there by hand: refresh leaves it to the user
    (outer / "inner" / ".pace" / "folder.json").write_text("{}")
    assert _init(tmp_path, outer)["created"] is False


@pytest.mark.parametrize("level", [".pace", ".claude", ".claude/skills"])
@pytest.mark.parametrize("kind", ["file", "fifo"])
def test_non_directory_in_the_layout_is_refused_before_any_write(tmp_path, level, kind):
    ath = tmp_path / "ath"
    (ath / level).parent.mkdir(parents=True)
    if kind == "file":
        (ath / level).write_text("x")
    else:
        os.mkfifo(ath / level)
    before = _snapshot(tmp_path)
    with pytest.raises(PaceError) as err:
        _init(tmp_path, ath)
    assert err.value.code == "bad_args" and str(ath / level) in err.value.message
    assert _snapshot(tmp_path) == before


def test_file_seen_through_a_claude_link_is_not_refused(tmp_path):
    """The `.claude` link is replaced, so what its target holds at `skills` does not matter."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "skills").write_text("not a directory")
    ath = tmp_path / "ath"
    ath.mkdir()
    (ath / ".claude").symlink_to(elsewhere)
    r = _init(tmp_path, ath)
    assert r["replaced_links"] == [str(ath / ".claude")] and skills_current(ath) is True
    assert (elsewhere / "skills").read_text() == "not a directory"


REFUSALS = ["outside_a_folder", "home", "home_ancestor", "root", "file", "inside_a_folder", "pace_symlink",
            "adopt_inside_source", "found_folder_is_home", "found_folder_pace_symlink"]


@pytest.mark.parametrize("case", REFUSALS)
def test_refusals_write_nothing(tmp_path, case):
    h = tmp_path / "h"
    (h / ".pace").mkdir(parents=True)
    (h / ".pace" / "diary.json").write_text("{}")
    (tmp_path / "file.txt").write_text("x")
    other = tmp_path / "other"
    (other / ".pace").mkdir(parents=True)
    (other / ".pace" / "folder.json").write_text("{}")
    linked = tmp_path / "linked"
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "folder.json").write_text("{}")
    linked.mkdir()
    (linked / ".pace").symlink_to(tmp_path / "elsewhere")
    if case == "found_folder_is_home":
        (h / ".pace" / "folder.json").write_text("{}")
    target, adopt, cwd = {
        "outside_a_folder": (None, False, tmp_path),
        "home": (h, False, tmp_path),
        "home_ancestor": (tmp_path, False, tmp_path),
        "root": (Path("/"), False, tmp_path),
        "file": (tmp_path / "file.txt", False, tmp_path),
        "inside_a_folder": (other / "sub", False, tmp_path),
        "pace_symlink": (linked, False, tmp_path),
        "adopt_inside_source": (h / ".pace" / "ath", True, tmp_path),
        "found_folder_is_home": (None, False, h / "notes"),
        "found_folder_pace_symlink": (None, False, linked),
    }[case]
    before = _snapshot(tmp_path)
    with pytest.raises(PaceError) as err:
        init_folder(target, adopt, cwd=cwd, home=h, env={})
    assert err.value.code == "bad_args"
    assert _snapshot(tmp_path) == before


def test_adopt_moves_data_and_login(tmp_path):
    h = _home_data(tmp_path)
    ath = tmp_path / "ath"
    r = init_folder(ath, True, cwd=tmp_path, home=h, env={})
    assert r["adopted"] == ["dashboard", "diary.json", "fit", "garmin", "plan.json"]
    assert (ath / ".pace" / "diary.json").read_text() == '{"entries": []}'
    assert (ath / ".pace" / "dashboard" / "recipe.json").exists()
    assert (ath / ".pace" / "garmin" / "oauth1_token.json").read_text() == '{"synthetic": 1}'
    assert not list((ath / ".pace").rglob("*.lock"))
    assert not (h / ".pace").exists() and not (h / ".garminconnect").exists()
    assert r["left_behind"] == []


def test_adopt_drops_nested_lock_files_and_keeps_their_neighbours(tmp_path):
    h = _home_data(tmp_path)
    deep = h / ".pace" / "dashboard" / "state"
    deep.mkdir()
    (deep / "bundle.json").write_text("{}")
    (deep / "bundle.json.lock").touch()
    ath = tmp_path / "ath"
    init_folder(ath, True, cwd=tmp_path, home=h, env={})
    assert (ath / ".pace" / "dashboard" / "state" / "bundle.json").read_text() == "{}"
    assert (ath / ".pace" / "fit").is_dir()
    assert sorted(str(p.relative_to(ath)) for p in ath.rglob("*.lock")) == []


@pytest.mark.parametrize("case", ["PACE_HOME", "GARMINTOKENS", "nothing_to_adopt", "folder_has_data"])
def test_adopt_refusals(tmp_path, case):
    if case == "nothing_to_adopt":  # only a lock file and an empty login directory
        h = tmp_path / "h"
        (h / ".pace").mkdir(parents=True)
        (h / ".pace" / "diary.json.lock").touch()
        (h / ".garminconnect").mkdir()
    else:
        h = _home_data(tmp_path)
    ath = tmp_path / "ath"
    if case == "folder_has_data":
        (ath / ".pace").mkdir(parents=True)
        (ath / ".pace" / "diary.json").write_text("{}")
    env = {case: str(tmp_path / "elsewhere")} if case in ("PACE_HOME", "GARMINTOKENS") else {}
    before = _snapshot(tmp_path)
    with pytest.raises(PaceError) as err:
        init_folder(ath, True, cwd=tmp_path, home=h, env=env)
    assert err.value.code == "bad_args"
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("name", ["folder.json", ".gitignore", "garmin"])
def test_adopt_refuses_names_the_folder_keeps_for_itself(tmp_path, name):
    h = _home_data(tmp_path)
    clash = h / ".pace" / name
    if name == "garmin":  # a login under ~/.pace while ~/.garminconnect is moved too
        clash.mkdir()
        (clash / "oauth1_token.json").write_text('{"synthetic": 2}')
    else:
        clash.write_text("theirs\n")
    before = _snapshot(tmp_path)
    with pytest.raises(PaceError) as err:
        init_folder(tmp_path / "ath", True, cwd=tmp_path, home=h, env={})
    assert err.value.code == "bad_args" and name in err.value.message
    assert _snapshot(tmp_path) == before


def test_empty_login_dir_is_not_adopted(tmp_path):
    h = _home_data(tmp_path)
    (h / ".garminconnect" / "oauth1_token.json").unlink()
    ath = tmp_path / "ath"
    r = init_folder(ath, True, cwd=tmp_path, home=h, env={})
    assert "garmin" not in r["adopted"] and not (ath / ".pace" / "garmin").exists()
    assert not (h / ".garminconnect").exists() and r["left_behind"] == []


@pytest.mark.parametrize("lock", ["diary.json.lock", "fit/no_rr.json.lock"])
@pytest.mark.parametrize("existing", [False, True], ids=["new_folder", "existing_folder"])
def test_adopt_refused_while_a_lock_is_held(tmp_path, lock, existing):
    """Busy is checked before the first write: a marker would send every new pace process to an empty folder."""
    h = _home_data(tmp_path)
    ath = tmp_path / "ath"
    if existing:  # a folder that a run without the busy lock would change
        _init(tmp_path, ath)
        (ath / "CLAUDE.md").unlink()
        (ath / ".claude" / "skills" / "pace" / "SKILL.md").write_text("edited\n")
    before = _snapshot(tmp_path)
    with (h / ".pace" / lock).open("a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        with pytest.raises(PaceError) as err:
            init_folder(ath, True, cwd=tmp_path, home=h, env={})
    assert err.value.code == "internal" and "busy" in err.value.message
    assert _snapshot(tmp_path) == before


def test_adopt_reports_what_it_could_not_remove(tmp_path, monkeypatch):
    h = _home_data(tmp_path)
    real_rmdir = os.rmdir

    def rmdir(path, *args, **kwargs):
        if Path(path) == h / ".pace":
            raise OSError("synthetic: still in use")
        return real_rmdir(path, *args, **kwargs)

    monkeypatch.setattr(initfolder.os, "rmdir", rmdir)
    monkeypatch.setattr(initfolder.shutil, "rmtree", lambda *a, **k: pytest.fail("rmtree called"))
    r = init_folder(tmp_path / "ath", True, cwd=tmp_path, home=h, env={})
    assert r["left_behind"] == [str(h / ".pace")]
    assert not (h / ".garminconnect").exists()
    assert not adopt_pending(tmp_path / "ath")  # the data has moved: the journal goes even so


def test_adopt_failure_mid_move_names_what_moved(tmp_path, monkeypatch):
    h = _home_data(tmp_path)
    real_move = shutil.move

    def move(src, dst):
        if Path(src).name == "fit":
            raise OSError("synthetic: disk full")
        return real_move(src, dst)

    monkeypatch.setattr(initfolder.shutil, "move", move)
    ath = tmp_path / "ath"
    with pytest.raises(PaceError) as err:
        init_folder(ath, True, cwd=tmp_path, home=h, env={})
    msg, hint = err.value.message, err.value.hint or ""
    assert err.value.code == "internal" and "disk full" in msg
    assert f"Moved into {ath / '.pace'} by this run: dashboard, diary.json." in msg
    assert f"Left in {h / '.pace'}: fit, plan.json." in msg  # lock files are not listed: they stay
    assert f"Left in {h / '.garminconnect'}: oauth1_token.json." in msg
    for step in (str(h / ".pace"), str(ath / ".pace"), str(h / ".garminconnect"), str(ath / ".pace" / "garmin"),
                 "*.lock", "across filesystems", "partial copy", f"pace init {shlex.quote(str(ath))} --adopt"):
        assert step in hint, step
    assert (h / ".pace" / "fit").is_dir() and (h / ".pace" / "diary.json.lock").exists()


@pytest.mark.parametrize("name", ["diary.json", "fit", "garmin"])
def test_adopt_stops_at_an_existing_destination(tmp_path, monkeypatch, name):
    """An entry that appears in the folder after the checks stops the move: never overwritten, never nested into."""
    h = _home_data(tmp_path)
    ath = tmp_path / "ath"
    dst = ath / ".pace" / name
    real_move = shutil.move

    def move(src, to):
        out = real_move(src, to)
        if Path(src).name == "dashboard":  # the first move; another process writes into the folder meanwhile
            if name == "diary.json":
                dst.write_text("theirs")
            else:
                dst.mkdir()
                (dst / "theirs.json").write_text("theirs")
        return out

    monkeypatch.setattr(initfolder.shutil, "move", move)
    with pytest.raises(PaceError) as err:
        init_folder(ath, True, cwd=tmp_path, home=h, env={})
    msg = err.value.message
    assert err.value.code == "internal" and "the destination already exists" in msg
    left = {"diary.json": "diary.json, fit, plan.json", "fit": "fit, plan.json", "garmin": "nothing"}[name]
    assert f"Left in {h / '.pace'}: {left}." in msg and f"Left in {h / '.garminconnect'}: oauth1_token.json." in msg
    if name == "diary.json":
        assert dst.read_text() == "theirs" and (h / ".pace" / name).read_text() == '{"entries": []}'
    else:
        assert sorted(p.name for p in dst.iterdir()) == ["theirs.json"]  # nothing moved into it
        assert (h / ".garminconnect" if name == "garmin" else h / ".pace" / name).is_dir()


def test_fresh_folder_is_not_logged_in(tmp_path, monkeypatch):
    ath = tmp_path / "ath"
    _init(tmp_path, ath)
    monkeypatch.setattr("pace.config.TOKEN_STORE", ath / ".pace" / "garmin")
    doc = json.loads(runner.invoke(app, ["auth", "status"]).stdout)
    assert doc["ok"] and doc["data"]["logged_in"] is False


def test_cli_refuses_an_empty_dir(tmp_path, monkeypatch):
    """`pace init "$UNSET"` must not turn the current directory into a folder."""
    work = tmp_path / "h" / "work"
    work.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    monkeypatch.chdir(work)
    res = runner.invoke(app, ["init", ""])
    doc = json.loads(res.stdout)
    assert res.exit_code == 2 and doc["error"]["code"] == "bad_args" and "`.`" in doc["error"]["message"]
    assert list(work.iterdir()) == []


def test_cli_init_envelope_and_tilde(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    monkeypatch.delenv("PACE_HOME", raising=False)
    monkeypatch.delenv("GARMINTOKENS", raising=False)
    monkeypatch.chdir(tmp_path)
    res = runner.invoke(app, ["init", "~/ath"])
    doc = json.loads(res.stdout)
    assert res.exit_code == 0 and doc["ok"] and doc["command"] == "init"
    assert doc["args"] == {"dir": "~/ath", "adopt": False}
    assert doc["data"]["folder"] == str(tmp_path / "h" / "ath")
    res = runner.invoke(app, ["init"])  # tmp_path is not inside an athlete folder
    doc = json.loads(res.stdout)
    assert res.exit_code == 2 and doc["error"]["code"] == "bad_args"
    assert "pace init DIR" in doc["error"]["message"] and "pace init ." in doc["error"]["message"]


def _stop_at(monkeypatch, name: str):
    """Make the move of the entry called `name` fail, as a full disk would; returns the real shutil.move."""
    real_move = shutil.move

    def move(src, dst):
        if Path(src).name == name:
            raise OSError("synthetic: disk full")
        return real_move(src, dst)

    monkeypatch.setattr(initfolder.shutil, "move", move)
    return real_move


def _stopped_adopt(tmp_path, monkeypatch, at: str = "fit") -> tuple[Path, Path, PaceError]:
    """A home with default data and a folder whose adopt stopped at `at`; shutil.move is real again after."""
    h = _home_data(tmp_path)
    ath = tmp_path / "ath"
    real_move = _stop_at(monkeypatch, at)
    with pytest.raises(PaceError) as err:
        init_folder(ath, True, cwd=tmp_path, home=h, env={})
    monkeypatch.setattr(initfolder.shutil, "move", real_move)
    return h, ath, err.value


@pytest.mark.parametrize(("at", "rest"), [
    ("dashboard", ["dashboard", "diary.json", "fit", "garmin", "plan.json"]),
    ("fit", ["fit", "garmin", "plan.json"]),
    (".garminconnect", ["garmin"]),
])
def test_rerun_after_a_stop_moves_the_rest(tmp_path, monkeypatch, at, rest):
    h, ath, err = _stopped_adopt(tmp_path, monkeypatch, at)
    assert adopt_pending(ath)
    assert json.loads((h / ".pace" / "adopting.json").read_text()) == {"folder": str(ath)}
    assert f"pace init {shlex.quote(str(ath))} --adopt" in (err.hint or "")
    r = init_folder(ath, True, cwd=tmp_path, home=h, env={})
    assert r["created"] is False and r["adopted"] == rest and r["notes"] == []
    assert not adopt_pending(ath) and not (ath / ".pace" / "adopting.json").exists()
    assert not (h / ".pace").exists() and not (h / ".garminconnect").exists()
    assert (ath / ".pace" / "diary.json").read_text() == '{"entries": []}'
    assert (ath / ".pace" / "garmin" / "oauth1_token.json").read_text() == '{"synthetic": 1}'
    assert (ath / ".pace" / "fit").is_dir() and (ath / ".pace" / "plan.json").read_text() == "{}"


@pytest.mark.parametrize("kind", ["file", "dangling_symlink"])
def test_rerun_refuses_an_entry_on_both_sides(tmp_path, monkeypatch, kind):
    h, ath, _ = _stopped_adopt(tmp_path, monkeypatch)
    clash = ath / ".pace" / "plan.json"
    if kind == "file":
        clash.write_text("theirs")
    else:
        clash.symlink_to(tmp_path / "nowhere")
    before = _snapshot(tmp_path)
    with pytest.raises(PaceError) as err:
        init_folder(ath, True, cwd=tmp_path, home=h, env={})
    msg = err.value.message
    assert err.value.code == "bad_args" and "plan.json" in msg and "fit" not in msg
    assert f"pace init {shlex.quote(str(ath))} --adopt" in msg
    assert _snapshot(tmp_path) == before


def test_rerun_after_finishing_by_hand_removes_the_journal(tmp_path, monkeypatch):
    h, ath, _ = _stopped_adopt(tmp_path, monkeypatch)
    for name in ("fit", "plan.json"):
        shutil.move(h / ".pace" / name, ath / ".pace" / name)
    shutil.move(h / ".garminconnect", ath / ".pace" / "garmin")
    r = init_folder(ath, True, cwd=tmp_path, home=h, env={})  # only a lock file is left in ~/.pace
    assert r["adopted"] == [] and r["left_behind"] == []
    assert not adopt_pending(ath) and not (h / ".pace").exists()


def test_rerun_is_busy_while_a_folder_lock_is_held(tmp_path, monkeypatch):
    """After a stop the folder is live, so its own lock files count as busy too."""
    h, ath, _ = _stopped_adopt(tmp_path, monkeypatch)
    lock = ath / ".pace" / "diary.json.lock"
    lock.touch()
    before = _snapshot(tmp_path)
    with lock.open("a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        with pytest.raises(PaceError) as err:
            init_folder(ath, True, cwd=tmp_path, home=h, env={})
    assert err.value.code == "internal" and "busy" in err.value.message
    assert _snapshot(tmp_path) == before


def test_rerun_with_a_variable_set_is_refused(tmp_path, monkeypatch):
    h, ath, _ = _stopped_adopt(tmp_path, monkeypatch)
    before = _snapshot(tmp_path)
    with pytest.raises(PaceError) as err:
        init_folder(ath, True, cwd=tmp_path, home=h, env={"PACE_HOME": str(tmp_path / "elsewhere")})
    assert err.value.code == "bad_args" and "PACE_HOME" in err.value.message
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("kind", ["dir", "symlink"])
def test_journal_that_is_not_a_file_is_no_resume(tmp_path, kind):
    h = _home_data(tmp_path)
    ath = tmp_path / "ath"
    _init(tmp_path, ath)
    journal = ath / ".pace" / "adopting.json"
    if kind == "dir":
        journal.mkdir()
    else:
        (tmp_path / "elsewhere.json").write_text("{}")
        journal.symlink_to(tmp_path / "elsewhere.json")
    assert not adopt_pending(ath)
    before = _snapshot(tmp_path)
    with pytest.raises(PaceError) as err:
        init_folder(ath, True, cwd=tmp_path, home=h, env={})
    assert err.value.code == "bad_args" and "adopting.json" in err.value.message
    assert _snapshot(tmp_path) == before


def test_init_in_a_half_adopted_folder_notes_the_rerun_and_keeps_the_journal(tmp_path, monkeypatch):
    h, ath, _ = _stopped_adopt(tmp_path, monkeypatch)
    r = _init(tmp_path, ath)
    assert len(r["notes"]) == 1 and f"pace init {shlex.quote(str(ath))} --adopt" in r["notes"][0]
    assert "did not finish" in r["notes"][0] and adopt_pending(ath)
    assert (h / ".pace" / "fit").is_dir()


@pytest.mark.parametrize("var", ["PACE_HOME", "GARMINTOKENS"])
def test_note_when_a_variable_overrides_the_folder(tmp_path, monkeypatch, var):
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    ath = tmp_path / "ath"
    r = init_folder(ath, False, cwd=tmp_path, home=tmp_path / "h", env={var: "~/elsewhere"})
    [note] = r["notes"]
    own = ath / ".pace" if var == "PACE_HOME" else ath / ".pace" / "garmin"
    assert note.startswith(f"{var} is set") and str(tmp_path / "h" / "elsewhere") in note and str(own) in note


def test_no_note_when_the_variables_point_at_the_folder(tmp_path):
    ath = tmp_path / "ath"
    env = {"PACE_HOME": str(ath / ".pace"), "GARMINTOKENS": str(ath / ".pace" / "garmin")}
    assert init_folder(ath, False, cwd=tmp_path, home=tmp_path / "h", env=env)["notes"] == []


@pytest.mark.parametrize("has", ["data", "login", "both"])
def test_hint_when_the_default_locations_hold_data(tmp_path, has):
    h = _home_data(tmp_path)
    if has == "data":
        shutil.rmtree(h / ".garminconnect")
    if has == "login":
        shutil.rmtree(h / ".pace")
    ath = tmp_path / "ath"
    [note] = _init(tmp_path, ath)["notes"]
    assert f"pace init {shlex.quote(str(ath))} --adopt" in note
    assert (str(h / ".pace") in note) == (has != "login")
    assert (str(h / ".garminconnect") in note) == (has != "data")


@pytest.mark.parametrize("case", ["folder_has_data", "only_locks", "unreadable", "variable_set"])
def test_no_hint(tmp_path, case):
    ath = tmp_path / "ath"
    if case == "only_locks":
        (tmp_path / "h" / ".pace").mkdir(parents=True)
        (tmp_path / "h" / ".pace" / "diary.json.lock").touch()
    else:
        h = _home_data(tmp_path)
    if case == "folder_has_data":
        _init(tmp_path, ath)
        (ath / ".pace" / "diary.json").write_text("{}")
    env = {"PACE_HOME": str(tmp_path / "elsewhere")} if case == "variable_set" else {}
    if case == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root reads a mode 000 directory")
        (h / ".pace").chmod(0)
    try:
        notes = init_folder(ath, False, cwd=tmp_path, home=tmp_path / "h", env=env)["notes"]
    finally:
        if case == "unreadable":
            (h / ".pace").chmod(0o700)
    assert all("--adopt" not in n for n in notes)
    assert len(notes) == (1 if case == "variable_set" else 0)


def test_cli_prints_notes_to_stderr(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    monkeypatch.delenv("PACE_HOME", raising=False)
    monkeypatch.delenv("GARMINTOKENS", raising=False)
    monkeypatch.chdir(tmp_path)
    _home_data(tmp_path)
    res = runner.invoke(app, ["init", "~/ath"])
    doc = json.loads(res.stdout)
    [note] = doc["data"]["notes"]
    assert res.exit_code == 0 and note in res.stderr


def test_note_survives_a_variable_that_cannot_resolve(tmp_path):
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    r = init_folder(tmp_path / "ath", False, cwd=tmp_path, home=tmp_path / "h", env={"PACE_HOME": str(loop / "x")})
    assert len(r["notes"]) == 1 and r["notes"][0].startswith("PACE_HOME is set")


def test_fresh_adopt_into_another_folder_waits_for_the_unfinished_one(tmp_path, monkeypatch):
    """Without the journal in ~/.pace, a second folder would take the rest and split the athlete's data."""
    h, ath, _ = _stopped_adopt(tmp_path, monkeypatch)
    other = tmp_path / "other"
    before = _snapshot(tmp_path)
    with pytest.raises(PaceError) as err:
        init_folder(other, True, cwd=tmp_path, home=h, env={})
    assert err.value.code == "bad_args" and f"pace init {shlex.quote(str(ath))} --adopt" in err.value.message
    assert _snapshot(tmp_path) == before
    [note] = _init(tmp_path, other)["notes"]  # a plain init there names the unfinished adopt, not an adopt of its own
    assert f"pace init {shlex.quote(str(ath))} --adopt" in note and str(other) not in note


def test_note_shows_a_relative_variable_as_an_absolute_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    [note] = init_folder(tmp_path / "ath", False, cwd=tmp_path, home=tmp_path / "h", env={"PACE_HOME": "rel"})["notes"]
    assert f"keep their data in {tmp_path / 'rel'}," in note


def test_login_only_adopt_journals_in_a_made_home_data_dir(tmp_path, monkeypatch):
    """With only ~/.garminconnect to move, ~/.pace is made for the journal, and removed after a clean run."""
    h = _home_data(tmp_path)
    shutil.rmtree(h / ".pace")
    real_move = _stop_at(monkeypatch, ".garminconnect")
    ath = tmp_path / "ath"
    with pytest.raises(PaceError):
        init_folder(ath, True, cwd=tmp_path, home=h, env={})
    assert json.loads((h / ".pace" / "adopting.json").read_text()) == {"folder": str(ath)}
    assert (h / ".pace").stat().st_mode & 0o777 == 0o700
    with pytest.raises(PaceError) as err:  # the login may not go to a second folder meanwhile
        init_folder(tmp_path / "other", True, cwd=tmp_path, home=h, env={})
    assert err.value.code == "bad_args" and str(ath) in err.value.message
    monkeypatch.setattr(initfolder.shutil, "move", real_move)
    r = init_folder(ath, True, cwd=tmp_path, home=h, env={})
    assert r["adopted"] == ["garmin"] and r["left_behind"] == []
    assert not (h / ".pace").exists() and not (h / ".garminconnect").exists()


@pytest.mark.parametrize("content", ["", "theirs\n", '{"folder": ""}'])
def test_unreadable_home_journal_is_no_unfinished_adopt_but_holds_off_adopt(tmp_path, content):
    """A file pace cannot read is not taken for an adopt into the home, nor removed: an adopt mid-write looks the
    same, so a new adopt moves nothing and says how to clear a stale one."""
    h = _home_data(tmp_path)
    (h / ".pace" / "adopting.json").write_text(content)
    ath = tmp_path / "ath"
    before = _snapshot(h)
    with pytest.raises(PaceError) as err:
        init_folder(ath, True, cwd=tmp_path, home=h, env={})
    assert err.value.code == "internal" and f"remove {h / '.pace' / 'adopting.json'}" in (err.value.hint or "")
    assert _snapshot(h) == before and not adopt_pending(ath)
    (h / ".pace" / "adopting.json").unlink()
    r = init_folder(ath, True, cwd=tmp_path, home=h, env={})
    assert r["adopted"] == ["dashboard", "diary.json", "fit", "garmin", "plan.json"] and not adopt_pending(ath)


# --- adopt: links, a concurrent adopt, the ~/.pace journal ---

@pytest.mark.parametrize("which", ["login_relative", "entry_relative_outside", "entry_absolute_inside"])
def test_adopt_refuses_a_link_the_move_would_break(tmp_path, which):
    """Moved into the folder, a relative link to outside the move, or an absolute one into it, points elsewhere."""
    h = _home_data(tmp_path)
    if which == "login_relative":
        (h / "dotfiles").mkdir()
        shutil.move(h / ".garminconnect", h / "dotfiles" / "garminconnect")
        link = h / ".garminconnect"
        link.symlink_to(Path("dotfiles") / "garminconnect")
    elif which == "entry_relative_outside":
        (h / "store" / "charts").mkdir(parents=True)
        link = h / ".pace" / "charts"
        link.symlink_to(Path("..") / "store" / "charts")
    else:
        link = h / ".pace" / "current.json"
        link.symlink_to(h / ".pace" / "diary.json")
    before = _snapshot(tmp_path)
    with pytest.raises(PaceError) as err:
        init_folder(tmp_path / "ath", True, cwd=tmp_path, home=h, env={})
    assert err.value.code == "bad_args" and str(link) in err.value.message
    assert _snapshot(tmp_path) == before


def test_adopt_moves_a_link_to_a_sibling_that_moves_with_it(tmp_path):
    h = _home_data(tmp_path)
    (h / ".pace" / "current.json").symlink_to("diary.json")
    ath = tmp_path / "ath"
    assert "current.json" in init_folder(ath, True, cwd=tmp_path, home=h, env={})["adopted"]
    assert (ath / ".pace" / "current.json").read_text() == '{"entries": []}'


def test_rerun_moves_a_sibling_link_whose_target_moved_before_the_stop(tmp_path, monkeypatch):
    """After the stop the link dangles in ~/.pace; moving it next to its target repairs it, so the rerun moves it."""
    h = _home_data(tmp_path)
    (h / ".pace" / "zcurrent.json").symlink_to("diary.json")  # sorts after diary.json, which the first run moves
    ath = tmp_path / "ath"
    real_move = _stop_at(monkeypatch, "zcurrent.json")
    with pytest.raises(PaceError):
        init_folder(ath, True, cwd=tmp_path, home=h, env={})
    monkeypatch.setattr(initfolder.shutil, "move", real_move)
    assert "zcurrent.json" in init_folder(ath, True, cwd=tmp_path, home=h, env={})["adopted"]
    assert (ath / ".pace" / "zcurrent.json").read_text() == '{"entries": []}'


def test_adopt_refuses_a_link_into_a_linked_home_pace_by_its_real_path(tmp_path):
    """With ~/.pace a link, adopt empties its target: an absolute link spelled with the real path would dangle."""
    h = _home_data(tmp_path)
    real = tmp_path / "real-pace"
    shutil.move(h / ".pace", real)
    (h / ".pace").symlink_to(real)
    (real / "current.json").symlink_to(real / "diary.json")
    before = _snapshot(tmp_path)
    with pytest.raises(PaceError) as err:
        init_folder(tmp_path / "ath", True, cwd=tmp_path, home=h, env={})
    assert err.value.code == "bad_args" and "current.json" in err.value.message
    assert _snapshot(tmp_path) == before


def test_adopt_moves_an_absolute_link_and_empties_a_linked_home_pace(tmp_path):
    h = _home_data(tmp_path)
    real = tmp_path / "real-pace"
    shutil.move(h / ".pace", real)
    (h / ".pace").symlink_to(real)
    (tmp_path / "store" / "charts").mkdir(parents=True)
    (tmp_path / "store" / "charts" / "a.png").write_bytes(b"png")
    (real / "charts").symlink_to(tmp_path / "store" / "charts")
    ath = tmp_path / "ath"
    r = init_folder(ath, True, cwd=tmp_path, home=h, env={})
    assert "charts" in r["adopted"] and (ath / ".pace" / "charts" / "a.png").read_bytes() == b"png"
    assert r["left_behind"] == [str(h / ".pace")]  # rmdir does not remove a link; its target is emptied
    assert list(real.iterdir()) == [] and not adopt_pending(ath)


@pytest.mark.parametrize("named", ["another_folder", "this_folder"])
def test_adopt_is_busy_when_another_starts_after_its_checks(tmp_path, monkeypatch, named):
    """Two adopts at once: the one that finds the ~/.pace journal already there moves nothing."""
    h = _home_data(tmp_path)
    ath = tmp_path / "ath"
    check = initfolder._check_adopt

    def check_then_another_starts(folder, home, env):
        resuming = check(folder, home, env)
        started = tmp_path / "other" if named == "another_folder" else folder
        (home / ".pace" / "adopting.json").write_text(json.dumps({"folder": str(started)}) + "\n")
        return resuming

    monkeypatch.setattr(initfolder, "_check_adopt", check_then_another_starts)
    before = _snapshot(h)
    with pytest.raises(PaceError) as err:
        init_folder(ath, True, cwd=tmp_path, home=h, env={})
    assert err.value.code == "internal" and "moved nothing" in err.value.message
    after = _snapshot(h)
    assert initfolder.adopt_target(h / ".pace") == (tmp_path / "other" if named == "another_folder" else ath)
    after.pop(".pace/adopting.json")  # the other adopt's journal is left alone
    assert after == before and not adopt_pending(ath) and _held(ath) == []


@pytest.mark.parametrize("fails", ["mkdir", "create", "write"])
def test_adopt_that_cannot_write_the_home_journal_moves_nothing(tmp_path, monkeypatch, fails):
    h = tmp_path / "h"
    (h / ".garminconnect").mkdir(parents=True)  # a login-only home: adopt makes ~/.pace for its journal
    (h / ".garminconnect" / "oauth1_token.json").write_text('{"synthetic": 1}')
    ath = tmp_path / "ath"
    real_mkdir, real_open = Path.mkdir, Path.open
    journal = h / ".pace" / "adopting.json"

    class FullDisk:
        """The journal is created, then the write fails (ENOSPC, a quota): an empty file must not stay behind."""
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.fh.close()

        def write(self, data):
            raise OSError(28, "No space left on device")

    def mkdir(self, *args, **kwargs):
        if self == h / ".pace":
            raise PermissionError(13, "Permission denied")
        return real_mkdir(self, *args, **kwargs)

    def open_(self, *args, **kwargs):
        if self == journal and fails == "create":
            raise PermissionError(13, "Permission denied")
        fh = real_open(self, *args, **kwargs)
        return FullDisk(fh) if self == journal else fh

    monkeypatch.setattr(Path, "mkdir" if fails == "mkdir" else "open", mkdir if fails == "mkdir" else open_)
    with pytest.raises(PaceError) as err:
        init_folder(ath, True, cwd=tmp_path, home=h, env={})
    assert err.value.code == "internal" and "Nothing was moved" in err.value.message
    assert not adopt_pending(ath) and not (h / ".pace").exists()
    assert (h / ".garminconnect" / "oauth1_token.json").exists()
    monkeypatch.setattr(Path, "mkdir", real_mkdir)
    monkeypatch.setattr(Path, "open", real_open)
    assert init_folder(ath, True, cwd=tmp_path, home=h, env={})["adopted"] == ["garmin"]


def _held(folder: Path) -> list[str]:
    return initfolder._held(folder / ".pace")
