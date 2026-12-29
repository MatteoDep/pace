"""A token garth renewed during a login reaches the token store (synthetic tokens only)."""

import shutil
from contextlib import contextmanager

import garth
import pytest
from garth.auth_tokens import OAuth1Token, OAuth2Token

from pace import auth, config, envelope, store

OLD, NEW = 1_000_000, 2_000_000


def _oauth1(name="synthetic-a"):
    return OAuth1Token(oauth_token=name, oauth_token_secret="s", domain="garmin.com")


def _oauth2(expires_at):
    return OAuth2Token(scope="x", jti="j", token_type="bearer", access_token=f"a{expires_at}",
                       refresh_token="r", expires_in=1, expires_at=expires_at,
                       refresh_token_expires_in=1, refresh_token_expires_at=expires_at)


def _client(oauth2_expires_at=NEW, account="synthetic-a"):
    client = garth.Client()
    client.oauth1_token, client.oauth2_token = _oauth1(account), _oauth2(oauth2_expires_at)
    return client


@pytest.fixture
def store_dir(tmp_path, monkeypatch):
    path = tmp_path / "garmin"
    _client(OLD).dump(str(path))
    monkeypatch.setattr(config, "TOKEN_STORE", path)
    return path


@pytest.fixture
def logged(monkeypatch):
    lines = []
    monkeypatch.setattr(envelope, "log", lines.append)
    return lines


def _files(path):
    return {p.name: p.read_bytes() for p in path.glob("*.json")}


def test_renewed_token_is_written_and_loads_again(store_dir):
    oauth1 = (store_dir / "oauth1_token.json").read_bytes()
    auth.save_renewed_token(_client())
    fresh = garth.Client()
    fresh.load(str(store_dir))
    assert fresh.oauth2_token == _oauth2(NEW)
    assert (store_dir / "oauth2_token.json").stat().st_mode & 0o777 == 0o600
    assert (store_dir / "oauth1_token.json").read_bytes() == oauth1


def test_unchanged_token_is_not_rewritten(store_dir):
    before = (store_dir / "oauth2_token.json").stat().st_mtime_ns
    auth.save_renewed_token(_client(OLD))
    assert (store_dir / "oauth2_token.json").stat().st_mtime_ns == before


def test_other_account_logged_in_meanwhile_is_kept(store_dir):
    before = _files(store_dir)
    auth.save_renewed_token(_client(account="synthetic-b"))
    assert _files(store_dir) == before


def test_logged_out_meanwhile_is_not_recreated(store_dir):
    shutil.rmtree(store_dir)
    auth.save_renewed_token(_client())
    assert not store_dir.exists()


@pytest.mark.parametrize("name", ["oauth1_token.json", "oauth2_token.json"])
@pytest.mark.parametrize("content", [None, "not json", "[]", '{"other": 1}'])
def test_missing_or_unreadable_stored_token_is_logged_and_left(store_dir, logged, name, content):
    if content is None:
        (store_dir / name).unlink()
    else:
        (store_dir / name).write_text(content)
    before = _files(store_dir)
    auth.save_renewed_token(_client())
    assert _files(store_dir) == before
    assert len(logged) == 1


def test_unwritable_store_does_not_fail(store_dir, logged, monkeypatch):
    def refuse(*a, **k):
        raise OSError("read-only")

    monkeypatch.setattr(store, "save_json", refuse)
    assert auth.save_renewed_token(_client()) is None
    assert "read-only" in logged[0]


def test_busy_lock_does_not_fail(store_dir, logged, monkeypatch):
    locked = store.locked
    monkeypatch.setattr(store, "locked", lambda path: locked(path, timeout_s=0))
    with locked(store_dir / "oauth2_token.json"):
        assert auth.save_renewed_token(_client()) is None
    assert "busy" in logged[0]


def test_init_api_saves_after_token_login(store_dir, monkeypatch):
    class FakeGarmin:
        def login(self, tokenstore):
            self.garth = garth.Client()
            self.garth.load(tokenstore)
            self.garth.oauth2_token = _oauth2(NEW)

    monkeypatch.setattr(auth, "Garmin", FakeGarmin)
    assert auth.init_api() is not None
    fresh = garth.Client()
    fresh.load(str(store_dir))
    assert fresh.oauth2_token == _oauth2(NEW)


def test_password_login_dumps_under_the_token_lock(store_dir, monkeypatch):
    seen = []

    def dump(path):
        with pytest.raises(envelope.PaceError), store.locked(store_dir / "oauth2_token.json", timeout_s=0):
            pass
        seen.append(path)

    assert _password_login(monkeypatch, dump=dump) is not None
    assert seen == [str(store_dir)]


def test_stored_token_with_a_later_expiry_is_kept(store_dir):
    before = _files(store_dir)
    auth.save_renewed_token(_client(OLD - 1))
    assert _files(store_dir) == before


def test_newer_token_saved_while_waiting_for_the_lock_is_kept(store_dir, monkeypatch):
    locked = store.locked

    @contextmanager
    def after_another_process(path):
        with locked(path):
            _client(NEW + 1).dump(str(store_dir))
            yield

    monkeypatch.setattr(store, "locked", after_another_process)
    auth.save_renewed_token(_client(NEW))
    fresh = garth.Client()
    fresh.load(str(store_dir))
    assert fresh.oauth2_token == _oauth2(NEW + 1)


def _password_login(monkeypatch, dump=None):
    """init_api with no usable stored token and a password login that succeeds."""

    class FakeGarmin:
        def __init__(self, **kwargs):
            self.garth = _client()
            if dump:
                self.garth.dump = dump

        def login(self, tokenstore=None):
            if tokenstore:
                raise FileNotFoundError(tokenstore)
            return None, None

    monkeypatch.setattr(auth, "Garmin", FakeGarmin)
    monkeypatch.setattr(auth, "get_credentials", lambda: ("a@example.com", "p"))
    return auth.init_api()


def test_password_login_saves_when_the_lock_is_held(store_dir, logged, monkeypatch):
    locked = store.locked
    monkeypatch.setattr(store, "locked", lambda path: locked(path, timeout_s=0))
    with locked(store_dir / "oauth2_token.json"):
        assert _password_login(monkeypatch) is not None
    fresh = garth.Client()
    fresh.load(str(store_dir))
    assert fresh.oauth2_token == _oauth2(NEW)
    assert "busy" in logged[0]


def test_password_login_saves_when_the_lock_file_cannot_be_opened(store_dir, logged, monkeypatch):
    (store_dir / "oauth2_token.json.lock").mkdir()
    assert _password_login(monkeypatch) is not None
    fresh = garth.Client()
    fresh.load(str(store_dir))
    assert fresh.oauth2_token == _oauth2(NEW)
    assert len(logged) == 1


def test_password_login_dump_error_is_unchanged(store_dir, monkeypatch):
    def refuse(path):
        raise PermissionError(path)

    with pytest.raises(PermissionError):
        _password_login(monkeypatch, dump=refuse)
