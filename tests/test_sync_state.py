import stat

import pytest

from pace import config
from pace.envelope import PaceError
from pace.sync import registry
from pace.sync.source import LoginStore, login_hint
from pace.sync.state import (load_ledger, load_settings, run_lock, sync_dir, tmp_dir,
                             update_settings)


@pytest.fixture(autouse=True)
def _home(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "PACE_HOME", tmp_path)


class DemoSource:
    name = "demo"
    title = "Demo"


class OtherDemo:
    name = "demo"
    title = "Other"


class ExtraSource:
    name = "extra"
    title = "Extra"


class TmpSource:
    name = "tmp"
    title = "Tmp"


class FakeEP:
    def __init__(self, name, obj=None, error=None):
        self.name, self.obj, self.error = name, obj, error

    def load(self):
        if self.error:
            raise self.error
        return self.obj


def test_login_store_dir_and_files_are_private():
    s = LoginStore("demo")
    s.write("session.json", {"a": 1})
    assert stat.S_IMODE(s.path.stat().st_mode) == 0o700
    assert stat.S_IMODE((s.path / "session.json").stat().st_mode) == 0o600
    assert (s.path / ".gitignore").read_text() == "*\n"
    assert s.read("session.json") == {"a": 1} and s.read("missing.json") is None
    assert s.delete("session.json") and not s.delete("session.json")


def test_unreadable_login_file_is_internal():
    s = LoginStore("demo")
    s.write("session.json", {})
    (s.path / "session.json").write_text("{oops")
    with pytest.raises(PaceError) as err:
        s.read("session.json")
    assert err.value.code == "internal"


def test_tmp_dir_is_private_and_ignored():
    d = tmp_dir()
    assert d == sync_dir() / "tmp"
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    assert (d / ".gitignore").read_text() == "*\n"
    assert tmp_dir() == d


def test_unreadable_state_is_internal_and_kept():
    sync_dir().mkdir(parents=True)
    for name, load in (("ledger.json", load_ledger), ("sources.json", load_settings)):
        (sync_dir() / name).write_text("{oops")
        with pytest.raises(PaceError) as err:
            load()
        assert err.value.code == "internal" and name.split(".")[0] in err.value.message
        assert (sync_dir() / name).read_text() == "{oops"


def test_update_settings_keeps_other_sources():
    update_settings(lambda s: s.update(a={"enabled": True, "since": "2026-12-01", "last_run": None}))
    update_settings(lambda s: s.update(b={"enabled": False, "since": "2026-12-02", "last_run": None}))
    assert set(load_settings()) == {"a", "b"}


def test_run_lock_busy():
    with run_lock():
        with pytest.raises(PaceError) as err:
            with run_lock(timeout_s=0.1):
                pass
    assert err.value.code == "internal" and "busy" in err.value.message


def test_login_hint_names_the_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "FOLDER", tmp_path / "my training")
    assert login_hint("mywhoosh") == f"cd '{tmp_path}/my training' && pace sync login mywhoosh --remember"
    monkeypatch.setattr(config, "FOLDER", None)
    assert login_hint("mywhoosh") == "pace sync login mywhoosh --remember"


def test_registry_builtin_wins_and_bad_plugins_are_skipped(monkeypatch):
    monkeypatch.setattr(registry, "BUILTIN", {"demo": "tests.test_sync_state:DemoSource"})
    eps = [FakeEP("demo", OtherDemo), FakeEP("extra", ExtraSource), FakeEP("broken", error=ImportError("x")),
           FakeEP("tmp", TmpSource), FakeEP("misnamed", ExtraSource)]
    monkeypatch.setattr(registry, "entry_points", lambda group: eps if group == "pace.sources" else [])
    got = registry.available()
    assert list(got) == ["demo", "extra"] and isinstance(got["demo"], DemoSource)
    assert registry.is_builtin("demo") and not registry.is_builtin("extra")
