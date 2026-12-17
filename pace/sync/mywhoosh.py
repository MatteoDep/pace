"""The built-in MyWhoosh source, over MyWhoosh's private, undocumented API (spec: MyWhoosh private API).

Secrets stay out of every message: errors carry fixed text, an HTTP status or an exception class name, never
an exception's text, a response body, a URL, a token or the password; one raised while handling another is
raised `from None`, so a traceback shows no chained text either. Only `login` prints: prompts and outcomes.
"""

import base64
import builtins
import json
import re
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from getpass import getpass
from typing import Any
from urllib.parse import urlsplit

import requests

from pace.sync.source import (MAX_FILE_BYTES, Listing, LoginStore, SessionInfo, SourceActivity, SourceError,
                              SourceFile, login_hint)

LOGIN_URL = "https://services.mywhoosh.com/http-service/api/login"
LIST_URL = "https://service14.mywhoosh.com/v2/rider/profile/activities"
DOWNLOAD_URL = "https://service14.mywhoosh.com/v2/rider/profile/download-activity-file"
API_TIMEOUT_S = 30.0
FILE_TIMEOUT_S = 60.0
FRESH = timedelta(hours=1)  # a token valid longer than this is used as is...
RENEW = timedelta(days=2)  # ...and renewed with a remembered password once it expires within this
PAGE_LIMIT = 20  # the server ignores it today: paging follows totalPages
MAX_PAGES = 100
LOGIN_TRIES = 3
CHUNK_BYTES = 8 * 1024  # small, so the deadline check between chunks bites soon
USER_AGENT = "pace"

_LOGGED_IN, _IN_USE, _DEVICE_TRUST = 1, 4, 6  # LoginType answers
_DURATION = re.compile(r"([0-9]{1,2}):([0-5][0-9]):([0-5][0-9](?:\.[0-9]+)?)")
_LATE = "MyWhoosh did not answer in time."
_IN_USE_LOGIN = "MyWhoosh reports the account in use, a ride in progress: log in again after the ride."
_IN_USE_RUN = "MyWhoosh reports the account in use, a ride in progress: the next run tries again."


def parse_duration(text: Any) -> float | None:
    """Seconds in "HH:MM:SS.mmm" ("H:MM:SS" too, the fraction optional, hours past 24 allowed), else None."""
    m = _DURATION.fullmatch(text) if isinstance(text, str) else None
    if m is None:
        return None
    hours, minutes, seconds = m.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def jwt_exp(token: str) -> datetime | None:
    """The token's `exp` claim, read without checking the signature: it only says when to log in again."""
    try:
        payload = token.split(".")[1]
        exp = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"]
        if isinstance(exp, bool) or not isinstance(exp, (int, float)):
            return None
        return datetime.fromtimestamp(exp, UTC)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def _time(value: Any) -> datetime | None:
    """An ISO time with its zone, in UTC; None for anything else (a time without a zone is ambiguous)."""
    if not isinstance(value, str):
        return None
    try:
        t = datetime.fromisoformat(value)
        return t.astimezone(UTC) if t.tzinfo is not None else None
    except (ValueError, OverflowError):  # OverflowError: a zone shifting it past the datetime range
        return None


def _id(value: Any) -> str | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return value if isinstance(value, str) and value.strip() else None


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _start(row: Any) -> datetime | None:
    return _time(row.get("startDatetime")) if isinstance(row, dict) else None


def _ride(row: dict, start: datetime) -> SourceActivity | None:
    """The listed ride starting at `start`, or None when the row lacks what matching and the download need."""
    source_id, ref = _id(row.get("id")), _id(row.get("activityFileId"))
    duration = parse_duration(row.get("rideDuration"))
    if source_id is None or ref is None or duration is None:
        return None
    return SourceActivity(source_id, start, duration, title=_text(row.get("title")) or _text(row.get("routeName")),
                          sport=_text(row.get("sportType")), ref=ref)


def _more_pages(data: dict, page: int) -> bool:
    total, current = data.get("totalPages"), data.get("currentPage")
    if type(total) is not int:
        return False
    return (current if type(current) is int else page) < total


