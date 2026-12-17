"""The MyWhoosh source against a fake HTTP object: login, the token's life, the activity list and the file.
No test reaches MyWhoosh; ids, tokens and URLs are synthetic."""

import base64
import itertools
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import requests

from pace import config
from pace.sync import mywhoosh, registry
from pace.sync.mywhoosh import (DOWNLOAD_URL, LIST_URL, LOGIN_URL, MAX_FILE_BYTES, MyWhooshSource, jwt_exp,
                                parse_duration)
from pace.sync.source import LoginStore, SessionInfo, SourceActivity, SourceError, SourceFile, login_hint

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
WINDOW = (NOW - timedelta(days=30), NOW)
WHOOSH_ID = "whoosh-1"
EMAIL, PASSWORD = "rider@example.com", "pw-123"
FIT = bytes(8) + b".FIT" + bytes(4)
FILE_URL = "https://bucket.example.com/r1.fit?X-Amz-Signature=SIG"
RIDE = SourceActivity("101", NOW - timedelta(days=1), 3600.0, ref="file-101")


def b64(claims: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()


def jwt(exp: datetime) -> str:
    """An unsigned JWT holding only `exp`."""
    return f"{b64({'alg': 'none'})}.{b64({'exp': int(exp.timestamp())})}."


TOKEN = jwt(NOW + timedelta(days=15))
OLD = jwt(NOW + timedelta(days=10))


@pytest.fixture(autouse=True)
def _home(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "PACE_HOME", tmp_path)


class Unexpected(BaseException):
    """A request nobody queued: a BaseException, so the source's transport guard cannot turn it into an error."""


class Resp:
    def __init__(self, status: int, body: Any = None) -> None:
        self.status_code = status
        self.body = body
        self.pulled = 0
        self.closed = False

    def json(self) -> Any:
        if not isinstance(self.body, (dict, list)):
            raise requests.exceptions.JSONDecodeError("Expecting value", "", 0)
        return self.body

    def iter_content(self, chunk_size: int = 1):
        body = self.body
        chunks = [body[i:i + 4] for i in range(0, len(body), 4)] if isinstance(body, bytes) else body
        for chunk in chunks:
            self.pulled += 1
            yield chunk

    def close(self) -> None:
        self.closed = True


@dataclass
class Sent:
    method: str
    url: str
    json: Any
    headers: dict
    timeout: float
    stream: bool
    redirects: bool


class Clock:
    def __init__(self, tick: float = 0.0) -> None:
        self.t, self.tick = 1000.0, tick

    def __call__(self) -> float:
        return self.t


class FakeHTTP:
    """Answers queued per URL (a Resp, or an exception to raise); records every request; an API request (a POST)
    advances `clock` by its tick, the file's time is in its chunks."""

    def __init__(self, answers: dict[str, list] | None = None, clock: Clock | None = None) -> None:
        self.answers = {url: list(queue) for url, queue in (answers or {}).items()}
        self.sent: list[Sent] = []
        self.clock = clock

    def queue(self, url: str, *answers: Any) -> None:
        self.answers.setdefault(url, []).extend(answers)

    def sent_to(self, url: str) -> list[Sent]:
        return [s for s in self.sent if s.url == url]

    def _answer(self, method: str, url: str, body: Any, headers: Any, timeout: Any, stream: bool,
                redirects: bool) -> Resp:
        self.sent.append(Sent(method, url, body, dict(headers or {}), timeout, stream, redirects))
        if self.clock and method == "POST":
            self.clock.t += self.clock.tick
        if not self.answers.get(url):
            raise Unexpected(f"{method} {url}")
        answer = self.answers[url].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def post(self, url, json=None, headers=None, timeout=None):
        return self._answer("POST", url, json, headers, timeout, False, True)

    def get(self, url, headers=None, timeout=None, stream=False, allow_redirects=True):
        return self._answer("GET", url, None, headers, timeout, stream, allow_redirects)


def ok_login(exp: datetime = NOW + timedelta(days=15)) -> Resp:
    return Resp(200, {"Success": True, "LoginType": 1, "Message": "Authentication Successful",
                      "WhooshId": WHOOSH_ID, "AccessToken": jwt(exp), "RefreshToken": "refresh-1"})


def trust() -> Resp:
    return Resp(200, {"Success": False, "LoginType": 6, "Message": "Device trust verification required."})


def in_use() -> Resp:
    return Resp(200, {"Success": False, "LoginType": 4, "Message": "You are already logged in from another device."})


def refused(message: str) -> Resp:
    return Resp(200, {"Success": False, "LoginType": 0, "Message": message})


def row(i: Any, start: str, **fields: Any) -> dict:
    """A listed ride; a field given as None is left out."""
    r = {"id": i, "activityFileId": f"file-{i}", "startDatetime": start, "rideDuration": "01:00:00.000",
         "title": "MyWhoosh - Zone 2", "routeName": "Al Ain", "sportType": "Cycling"}
    r.update(fields)
    return {k: v for k, v in r.items() if v is not None}


def page(rows: list, current: int = 1, total: int = 1) -> Resp:
    return Resp(200, {"error": None, "code": 200, "message": "Success",
                      "data": {"results": rows, "currentPage": current, "totalPages": total, "totalCount": 99}})


def make(http: FakeHTTP, *, said: list | None = None, asked: list | None = None, secrets: list | None = None,
         clock: Clock | None = None) -> MyWhooshSource:
    def ask(prompt: str) -> str:
        if asked is not None:
            asked.append(prompt)
        return EMAIL

    def ask_secret(prompt: str) -> str:
        if secrets is not None:
            secrets.append(prompt)
        return PASSWORD

    return MyWhooshSource(http, ask=ask, ask_secret=ask_secret, say=said.append if said is not None else lambda _: None,
                          now=lambda: NOW, clock=clock or Clock())


def saved(store: LoginStore, file: str) -> dict:
    data = store.read(file)
    assert data is not None, file
    return data


def logged_in(token: str = TOKEN, expires: datetime | None = NOW + timedelta(days=15),
              remembered: bool = True) -> LoginStore:
    store = LoginStore("mywhoosh")
    store.write("device.json", {"device_id": "device-1"})
    store.write("session.json", {"access_token": token, "whoosh_id": WHOOSH_ID,
                                 "expires_at": expires.isoformat() if expires else None})
    if remembered:
        store.write("credentials.json", {"email": EMAIL, "password": PASSWORD})
    return store


def test_registry_lists_the_builtin():
    src = registry.available()["mywhoosh"]
    assert isinstance(src, MyWhooshSource) and src.http.headers["User-Agent"] == "pace"


def test_login_saves_device_session_and_password():
    http = FakeHTTP({LOGIN_URL: [ok_login(exp=NOW + timedelta(days=15))]})
    said: list[str] = []
    src = make(http, said=said)
    store = LoginStore("mywhoosh")
    src.login(store, remember=True)
    body = http.sent[0].json
    device_id = saved(store, "device.json")["device_id"]
    assert (body["Platform"], body["Action"], body["DeviceId"]) == ("Android", 1001, device_id)
    assert (body["Username"], body["Password"], body["Authorization"]) == (EMAIL, PASSWORD, "")
    assert http.sent[0].headers["User-Agent"] == "pace"
    assert store.read("session.json") == {"access_token": TOKEN, "whoosh_id": WHOOSH_ID,
                                          "expires_at": (NOW + timedelta(days=15)).isoformat()}
    assert store.read("credentials.json") == {"email": EMAIL, "password": PASSWORD}
    assert said and not any(PASSWORD in s or TOKEN in s for s in said)
    http.queue(LOGIN_URL, ok_login())
    src.login(store, remember=False)
    assert store.read("credentials.json") is None
    assert http.sent[1].json["DeviceId"] == body["DeviceId"]  # the device id is made once
    assert http.sent[1].json["CorrelationId"] != body["CorrelationId"]


def test_device_trust_waits_and_retries_with_the_same_device():
    http = FakeHTTP({LOGIN_URL: [trust(), ok_login()]})
    asked: list[str] = []
    said: list[str] = []
    src = make(http, asked=asked, said=said)
    store = LoginStore("mywhoosh")
    src.login(store, remember=False)
    assert any("Enter" in p for p in asked) and any("emailed" in s for s in said)
    assert http.sent[0].json["DeviceId"] == http.sent[1].json["DeviceId"]
    asked.clear()
    http.queue(LOGIN_URL, trust(), trust(), trust())
    with pytest.raises(SourceError) as err:
        src.login(store, remember=False)
    assert err.value.status == "auth_required"
    assert sum("Enter" in p for p in asked) == 2  # no wait after the last try


def test_login_in_use_and_wrong_password():
    http = FakeHTTP({LOGIN_URL: [in_use()]})
    secrets: list[str] = []
    said: list[str] = []
    src = make(http, secrets=secrets, said=said)
    store = LoginStore("mywhoosh")
    with pytest.raises(SourceError) as err:
        src.login(store, remember=False)
    assert err.value.status == "in_use" and "after the ride" in err.value.message
    assert store.read("session.json") is None
    http.queue(LOGIN_URL, refused("Invalid credentials"), ok_login())
    secrets.clear()
    src.login(store, remember=False)  # asks for the password again, then succeeds
    assert len(secrets) == 2 and any("Invalid credentials" in s for s in said)
    http.queue(LOGIN_URL, refused("x"), refused("x"), refused("x"))
    secrets.clear()
    with pytest.raises(SourceError) as err:
        src.login(store, remember=False)
    assert err.value.status == "auth_required" and len(secrets) == 3  # no prompt after the last try


def test_session_info():
    http = FakeHTTP({LOGIN_URL: [ok_login(exp=NOW + timedelta(days=15))]})
    src = make(http)
    store = LoginStore("mywhoosh")
    assert src.session(store) == SessionInfo(False, False, None)
    src.login(store, remember=True)
    assert src.session(store) == SessionInfo(True, True, NOW + timedelta(days=15))
    assert http.sent_to(LIST_URL) == []


@pytest.mark.parametrize("left,remembered,login_answer,expect", [
    (timedelta(days=10), True, None, "old"),
    (timedelta(days=1), True, "ok", "new"),
    # a renewal: in use, a transport or HTTP error, or an answer of unknown shape keeps the old token; a refusal
    # (a wrong password, device trust) asks for a login at once
    (timedelta(days=1), True, "in_use", "old"),
    (timedelta(days=1), True, "http_500", "old"),
    (timedelta(days=1), True, "down", "old"),
    (timedelta(days=1), True, "odd", "old"),
    (timedelta(days=1), True, "trust", SourceError("auth_required", "")),
    (timedelta(days=1), True, "refused", SourceError("auth_required", "")),
    (timedelta(days=1), False, None, "old"),
    (timedelta(minutes=30), True, "ok", "new"),
    (timedelta(minutes=30), True, "in_use", SourceError("in_use", "")),
    (timedelta(minutes=30), True, "trust", SourceError("auth_required", "")),
    (timedelta(minutes=30), True, "refused", SourceError("auth_required", "")),
    (-timedelta(days=1), False, None, SourceError("auth_required", "")),
])
def test_token_reuse_renewal_and_expiry(left, remembered, login_answer, expect):
    old = jwt(NOW + left)
    store = logged_in(token=old, expires=NOW + left, remembered=remembered)
    answers = {"ok": ok_login, "in_use": in_use, "trust": trust, "refused": lambda: refused("Invalid credentials"),
               "odd": lambda: Resp(200, {"Message": "Maintenance"}),  # no `Success: false`: not a refusal
               "http_500": lambda: Resp(500, {}), "down": lambda: requests.ConnectionError("no route")}
    http = FakeHTTP({LIST_URL: [page([])]})
    if login_answer:
        http.queue(LOGIN_URL, answers[login_answer]())
    src = make(http)
    if isinstance(expect, SourceError):
        with pytest.raises(SourceError) as err:
            src.list(store, *WINDOW, 100)
        assert err.value.status == expect.status and http.sent_to(LIST_URL) == []
        if expect.status == "auth_required":
            assert err.value.hint == login_hint("mywhoosh")
    else:
        src.list(store, *WINDOW, 100)
        used = TOKEN if expect == "new" else old
        assert http.sent_to(LIST_URL)[0].headers["Authorization"] == f"Bearer {used}"
        assert saved(store, "session.json")["access_token"] == used
    assert len(http.sent_to(LOGIN_URL)) == (1 if login_answer else 0)
    if login_answer:  # the unattended login sends the stored device and the remembered email and password
        body = http.sent_to(LOGIN_URL)[0].json
        assert (body["DeviceId"], body["Username"], body["Password"]) == ("device-1", EMAIL, PASSWORD)
    forgotten = login_answer in ("trust", "refused")  # a refusal forgets the password; in use keeps it
    assert (store.read("credentials.json") is None) == (forgotten or not remembered)


def test_a_failed_renewal_waits_for_the_next_run():
    store = logged_in(token=OLD, expires=NOW + timedelta(days=1))
    http = FakeHTTP({LOGIN_URL: [in_use()], LIST_URL: [page([])], DOWNLOAD_URL: [Resp(200, {"data": FILE_URL})],
                     FILE_URL: [Resp(200, FIT)]})
    src = make(http)
    src.list(store, *WINDOW, 100)
    src.download(store, RIDE, 100)
    assert len(http.sent_to(LOGIN_URL)) == 1  # one login per run, not one per call
    assert http.sent_to(DOWNLOAD_URL)[0].headers["Authorization"] == f"Bearer {OLD}"
    http.queue(LOGIN_URL, ok_login())
    http.queue(LIST_URL, page([]))
    make(http).list(store, *WINDOW, 100)  # the next run: a new instance tries again
    assert len(http.sent_to(LOGIN_URL)) == 2
    assert http.sent_to(LIST_URL)[-1].headers["Authorization"] == f"Bearer {TOKEN}"


def test_a_refused_remembered_login_is_forgotten():
    # a wrong password on the login after expiry: auth_required with the hint, and nothing to retry next run
    store = logged_in(token=OLD, expires=NOW - timedelta(days=1))
    http = FakeHTTP({LOGIN_URL: [refused("Invalid credentials")]})
    with pytest.raises(SourceError) as err:
        make(http).list(store, *WINDOW, 100)
    assert err.value.status == "auth_required" and err.value.hint == login_hint("mywhoosh")
    assert "forgot" in err.value.message and PASSWORD not in err.value.message
    assert store.read("credentials.json") is None and store.read("device.json") is not None
    with pytest.raises(SourceError) as err:
        make(http).list(store, *WINDOW, 100)  # the next run
    assert err.value.status == "auth_required" and len(http.sent_to(LOGIN_URL)) == 1
    # device trust on a renewal: auth_required at once, so the athlete hears it now, and the password is forgotten
    store = logged_in(token=OLD, expires=NOW + timedelta(days=1))
    http = FakeHTTP({LOGIN_URL: [trust()], LIST_URL: [page([])]})
    with pytest.raises(SourceError) as err:
        make(http).list(store, *WINDOW, 100)
    assert err.value.status == "auth_required" and err.value.hint == login_hint("mywhoosh")
    assert "forgot" in err.value.message and http.sent_to(LIST_URL) == []
    assert store.read("credentials.json") is None
    make(http).list(store, *WINDOW, 100)  # the next run: the old token serves until it expires, no new login
    assert http.sent_to(LIST_URL)[0].headers["Authorization"] == f"Bearer {OLD}"
    assert len(http.sent_to(LOGIN_URL)) == 1
    # device trust on the login after a 401
    store = logged_in(token=OLD, expires=NOW + timedelta(days=10))
    http = FakeHTTP({LIST_URL: [Resp(401, {})], LOGIN_URL: [trust()]})
    with pytest.raises(SourceError) as err:
        make(http).list(store, *WINDOW, 100)
    assert err.value.status == "auth_required" and err.value.hint == login_hint("mywhoosh")
    assert store.read("credentials.json") is None
    # an answer that is no refusal (no `Success: false`) keeps the password
    store = logged_in(token=OLD, expires=NOW - timedelta(days=1))
    http = FakeHTTP({LOGIN_URL: [Resp(200, {"Message": "Maintenance"})]})
    with pytest.raises(SourceError) as err:
        make(http).list(store, *WINDOW, 100)
    assert err.value.status == "auth_required" and store.read("credentials.json") is not None


def test_a_token_without_expiry_is_used():
    store = logged_in(expires=None)
    http = FakeHTTP({LIST_URL: [page([])]})
    make(http).list(store, *WINDOW, 100)
    assert http.sent_to(LIST_URL)[0].headers["Authorization"] == f"Bearer {TOKEN}" and http.sent_to(LOGIN_URL) == []


def test_not_logged_in():
    http = FakeHTTP()
    src = make(http)
    store = LoginStore("mywhoosh")
    for call in (lambda: src.list(store, NOW - timedelta(days=30), NOW, 100), lambda: src.download(store, RIDE, 100)):
        with pytest.raises(SourceError) as err:
            call()
        assert err.value.status == "not_logged_in" and err.value.hint == login_hint("mywhoosh")
    assert http.sent == []


def test_list_pages_parses_and_skips():
    store = logged_in()
    inside = [row(101 + d, f"2026-12-{15 - d}T16:52:56.000Z") for d in range(6)]
    del inside[5]["activityFileId"]
    http = FakeHTTP({LIST_URL: [page(inside, 1, 3), page([row(201, "2026-11-10T10:00:00Z")], 2, 3),
                                page([row(301, "2026-11-01T10:00:00Z")], 3, 3)]})
    listing = make(http).list(store, NOW - timedelta(days=30), NOW, 100)
    assert len(http.sent_to(LIST_URL)) == 2
    assert http.sent_to(LIST_URL)[0].json == {"page": 1, "limit": 20, "sortDate": "DESC"}
    assert http.sent_to(LIST_URL)[1].json["page"] == 2
    assert http.sent_to(LIST_URL)[0].headers["Authorization"] == f"Bearer {TOKEN}"
    assert [a.source_id for a in listing.activities] == ["101", "102", "103", "104", "105"]
    first = listing.activities[0]
    assert (first.source_id, first.ref, first.duration_s) == ("101", "file-101", 3600.0)
    assert first.start == datetime(2026, 12, 15, 16, 52, 56, tzinfo=UTC) and first.title == "MyWhoosh - Zone 2"
    assert first.sport == "Cycling"
    assert listing.skipped == 1


def test_list_bad_rows_title_fallback_and_paging_bounds(monkeypatch):
    store = logged_in()
    rows = [row(1, "2026-12-15T10:00:00Z", title=None),  # the route names it
            row(2, "2026-12-17T10:00:00Z"),  # after the window: dropped, not counted
            row(3, "2026-12-15T09:00:00Z", id=None),
            row(4, "yesterday"),
            row(5, "2026-12-14T10:00:00"),  # no time zone
            row(6, "2026-12-14T10:00:00Z", rideDuration="1:2:3"),
            row(True, "2026-12-14T10:00:00Z"),
            "not a row"]
    http = FakeHTTP({LIST_URL: [page(rows, 1, 5), page([], 2, 5)]})
    listing = make(http).list(store, *WINDOW, 100)
    assert [(a.source_id, a.title) for a in listing.activities] == [("1", "Al Ain")]
    assert listing.skipped == 6 and len(http.sent_to(LIST_URL)) == 2  # the empty page ends the paging
    monkeypatch.setattr(mywhoosh, "MAX_PAGES", 3)  # a server that never runs out of pages
    http.queue(LIST_URL, *[page([row(10 + i, "2026-12-15T10:00:00Z")], 1, 99) for i in range(4)])
    listing = make(http).list(store, *WINDOW, 100)
    assert len(listing.activities) == 3 and len(http.sent_to(LIST_URL)) == 5
    http.queue(LIST_URL, Resp(200, {"error": "x", "data": None}))
    with pytest.raises(SourceError) as err:
        make(http).list(store, *WINDOW, 100)
    assert err.value.status == "error"


def test_list_counts_only_rows_that_may_be_in_the_window():
    store = logged_in()
    rows = [row(1, "2026-12-15T10:00:00Z"),
            row(2, "2026-12-18T10:00:00Z", rideDuration="bad"),  # after the window: not counted
            row(3, "0001-01-01T00:00:00+01:00"),  # out of the datetime range: an unknown start, counted
            row(4, "2026-11-01T10:00:00Z", rideDuration="bad")]  # before the window: not counted, ends the paging
    http = FakeHTTP({LIST_URL: [page(rows, 1, 3)]})
    listing = make(http).list(store, *WINDOW, 100)
    assert [a.source_id for a in listing.activities] == ["1"] and listing.skipped == 1
    assert len(http.sent_to(LIST_URL)) == 1


def test_401_logs_in_again_once():
    store = logged_in(token=OLD, expires=NOW + timedelta(days=10))
    http = FakeHTTP({LIST_URL: [Resp(401, {}), page([row(1, "2026-12-15T10:00:00Z")])], LOGIN_URL: [ok_login()]})
    src = make(http)
    assert len(src.list(store, *WINDOW, 100).activities) == 1
    assert [s.headers["Authorization"] for s in http.sent_to(LIST_URL)] == [f"Bearer {OLD}", f"Bearer {TOKEN}"]
    http.queue(LIST_URL, Resp(401, {}), Resp(401, {}))
    http.queue(LOGIN_URL, ok_login())
    with pytest.raises(SourceError) as err:
        src.list(store, *WINDOW, 100)
    assert err.value.status == "auth_required" and len(http.sent_to(LOGIN_URL)) == 2
    http.queue(DOWNLOAD_URL, Resp(401, {}), Resp(200, {"data": FILE_URL}))
    http.queue(LOGIN_URL, ok_login())
    http.queue(FILE_URL, Resp(200, FIT))
    assert src.download(store, RIDE, 100) == SourceFile(FIT, "fit")
    store.delete("credentials.json")  # not remembered: no login
    http.queue(LIST_URL, Resp(401, {}))
    with pytest.raises(SourceError) as err:
        src.list(store, *WINDOW, 100)
    assert err.value.status == "auth_required" and err.value.hint == login_hint("mywhoosh")
    assert len(http.sent_to(LOGIN_URL)) == 3


def test_download():
    store = logged_in()
    http = FakeHTTP({DOWNLOAD_URL: [Resp(200, {"data": FILE_URL})], FILE_URL: [Resp(200, FIT)]})
    src = make(http)
    f = src.download(store, RIDE, 100)
    post, get = http.sent[-2], http.sent[-1]
    assert post.json == {"key": WHOOSH_ID, "fileId": "file-101"} and post.headers["Authorization"] == f"Bearer {TOKEN}"
    assert "Authorization" not in get.headers and get.timeout == 60 and get.stream
    assert get.headers["User-Agent"] == "pace"
    assert f == SourceFile(FIT, "fit")
    http.queue(DOWNLOAD_URL, Resp(200, {"data": None}))
    with pytest.raises(SourceError) as err:
        src.download(store, RIDE, 100)
    assert err.value.status == "error" and "not ready" in err.value.message
    forbidden = Resp(403, b"<Error>AccessDenied</Error>")
    http.queue(DOWNLOAD_URL, Resp(200, {"data": FILE_URL}))
    http.queue(FILE_URL, forbidden)
    with pytest.raises(SourceError) as err:
        src.download(store, RIDE, 100)
    assert err.value.status == "error" and "403" in err.value.message and forbidden.closed
    http.queue(DOWNLOAD_URL, Resp(500, {}))
    with pytest.raises(SourceError) as err:
        src.download(store, RIDE, 100)
    assert err.value.message == "MyWhoosh answered HTTP 500."
    sent = len(http.sent)
    with pytest.raises(SourceError) as err:
        src.download(store, SourceActivity("102", NOW, 60.0), 100)  # no file id
    assert err.value.status == "error" and len(http.sent) == sent


def test_errors_never_carry_urls_or_secrets():
    secret_url = "https://bucket.s3.amazonaws.com/f.fit?X-Amz-Signature=SECRET"
    store = logged_in()
    http = FakeHTTP({DOWNLOAD_URL: [Resp(200, {"data": secret_url})],
                     secret_url: [requests.ConnectionError(f"Max retries exceeded with url: {secret_url}")]})
    with pytest.raises(SourceError) as err:
        make(http).download(store, RIDE, 100)
    assert "SECRET" not in err.value.message and "http" not in err.value.message
    assert err.value.message == "MyWhoosh did not answer (ConnectionError)."
    assert err.value.__cause__ is None and err.value.__suppress_context__  # a traceback shows no chained text
    store = logged_in(token=OLD, expires=NOW - timedelta(days=1))  # expired: the run logs in again
    http.queue(LOGIN_URL, requests.Timeout(f"Read timed out: Password={PASSWORD} token={TOKEN}"))
    with pytest.raises(SourceError) as err:
        make(http).list(store, *WINDOW, 100)
    assert err.value.status == "error" and PASSWORD not in str(err.value) and TOKEN not in str(err.value)
    assert store.read("credentials.json") is not None  # a transport failure forgets nothing
    said: list[str] = []
    http.queue(LOGIN_URL, requests.Timeout(f"Read timed out: Password={PASSWORD}"))
    with pytest.raises(SourceError) as err:
        make(http, said=said).login(LoginStore("mywhoosh"), remember=True)
    assert PASSWORD not in err.value.message and not any(PASSWORD in s for s in said)
    said.clear()  # MyWhoosh echoing the email: that word is dropped from what is said and raised
    http.queue(LOGIN_URL, refused(f"No account for {EMAIL}."), refused(f"<{EMAIL}>"), refused("x"))
    with pytest.raises(SourceError):
        make(http, said=said).login(LoginStore("mywhoosh"), remember=False)
    assert any("No account for" in s for s in said) and not any("@" in s for s in said)
    store = logged_in(token=OLD, expires=NOW - timedelta(days=1))
    http.queue(LOGIN_URL, refused(f"Blocked: {EMAIL}"))
    with pytest.raises(SourceError) as err:
        make(http).list(store, *WINDOW, 100)
    assert "Blocked:" in err.value.message and "@" not in err.value.message
    http.queue(LOGIN_URL, Resp(200, b"<html>Password=pw-123</html>"))
    with pytest.raises(SourceError) as err:
        make(http, said=said).login(LoginStore("mywhoosh"), remember=True)
    assert PASSWORD not in err.value.message and not any(PASSWORD in s for s in said)


def test_timeouts_are_capped_by_the_time_left():
    store = logged_in()
    http = FakeHTTP({LIST_URL: [page([]), page([])]})
    src = make(http)
    src.list(store, *WINDOW, 5)
    assert http.sent_to(LIST_URL)[0].timeout == 5
    src.list(store, *WINDOW, 100)
    assert http.sent_to(LIST_URL)[-1].timeout == 30
    with pytest.raises(SourceError) as err:
        src.list(store, *WINDOW, 0)
    assert err.value.message == "MyWhoosh did not answer in time." and len(http.sent) == 2


def test_timeout_is_a_deadline_for_the_whole_call():
    store = logged_in()
    clock = Clock(tick=8)
    http = FakeHTTP({DOWNLOAD_URL: [Resp(200, {"data": FILE_URL})], FILE_URL: [Resp(200, FIT)]}, clock)
    src = make(http, clock=clock)
    src.download(store, RIDE, 12)
    post, get = http.sent[-2], http.sent[-1]
    assert post.timeout == 12 and get.timeout <= 4
    clock.tick = 13  # past the deadline before the GET
    http.queue(DOWNLOAD_URL, Resp(200, {"data": FILE_URL}))
    with pytest.raises(SourceError) as err:
        src.download(store, RIDE, 12)
    assert err.value.status == "error" and "in time" in err.value.message and len(http.sent_to(FILE_URL)) == 1

    def trickle():
        while True:
            clock.t += 5
            yield b"x"

    clock.tick = 0
    slow = Resp(200, trickle())
    http.queue(DOWNLOAD_URL, Resp(200, {"data": FILE_URL}))
    http.queue(FILE_URL, slow)
    with pytest.raises(SourceError) as err:
        src.download(store, RIDE, 12)
    assert "in time" in err.value.message and slow.closed and slow.pulled == 3


def test_file_limits():
    store = logged_in()
    plain = "http://bucket.example.com/r1.fit?X-Amz-Signature=SIG"
    http = FakeHTTP({DOWNLOAD_URL: [Resp(200, {"data": plain})]})
    src = make(http)
    with pytest.raises(SourceError) as err:
        src.download(store, RIDE, 100)
    assert err.value.status == "error" and "SIG" not in err.value.message and http.sent_to(plain) == []
    endless = Resp(200, itertools.repeat(bytes(2**20)))
    http.queue(DOWNLOAD_URL, Resp(200, {"data": FILE_URL}))
    http.queue(FILE_URL, endless)
    with pytest.raises(SourceError) as err:
        src.download(store, RIDE, 100)
    assert err.value.status == "error" and "50 MB" in err.value.message
    assert endless.closed and endless.pulled == MAX_FILE_BYTES // 2**20 + 1  # stopped at the limit


def test_the_file_link_is_never_followed_elsewhere():
    store = logged_in()
    moved = Resp(302, b"")
    http = FakeHTTP({DOWNLOAD_URL: [Resp(200, {"data": FILE_URL})], FILE_URL: [moved]})
    with pytest.raises(SourceError) as err:
        make(http).download(store, RIDE, 100)
    assert err.value.status == "error" and "302" in err.value.message and "SIG" not in err.value.message
    assert moved.closed and http.sent_to(FILE_URL)[0].redirects is False


def test_logout_keeps_the_device():
    http = FakeHTTP({LOGIN_URL: [ok_login()]})
    src = make(http)
    store = LoginStore("mywhoosh")
    src.login(store, remember=True)
    assert sorted(src.logout(store)) == ["credentials.json", "session.json"]
    assert store.read("device.json") is not None and src.logout(store) == []
    assert src.session(store) == SessionInfo(False, False, None)


@pytest.mark.parametrize("text,seconds", [
    ("01:00:00.000", 3600.0), ("1:02:03", 3723.0), ("00:00:01.5", 1.5), ("26:00:00", 93600.0),
    ("1:2:3", None), ("01:60:00", None), ("01:00", None), (" 01:00:00", None), ("", None), (3600, None),
    (None, None), ("١:٠٠:٠٠", None),
])
def test_parse_duration(text, seconds):
    assert parse_duration(text) == seconds


def test_jwt_exp_reads_the_claim_without_checking_it():
    assert jwt_exp(TOKEN) == NOW + timedelta(days=15)
    for bad in ("", "x", "a.!!!.c", f"a.{b64({'exp': 'soon'})}.", f"a.{b64({'exp': 1e30})}.", f"a.{b64([1])}.",
                f"a.{b64({'sub': 'r1'})}.", f"a.{b64({'exp': True})}."):
        assert jwt_exp(bad) is None
