"""The server of `pace serve`: the page, the data it shows, and the presses it sends.

It listens on 127.0.0.1. Tailscale Serve passes the athlete's devices on to it with the caller's own `Host`,
adds `X-Forwarded-*`, and adds `Tailscale-User-Login` (after removing any copy the caller sent) for users of the
tailnet, not for Funnel or tagged devices. `refusal` rests on that.
"""

import gzip
import hashlib
import json
import re
import sys
import traceback
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from datetime import date
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from os import fstat, stat_result
from pathlib import Path
from typing import Any, NamedTuple

from pace.envelope import PaceError
from pace.recipe import bundle_path
from pace.serve import pending

HOST = "127.0.0.1"
MAX_BODY = 64 * 1024
WEB_DIR = Path(__file__).parent / "web"
TEXT, JSON = "text/plain; charset=utf-8", "application/json"
_CSS, _JS, _PNG = "text/css; charset=utf-8", "text/javascript; charset=utf-8", "image/png"
#: Every file of the page and its type; nothing else on disk is ever served.
WEB_FILES = {"index.html": "text/html; charset=utf-8", "theme.css": _CSS, "page.css": _CSS, "d3.min.js": _JS,
             "outbox.js": _JS, "dash.js": _JS, "page.js": _JS, "views.js": _JS, "sw.js": _JS,
             "manifest.json": "application/manifest+json", "icon-192.png": _PNG, "icon-512.png": _PNG, "LICENSE-d3": TEXT}
#: What a file of a newer page ends in; another unknown file, such as an editor's backup, means nothing.
_PAGE_SUFFIXES = (".html", ".js", ".css", ".json", ".png")
#: The page asks for these all the time; their 200 and 304 would be most of the log.
_POLLED = ("/api/state", "/api/bundle")
SECURITY = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                               "img-src 'self'; connect-src 'self'; manifest-src 'self'; worker-src 'self'; "
                               "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
}


# --- access ---------------------------------------------------------------------------------

_LOCAL = re.compile(r"localhost|127\.0\.0\.1", re.ASCII | re.IGNORECASE)
_TSNET = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)*\.ts\.net", re.ASCII | re.IGNORECASE)
_HOST = re.compile(r"([^:]+)(?::([0-9]{1,5}))?")
_ORIGIN = re.compile(r"(https?)://([^:/?#@]+)(?::([0-9]{1,5}))?")
_PORTS = {"http": 80, "https": 443}
#: Headers the checks and the body rest on: with two of one, server and proxy could each believe another.
_SINGLE = ("host", "origin", "content-type", "content-length", "tailscale-user-login")


def _same_origin(origin: str, host: str, port: str | None) -> bool:
    if (m := _ORIGIN.fullmatch(origin)) is None:
        return False
    default = _PORTS[m[1]]
    return (m[2].lower(), int(m[3] or default)) == (host.lower(), int(port or default))


def refusal(method: str, headers: Any, users: frozenset[str], port: int) -> str | None:
    """Why a request is refused, or None. `headers` has `items()`, with repeated headers repeated; `port` is the
    one the server listens on."""
    rows = [(name.lower(), value) for name, value in headers.items()]
    got, counts = dict(rows), Counter(name for name, _ in rows)
    if getattr(headers, "defects", None):  # the parser drops what follows a malformed line
        return "Malformed headers."
    if any(counts[name] > 1 for name in _SINGLE):
        return "A header is repeated."
    host = _HOST.fullmatch(got.get("host", ""))
    if host is None or not (_LOCAL.fullmatch(host[1]) or _TSNET.fullmatch(host[1])):
        return "This host name is not served."
    if not _LOCAL.fullmatch(host[1]) and int(host[2] or 0) == port:
        # Tailscale Serve sends its own port, or none. This is a browser on this computer that a forged DNS answer
        # sent here, and its page could make up the login.
        return "This name is not served on this port."
    direct = _LOCAL.fullmatch(host[1]) and not any(n.startswith(("x-forwarded-", "tailscale-")) for n in got)
    if not direct:
        login = got.get("tailscale-user-login", "").strip()
        if not login:
            return "Only users of the tailnet can open this."
        if users and login not in users:
            return "This login has no access."
    if method == "POST":
        if "transfer-encoding" in got:
            return "Transfer-Encoding is not accepted."
        if got.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return "A POST must be application/json."
        if not _same_origin(got.get("origin", ""), host[1], host[2]):
            return "Another site cannot send this."
    return None


# --- answers --------------------------------------------------------------------------------

class Answer(NamedTuple):
    status: int
    body: bytes = b""
    type: str = TEXT
    headers: dict[str, str] = {}


def _text(status: int, message: str, **headers: str) -> Answer:
    return Answer(status, (message + "\n").encode("utf-8", "replace"), TEXT, headers)