def _login_kind(answer: dict) -> str:
    login_type = answer.get("LoginType")
    if answer.get("Success") is True and login_type == _LOGGED_IN:
        return "ok"
    if login_type == _IN_USE:
        return "in_use"
    return "trust" if login_type == _DEVICE_TRUST else "refused"


def _said(answer: dict) -> str:
    """MyWhoosh's own short status text (never the raw body): printable, without any word holding an `@` (an
    echoed email), capped."""
    text = answer.get("Message")
    text = "".join(c for c in text if c.isprintable()) if isinstance(text, str) else ""
    return " ".join(word for word in text.split() if "@" not in word)[:200] or "no reason given"


def _saved_session(store: LoginStore) -> dict | None:
    sess = store.read("session.json")
    if isinstance(sess, dict) and _text(sess.get("access_token")) and _id(sess.get("whoosh_id")):
        return sess
    return None


def _credentials(store: LoginStore) -> tuple[str, str] | None:
    creds = store.read("credentials.json")
    if isinstance(creds, dict) and _text(creds.get("email")) and _text(creds.get("password")):
        return creds["email"], creds["password"]
    return None


def _json(resp: Any) -> dict:
    if not 200 <= resp.status_code < 300:
        raise SourceError("error", f"MyWhoosh answered HTTP {resp.status_code}.")
    try:
        body = resp.json()
    except ValueError:
        raise SourceError("error", "MyWhoosh answered with something that is not JSON.") from None
    if not isinstance(body, dict):
        raise SourceError("error", "MyWhoosh answered with something unexpected.")
    return body


@contextmanager
def _transport() -> Iterator[None]:
    """Any failure of the HTTP layer becomes an error naming only the exception class: its text may hold the
    signed URL or the password."""
    try:
        yield
    except SourceError:
        raise
    except Exception as exc:  # noqa: BLE001 -- whatever the HTTP layer raises is a transport failure
        raise SourceError("error", f"MyWhoosh did not answer ({type(exc).__name__}).") from None


class _Refused(SourceError):
    """MyWhoosh refused the remembered login (a wrong password or device trust): only a new login by the athlete
    helps, so even a renewal with a still valid token says so at once."""


def _default_http() -> requests.Session:
    http = requests.Session()
    http.headers["User-Agent"] = USER_AGENT
    return http


@dataclass
class _Call:
    """One `list` or `download` call: the deadline of all its requests, the session it uses, and whether it
    already logged in again after a 401."""

    store: LoginStore
    deadline: float
    sess: dict
    relogged: bool = False


class MyWhooshSource:
    """MyWhoosh rides through the athlete's account (spec: MyWhoosh source). Login dir: `device.json` (kept by
    logout), `session.json`, and `credentials.json` only with `--remember`."""

    name = "mywhoosh"
    title = "MyWhoosh"

    def __init__(self, http: Any = None, ask: Callable[[str], str] = input,
                 ask_secret: Callable[[str], str] = getpass, say: Callable[[str], None] = print,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC),
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.http = http if http is not None else _default_http()
        self.ask = ask
        self.ask_secret = ask_secret
        self.say = say
        self.now = now
        self.clock = clock
        self._renew_later = False  # a renewal failed: the next run (a new instance) tries again

    # the Source interface

    def login(self, store: LoginStore, remember: bool) -> None:
        device_id = self._device(store)
        email = self.ask("MyWhoosh email: ").strip()
        password = self.ask_secret("MyWhoosh password: ")
        for tries_left in range(LOGIN_TRIES - 1, -1, -1):
            answer = self._login_answer(email, password, device_id, None)
            kind = _login_kind(answer)
            if kind == "ok":
                self._logged_in(store, answer, email, password, remember)
                return
            if kind == "in_use":
                raise SourceError("in_use", _IN_USE_LOGIN)
            if kind == "trust":
                self.say("MyWhoosh emailed the account a device approval for pace.")
                if tries_left:
                    self.ask("Approve it, then press Enter to try again: ")
            else:
                self.say(f"MyWhoosh refused the login: {_said(answer)}")
                if tries_left:
                    password = self.ask_secret("MyWhoosh password: ")
        raise SourceError("auth_required", f"MyWhoosh did not log in after {LOGIN_TRIES} tries.")

    def session(self, store: LoginStore) -> SessionInfo:
        sess = _saved_session(store)
        expires_at = _time(sess.get("expires_at")) if sess else None
        return SessionInfo(sess is not None, _credentials(store) is not None, expires_at)

    def list(self, store: LoginStore, start: datetime, end: datetime, timeout_s: float) -> Listing:
        """The rides starting in [start, end), in MyWhoosh's order (newest first). A row whose start is unknown, or
        inside the window but lacking what a ride needs, is skipped and counted; rows outside it are dropped."""
        call = self._call(store, timeout_s)
        rides = []
        skipped = 0
        for page in range(1, MAX_PAGES + 1):
            data = self._api(call, LIST_URL, {"page": page, "limit": PAGE_LIMIT, "sortDate": "DESC"}).get("data")
            rows = data.get("results") if isinstance(data, dict) else None
            if not isinstance(data, dict) or not isinstance(rows, builtins.list):
                raise SourceError("error", "MyWhoosh answered without an activity list.")
            oldest = None
            for row in rows:
                begins = _start(row)
                if begins is None:
                    skipped += 1
                    continue
                oldest = begins if oldest is None else min(oldest, begins)
                if not start <= begins < end:
                    continue
                ride = _ride(row, begins)
                if ride is None:
                    skipped += 1
                else:
                    rides.append(ride)
            if not rows or (oldest is not None and oldest < start) or not _more_pages(data, page):
                break
        return Listing(rides, skipped)

    def download(self, store: LoginStore, activity: SourceActivity, timeout_s: float) -> SourceFile:
        if not activity.ref:
            raise SourceError("error", "This MyWhoosh ride has no file id.")
        call = self._call(store, timeout_s)
        url = self._api(call, DOWNLOAD_URL, {"key": call.sess["whoosh_id"], "fileId": activity.ref}).get("data")
        if not isinstance(url, str) or not url:
            raise SourceError("error", "The MyWhoosh file is not ready yet.")
        try:
            parts = urlsplit(url)
        except ValueError:
            parts = None
        if parts is None or parts.scheme != "https" or not parts.hostname:
            raise SourceError("error", "MyWhoosh gave a file link that is not https.")
        return SourceFile(self._fetch(url, call.deadline), "fit")

    def logout(self, store: LoginStore) -> builtins.list[str]:
        """Drops the session and the remembered password; the device id stays, so no new device approval."""
        return [file for file in ("session.json", "credentials.json") if store.delete(file)]

    # login

    def _device(self, store: LoginStore) -> str:
        """The DeviceId MyWhoosh trusts once the athlete approved it: made once, then kept."""
        device = store.read("device.json")
        device_id = _text(device.get("device_id")) if isinstance(device, dict) else None
        if device_id is None:
            device_id = str(uuid.uuid4())
            store.write("device.json", {"device_id": device_id})
        return device_id

    def _login_answer(self, email: str, password: str, device_id: str, deadline: float | None) -> dict:
        body = {"Username": email, "Password": password, "Platform": "Android", "Action": 1001,
                "CorrelationId": str(uuid.uuid4()), "DeviceId": device_id, "Authorization": ""}
        return _json(self._post(LOGIN_URL, body, deadline))

    def _save_session(self, store: LoginStore, answer: dict) -> dict:
        token, whoosh_id = _text(answer.get("AccessToken")), answer.get("WhooshId")
        if token is None or _id(whoosh_id) is None:
            raise SourceError("error", "MyWhoosh logged in but gave no token.")
        expires_at = jwt_exp(token)
        sess = {"access_token": token, "whoosh_id": whoosh_id,
                "expires_at": expires_at.isoformat() if expires_at else None}
        store.write("session.json", sess)
        return sess

    def _logged_in(self, store: LoginStore, answer: dict, email: str, password: str, remember: bool) -> None:
        sess = self._save_session(store, answer)
        expires_at = _time(sess["expires_at"])
        until = f"until {expires_at:%Y-%m-%d}" if expires_at else "with no known expiry"
        self.say(f"Logged in to MyWhoosh, {until}.")
        if remember:
            store.write("credentials.json", {"email": email, "password": password})
            self.say(f"The password is kept in {store.path}, so pace logs in again by itself.")
        else:
            store.delete("credentials.json")
            self.say("The password is not kept: log in again when the login expires.")

    def _relogin(self, store: LoginStore, creds: tuple[str, str], deadline: float) -> dict:
        """A new login with the remembered password, inside a run (no prompts). A refusal (a wrong password, any
        `Success: false` but in use, or device trust) forgets the password, so later runs neither retry it (the
        account could lock) nor trigger a device approval email each time."""
        answer = self._login_answer(*creds, self._device(store), deadline)
        kind = _login_kind(answer)
        if kind == "ok":
            return self._save_session(store, answer)
        if kind == "in_use":
            raise SourceError("in_use", _IN_USE_RUN)
        if kind == "trust" or answer.get("Success") is False:
            store.delete("credentials.json")
            raise _Refused("auth_required", f"MyWhoosh refused the remembered login ({_said(answer)}), "
                              "so pace forgot the password: log in again.", login_hint(self.name))
        raise SourceError("auth_required", f"MyWhoosh did not accept the remembered login ({_said(answer)}).",
                          login_hint(self.name))

    # list and download

    def _call(self, store: LoginStore, timeout_s: float) -> _Call:
        deadline = self.clock() + timeout_s
        return _Call(store, deadline, self._usable_session(store, deadline))

    def _usable_session(self, store: LoginStore, deadline: float) -> dict:
        """The saved session, renewed or replaced per its expiry (spec: MyWhoosh source, session before a run)."""
        sess = _saved_session(store)
        if sess is None:
            raise SourceError("not_logged_in", "Not logged in to MyWhoosh.", login_hint(self.name))
        expires_at = _time(sess.get("expires_at"))
        left = expires_at - self.now() if expires_at else None
        if left is None or left > RENEW:
            return sess
        creds = _credentials(store)
        if left > FRESH:
            if creds is None or self._renew_later:
                return sess
            try:
                return self._relogin(store, creds, deadline)
            except _Refused:  # the athlete must log in again: say it now, not when the token runs out
                raise
            except SourceError:  # in use, no answer or an unknown one: the old token still works, the next run renews
                self._renew_later = True
                return sess
        if creds is None:
            raise SourceError("auth_required", "The MyWhoosh login has expired.", login_hint(self.name))
        return self._relogin(store, creds, deadline)

    def _api(self, call: _Call, url: str, body: dict) -> dict:
        """POST with the session's token; after a 401, one new login with the remembered password and a retry."""
        while True:
            resp = self._post(url, body, call.deadline, call.sess["access_token"])
            if resp.status_code != 401:
                return _json(resp)
            creds = _credentials(call.store)
            if call.relogged or creds is None:
                raise SourceError("auth_required", "MyWhoosh refused the saved login.", login_hint(self.name))
            call.relogged = True
            call.sess = self._relogin(call.store, creds, call.deadline)

    def _timeout(self, limit: float, deadline: float | None) -> float:
        """The request's timeout: its own limit, capped by the call's time left."""
        if deadline is None:
            return limit
        left = deadline - self.clock()
        if left <= 0:
            raise SourceError("error", _LATE)
        return min(limit, left)

    def _post(self, url: str, body: dict, deadline: float | None, token: str | None = None) -> Any:
        headers = {"User-Agent": USER_AGENT}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        with _transport():
            return self.http.post(url, json=body, headers=headers, timeout=self._timeout(API_TIMEOUT_S, deadline))

    def _fetch(self, url: str, deadline: float) -> bytes:
        """The file at the signed URL, with no Bearer header: streamed, at most MAX_FILE_BYTES, by the deadline."""
        with _transport():
            timeout = self._timeout(FILE_TIMEOUT_S, deadline)
            resp = self.http.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout, stream=True,
                                 allow_redirects=False)  # a redirect could lead to plain http
            try:
                if resp.status_code != 200:  # a 3xx too
                    raise SourceError("error", f"MyWhoosh's file storage answered HTTP {resp.status_code}.")
                data = bytearray()
                for chunk in resp.iter_content(CHUNK_BYTES):
                    data += chunk
                    if len(data) > MAX_FILE_BYTES:
                        raise SourceError("error", f"The MyWhoosh file is over {MAX_FILE_BYTES // 2**20} MB.")
                    if self.clock() > deadline:
                        raise SourceError("error", _LATE)
                return bytes(data)
            finally:
                resp.close()