def _json(doc: Any) -> Answer:
    return Answer(200, json.dumps(doc, separators=(",", ":")).encode(), JSON)


def _etag(st: stat_result) -> str:
    return f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'  # weak: the same for the gzipped body


def _state(worker: Any) -> Answer:
    """Everything the page shows besides the bundle; a damaged file costs only its own part."""
    settings, stored, problems = pending.DEFAULT_SETTINGS, pending.EMPTY, []
    try:
        settings = pending.settings()
    except (PaceError, OSError) as err:
        problems.append(str(err))
    try:
        stored = pending.load()
    except (PaceError, OSError) as err:
        problems.append(str(err))
    try:
        etag = _etag(bundle_path().stat())
    except OSError:
        etag = None
    return _json({"settings": settings, "waiting": stored["waiting"], "outcomes": stored["outcomes"], "bundle": etag,
                  "storage_error": "; ".join(problems) or None, **worker.status()})


def _accepts_gzip(header: str) -> bool:
    for item in header.lower().split(","):
        coding, _, q = item.replace(" ", "").partition(";q=")
        if coding == "gzip":
            return q.strip("0.") != "" or q == ""
    return False


def _bundle(match: str, encodings: str) -> Answer:
    try:
        with bundle_path().open("rb") as fh:  # one open file, so that tag and content belong together
            etag = _etag(fstat(fh.fileno()))
            headers = {"ETag": etag, "Vary": "Accept-Encoding"}
            if match.strip() == "*" or etag in [tag.strip() for tag in match.split(",")]:
                return Answer(304, headers=headers)
            body = fh.read()
    except FileNotFoundError:
        return _text(404, "No data yet: the first export has not finished.")
    if _accepts_gzip(encodings):
        body = gzip.compress(body, 6)
        headers["Content-Encoding"] = "gzip"
    return Answer(200, body, JSON, headers)


def _file(name: str) -> Answer:
    body = (WEB_DIR / name).read_bytes()
    if name != "sw.js":
        return Answer(200, body, WEB_FILES[name])
    found = {p.name for p in WEB_DIR.iterdir()}
    if WEB_FILES.keys() - found or any(n.endswith(_PAGE_SUFFIXES) for n in found - WEB_FILES.keys()):
        # Updated under a running server: a phone would take a page with a part missing. Without a new worker it
        # keeps the complete version it has.
        return _text(503, "The page's files have changed: restart pace serve.")
    # The service worker names its version and what it keeps. Worked out now: a changed file must reach the phone
    # without a restart, and the browser takes a new worker only when these bytes change.
    version = hashlib.sha256()
    for other in sorted(WEB_FILES):
        content = (WEB_DIR / other).read_bytes()
        version.update(f"{other} {len(content)}\n".encode() + content)
    files = " ".join(sorted(WEB_FILES.keys() - {"sw.js"}))
    body = body.replace(b"__VERSION__", version.hexdigest()[:16].encode()).replace(b"__FILES__", files.encode())
    return Answer(200, body, WEB_FILES[name])


# --- what the page sends --------------------------------------------------------------------

def _bad(message: str) -> PaceError:
    return PaceError("bad_args", message)


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def _requests(worker: Any, doc: Any) -> dict[str, Any]:
    if not isinstance(doc, list):
        raise _bad("The body must be a JSON list of requests.")
    results = pending.add(doc, date.today())
    if any(r["status"] == "waiting" for r in results):
        worker.ask_press()
    return {"results": results}


def _settings(worker: Any, doc: Any) -> dict[str, Any]:
    return {"settings": pending.apply_settings(doc)}


def _refresh(worker: Any, doc: Any) -> dict[str, Any]:
    if not isinstance(doc, dict) or not doc.keys() <= {"if_older_than_s"}:
        raise _bad("The body must be {} or {\"if_older_than_s\": seconds}.")
    age = doc.get("if_older_than_s")
    if doc and (type(age) is not int or age < 0):  # not isinstance: true is an int in Python
        raise _bad("if_older_than_s must be an integer of 0 or more.")
    return {"started": worker.ask_refresh(age)}


POSTS: dict[str, Callable[[Any, Any], dict[str, Any]]] = {
    "/api/requests": _requests, "/api/settings": _settings, "/api/refresh": _refresh}


# --- the server -----------------------------------------------------------------------------

def _log(text: str) -> None:
    with suppress(OSError, ValueError):  # a closed terminal must not cost the answer
        print(text, file=sys.stderr, flush=True)


def _shown(text: str) -> str:
    """Text of a client for the log, control characters escaped."""
    return text[:200].encode("unicode_escape").decode("ascii")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30
    disable_nagle_algorithm = True  # headers and body are two writes
    server: "Server"

    def __getattr__(self, name: str) -> Any:
        if name.startswith("do_"):  # every method, so that access is checked first
            return self._handle
        raise AttributeError(name)

    def _handle(self) -> None:
        keep = not self.close_connection
        if "Content-Length" in self.headers or "Transfer-Encoding" in self.headers:
            self.close_connection = True  # until the body is read: it must never be taken for the next request
        why = refusal(self.command, self.headers, self.server.users, self.server.server_port)
        if why is not None:
            self.close_connection = True  # what follows a refused request is not trusted to be one
            self._send(_text(403, why))
        elif self.command == "POST" and self._path() in POSTS:
            self._send(self._post(POSTS[self._path()], keep))
        else:
            self._send(self._read())

    def _read(self) -> Answer:
        path = self._path()
        name = path.removeprefix("/") or "index.html"
        if self.command not in ("GET", "HEAD", "POST") or path in POSTS:
            return _text(405, "Method not allowed.", Allow="POST" if path in POSTS else "GET, HEAD")
        known = path in _POLLED or name in WEB_FILES
        if not known:
            return _text(404, "Not found.")
        if self.command == "POST":
            return _text(405, "Method not allowed.", Allow="GET, HEAD")
        try:
            if path == "/api/state":
                return _state(self.server.worker)
            if path == "/api/bundle":
                return _bundle(self.headers.get("If-None-Match", ""), self.headers.get("Accept-Encoding", ""))
            return _file(name)
        except Exception:  # noqa: BLE001 -- the client gets an answer, the log the reason
            _log(traceback.format_exc())
            return _text(500, "Unexpected error; see the log of pace serve.")

    def _post(self, action: Callable[[Any, Any], dict[str, Any]], keep: bool) -> Answer:
        """Run the action; its success is answered only after it saved. 503 means: send it again later."""
        length = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]+", length):
            return _text(400, "Content-Length is missing or not a number.")
        if len(length) > 9 or int(length) > MAX_BODY:
            return _text(413, f"The body is larger than {MAX_BODY} bytes.")
        if self.headers.get("Expect", "").lower() == "100-continue":
            self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        raw = self.rfile.read(int(length))
        if len(raw) < int(length):
            return _text(400, "The body is shorter than its Content-Length.")
        self.close_connection = not keep
        try:
            doc = json.loads(raw.decode("utf-8"), parse_constant=_no_constant)
        except (ValueError, RecursionError):
            return _text(400, "The body is not valid JSON.")
        try:
            return _json(action(self.server.worker, doc))
        except PaceError as err:
            return _text(400 if err.code == "bad_args" else 503, err.message)
        except RecursionError:
            return _text(400, "The body is nested too deep.")
        except Exception:  # noqa: BLE001 -- a full disk, for example: the phone keeps the press
            _log(traceback.format_exc())
            return _text(503, "Not saved: unexpected error; see the log of pace serve.")

    def _path(self) -> str:
        """The path without its query; empty when the request line could not be read."""
        return self.path.split("?", 1)[0] if self.command else ""

    def _send(self, answer: Answer) -> None:
        self.send_response(answer.status)
        cache = "no-store" if self._path().startswith("/api/") else "no-cache"
        for name, value in {**SECURITY, "Cache-Control": cache, **answer.headers}.items():
            self.send_header(name, value)
        if answer.status != 304:
            self.send_header("Content-Type", answer.type)
            self.send_header("Content-Length", str(len(answer.body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(answer.body)

    # what the standard library calls

    def handle_expect_100(self) -> bool:
        return True  # `_post` sends it, after the access check

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """A request it could not parse; its own page would repeat what the client sent."""
        self.close_connection = True
        self._send(_text(code, HTTPStatus(code).phrase))

    def version_string(self) -> str:
        return "pace"

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        if self.command == "GET" and self._path() in _POLLED and code in (200, 304):
            return
        _log(f"{_shown(self.command or '-')} {_shown(self._path() or '-')} {int(code)}")

    def log_error(self, format: str, *args: Any) -> None:
        """Only the timeout of an idle connection gets here."""


class Server(ThreadingHTTPServer):
    """One daemon thread per connection, so that closing the server waits for none."""

    def __init__(self, port: int, worker: Any, users: frozenset[str]) -> None:
        self.worker, self.users = worker, users
        super().__init__((HOST, port), Handler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exception()
        if not isinstance(exc, ConnectionError):  # a client that left is not an error
            _log("".join(traceback.format_exception(exc)))


def make_server(port: int, worker: Any, users: frozenset[str]) -> Server:
    """The bound server, not serving yet; OSError when the port cannot be used. With `users`, only those
    Tailscale logins get in, besides this computer itself."""
    return Server(port, worker, users)
