import errno
import gzip
import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest
from typer.testing import CliRunner

from pace import config, diary
from pace.cli import app
from pace.commands import serve as serve_cmd
from pace.envelope import PaceError
from pace.recipe import bundle_path
from pace.serve import http as web
from pace.serve import pending

TSNET = "box.example-tailnet.ts.net"
LOGIN = {"Tailscale-User-Login": "a@example.com"}
PORT = 8788  # what the server listens on, for `refusal`
STATUS = {"running": None, "last_refresh": None, "errors": []}


class FakeWorker:
    def __init__(self):
        self.calls = []

    def start(self):
        self.calls.append("start")

    def stop(self):
        self.calls.append("stop")

    def ask_press(self):
        self.calls.append(("press", [r["id"] for r in pending.load()["waiting"]]))

    def ask_refresh(self, if_older_than_s=None):
        self.calls.append(("refresh", if_older_than_s))
        return if_older_than_s is None

    def status(self):
        return STATUS


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PACE_HOME", tmp_path / "home")
    return config.PACE_HOME


@pytest.fixture
def server(home):
    srv = web.make_server(0, FakeWorker(), frozenset())
    thread = threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    thread.join()


def _host(server):
    return f"localhost:{server.server_port}"


def ask(server, method, path, body=None, headers=None):
    """One request with exactly these headers (Host is added when missing); (status, headers, body)."""
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for name, value in {"Host": _host(server), **(headers or {})}.items():
            conn.putheader(name, value)
        conn.endheaders(body)
        resp = conn.getresponse()
        return resp.status, resp.headers, resp.read()
    finally:
        conn.close()


def post(server, path, body, **headers):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    head = {"Origin": f"http://{_host(server)}", "Content-Type": "application/json", "Content-Length": str(len(raw)),
            **{k.replace("_", "-"): v for k, v in headers.items()}}
    return ask(server, "POST", path, raw, {k: v for k, v in head.items() if v is not None})


def raw(server, data):
    """Send bytes on one connection and return everything until the server closes it."""
    with socket.create_connection(("127.0.0.1", server.server_port), timeout=5) as sock:
        sock.sendall(data)
        out = b""
        while chunk := sock.recv(65536):
            out += chunk
    return out


def press(rid="r1", **params):
    return {"id": rid, "at": "2026-12-29T10:00:00Z", "op": "effort.set",
            "params": params or {"activity_id": 1, "rpe": 5}}


# --- access -----------------------------------------------------------------------------------

@pytest.mark.parametrize("headers, ok", [
    ({"Host": "localhost:8788"}, True),
    ({"Host": "127.0.0.1"}, True),
    ({"host": "LOCALHOST:8788"}, True),
    ({}, False),
    ({"Host": ""}, False),
    ({"Host": "evil.example"}, False),
    ({"Host": "localhost.evil.example"}, False),
    ({"Host": "localhost:8788@evil.example"}, False),
    ({"Host": "ts.net", **LOGIN}, False),
    ({"Host": TSNET}, False),  # Funnel or a tagged device
    ({"Host": TSNET, "Tailscale-User-Login": " "}, False),
    ({"Host": TSNET, **LOGIN}, True),
    ({"Host": f"{TSNET.upper()}:8443", **LOGIN}, True),
    ({"Host": "localhost", "X-Forwarded-For": "100.64.0.1"}, False),  # a false Host through the proxy
    ({"Host": "localhost", "x-forwarded-proto": "https"}, False),
    ({"Host": "localhost", "Tailscale-Funnel-Request": "?1"}, False),
    ({"Host": "localhost", "X-Forwarded-For": "100.64.0.1", **LOGIN}, True),
    ({"Host": f"{TSNET}.evil.example", **LOGIN}, False),
    ({"Host": f"{TSNET}\n", **LOGIN}, False),
    ({"Host": f"{TSNET}:{PORT}", **LOGIN}, False),  # not through Tailscale: a forged DNS answer
    ({"Host": f"{TSNET}:0{PORT}", **LOGIN}, False),
])
def test_access(headers, ok):
    assert (web.refusal("GET", headers, frozenset(), PORT) is None) is ok


def test_ts_net_name_with_the_port_it_listens_on_is_refused(server):
    """A page at http://x.ts.net:PORT/ whose name was made to point at 127.0.0.1 can send any login."""
    port = server.server_port
    assert ask(server, "GET", "/api/state", headers={"Host": f"{TSNET}:{port}", **LOGIN})[0] == 403
    for host in (TSNET, f"{TSNET}:{port - 1}", f"localhost:{port}"):
        assert ask(server, "GET", "/api/state", headers={"Host": host, **LOGIN})[0] == 200, host


def test_user_option_limits_logins():
    users = frozenset({"a@example.com"})
    assert web.refusal("GET", {"Host": TSNET, **LOGIN}, users, PORT) is None
    assert web.refusal("GET", {"Host": TSNET, "Tailscale-User-Login": "b@example.com"}, users, PORT)
    assert web.refusal("GET", {"Host": "localhost"}, users, PORT) is None


@pytest.mark.parametrize("host, origin, ok", [
    (TSNET, f"https://{TSNET}", True),
    (TSNET, f"https://{TSNET.upper()}:443", True),
    (f"{TSNET}:8443", f"https://{TSNET}:8443", True),
    (f"{TSNET}:8443", f"https://{TSNET}", False),
    (TSNET, f"http://{TSNET}:443", False),  # Host without a port is port 80 for an http origin
    (TSNET, "https://other.example-tailnet.ts.net", False),
    (TSNET, "null", False),
    (TSNET, "", False),
    (TSNET, f"https://{TSNET}/", False),
    (TSNET, f"https://{TSNET}@evil.example", False),
    (TSNET, f"ftp://{TSNET}", False),
])
def test_origin_equals_host(host, origin, ok):
    headers = {"Host": host, "Origin": origin, "Content-Type": "application/json; charset=utf-8", **LOGIN}
    assert (web.refusal("POST", headers, frozenset(), PORT) is None) is ok


def test_post_needs_same_origin_and_json(server):
    refused = [{"Origin": "https://evil.example"}, {"Origin": None}, {"Origin": "http://localhost:1"},
               {"Content_Type": "text/plain"}, {"Content_Type": None}, {"Content_Type": "application/jsonp"},
               {"Transfer_Encoding": "chunked"}]
    for headers in refused:
        status, head, _ = post(server, "/api/requests", [press()], **headers)
        assert (status, head["Connection"]) == (403, "close"), headers
    assert pending.load()["waiting"] == [] and server.worker.calls == []


@pytest.mark.parametrize("name, value", [
    ("Host", "localhost"), ("Origin", "http://localhost"), ("Content-Type", "application/json"),
    ("Content-Length", "2"), ("Tailscale-User-Login", "a@example.com"),
])
def test_repeated_header_is_refused(server, name, value):
    one = {"Host": "localhost", "Origin": "http://localhost", "Content-Type": "application/json",
           "Content-Length": "2", **LOGIN}
    lines = "".join(f"{k}: {v}\r\n" for k, v in [*one.items(), (name.lower(), value)])
    out = raw(server, f"POST /api/refresh HTTP/1.1\r\n{lines}\r\n{{}}".encode())
    assert out.startswith(b"HTTP/1.1 403") and server.worker.calls == []


def test_header_the_parser_gives_up_on_is_refused(server):
    """Python drops what follows a malformed line, so a forwarding header there would go unseen."""
    out = raw(server, b"GET / HTTP/1.1\r\nHost: localhost\r\nno colon\r\nX-Forwarded-For: 100.64.0.1\r\n\r\n")
    assert out.startswith(b"HTTP/1.1 403")


def test_access_comes_before_everything_else(server):
    for method in ("GET", "HEAD", "POST", "PUT", "OPTIONS", "BREW"):
        for path in ("/", "/api/state", "/nowhere"):
            assert ask(server, method, path, headers={"Host": "evil.example"})[0] == 403, (method, path)
    out = raw(server, b"POST /api/refresh HTTP/1.1\r\nHost: evil.example\r\nExpect: 100-continue\r\n"
                      b"Content-Length: 2\r\n\r\n")
    assert out.startswith(b"HTTP/1.1 403")


def test_body_of_a_get_is_never_the_next_request(server):
    inner = f"GET /api/state HTTP/1.1\r\nHost: {TSNET}\r\nTailscale-User-Login: a@example.com\r\n\r\n".encode()
    head = f"GET / HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(inner)}\r\n\r\n".encode()
    assert raw(server, head + inner).count(b"HTTP/1.1 ") == 1


def test_listens_on_localhost_only(server):
    assert server.server_address[0] == "127.0.0.1"


# --- files ------------------------------------------------------------------------------------

def test_page_and_its_headers(server):
    status, head, body = ask(server, "GET", "/?from=home")
    assert status == 200 and head["Content-Type"] == "text/html; charset=utf-8" and b"<!doctype html>" in body
    assert head["Cache-Control"] == "no-cache"
    for path, cache in (("/", "no-cache"), ("/nowhere", "no-cache"), ("/api/state", "no-store"),
                        ("/api/nowhere", "no-store"), ("/api/bundle", "no-store")):
        head = ask(server, "GET", path)[1]
        assert head["Cache-Control"] == cache and head["X-Content-Type-Options"] == "nosniff"
        assert head["Referrer-Policy"] == "no-referrer"
        assert head["Content-Security-Policy"] == (
            "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self'; "
            "connect-src 'self'; manifest-src 'self'; worker-src 'self'; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'none'")


def test_every_web_file_is_served():
    files = {p.name for p in web.WEB_DIR.iterdir()}
    assert files == set(web.WEB_FILES)


@pytest.fixture
def web_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "WEB_DIR", shutil.copytree(web.WEB_DIR, tmp_path / "web"))
    return web.WEB_DIR


def test_worker_script_changes_with_every_file(server, web_copy):
    status, head, first = ask(server, "GET", "/sw.js")
    assert status == 200 and head["Cache-Control"] == "no-cache"
    assert head["Content-Type"] == "text/javascript; charset=utf-8"
    assert ask(server, "GET", "/sw.js")[2] == first and b"__" not in first
    names = re.search(rb"FILES = '([^']*)'", first)[1].decode().split()
    assert set(names) == set(web.WEB_FILES) - {"sw.js"}
    seen = {first}
    for path in sorted(web_copy.iterdir()):
        path.write_bytes(path.read_bytes() + b"\n")
        seen.add(ask(server, "GET", "/sw.js")[2])
    assert len(seen) == 1 + len(web.WEB_FILES)


def test_no_new_worker_while_files_and_code_differ(server, web_copy):
    """New files under a running server: phones keep the version they have."""
    good = ask(server, "GET", "/sw.js")[2]
    (web_copy / "new.js").write_text("1")
    status, head, body = ask(server, "GET", "/sw.js")
    assert status == 503 and head["Cache-Control"] == "no-cache" and b"restart" in body
    assert ask(server, "GET", "/")[0] == 200
    (web_copy / "new.js").unlink()
    assert ask(server, "GET", "/sw.js")[2] == good
    for name in ("page.js~", ".page.js.swp", "notes.txt", ".DS_Store"):  # no part of a page
        (web_copy / name).write_text("1")
    assert ask(server, "GET", "/sw.js")[2] == good
    (web_copy / "views.js").unlink()
    assert ask(server, "GET", "/sw.js")[0] == 503


def test_manifest_and_its_icons(server):
    status, head, body = ask(server, "GET", "/manifest.json")
    doc = json.loads(body)
    assert status == 200 and head["Content-Type"] == "application/manifest+json"
    assert (doc["name"], doc["display"], doc["start_url"]) == ("Training Load", "standalone", "/")
    for icon in doc["icons"]:
        status, head, png = ask(server, "GET", "/" + icon["src"])
        size = f"{int.from_bytes(png[16:20])}x{int.from_bytes(png[20:24])}"
        assert status == 200 and head["Content-Type"] == icon["type"] == "image/png"
        assert png.startswith(b"\x89PNG") and size == icon["sizes"]
    assert {icon["sizes"] for icon in doc["icons"]} == {"192x192", "512x512"}


def test_no_path_escapes(server, home):
    home.mkdir()
    (home / "diary.json").write_text("{}")
    for path in ("/../diary.json", "/%2e%2e/diary.json", "/web/x", "/web/index.html", "//etc/passwd", "/index.html/",
                 "http://localhost/", "/./index.html"):
        assert ask(server, "GET", path)[0] == 404, path


def test_head_and_other_methods(server):
    status, head, body = ask(server, "HEAD", "/")
    assert status == 200 and body == b"" and int(head["Content-Length"]) == len(ask(server, "GET", "/")[2])
    assert ask(server, "GET", "/api/refresh")[0] == 405 and post(server, "/api/state", {})[0] == 405
    for method in ("PUT", "DELETE", "OPTIONS", "BREW"):
        assert ask(server, method, "/")[0] == 405, method
    assert server.worker.calls == []


def test_keep_alive_serves_the_next_request(server):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    head = {"Origin": f"http://127.0.0.1:{server.server_port}", "Content-Type": "application/json"}
    conn.request("POST", "/api/refresh", b"{}", head)
    assert conn.getresponse().read() == b'{"started":true}'
    sock = conn.sock
    conn.request("GET", "/api/state")
    assert conn.getresponse().status == 200 and conn.sock is sock
    conn.close()


# --- state and bundle -------------------------------------------------------------------------

def _state(server):
    status, _, body = ask(server, "GET", "/api/state")
    assert status == 200
    return json.loads(body)


def test_state(server, home):
    with diary.transaction() as doc:
        diary.set_profile(doc, "units", "imperial")
    pending.add([press(), press("r2", activity_id=1, rpe=11)], web.date.today())
    state = _state(server)
    assert state["settings"] == {"weight_days": 7, "gear": False, "units": "imperial"}
    assert [r["id"] for r in state["waiting"]] == ["r1"] and [r["id"] for r in state["outcomes"]] == ["r2"]
    assert state["bundle"] is None and state["storage_error"] is None
    assert {k: state[k] for k in STATUS} == STATUS


def test_state_with_a_damaged_pending_file(server, home):
    with diary.transaction() as doc:
        diary.set_profile(doc, "units", "imperial")
    pending.path().parent.mkdir()
    pending.path().write_text("{broken")
    state = _state(server)
    assert state["waiting"] == [] and state["outcomes"] == [] and state["settings"]["units"] == "imperial"
    assert "dashboard requests" in state["storage_error"]


def test_state_with_a_damaged_diary(server, home):
    pending.add([press()], web.date.today())
    diary.diary_path().write_text("[]")
    state = _state(server)
    assert state["settings"] == {"weight_days": 7, "gear": False, "units": "metric"}
    assert len(state["waiting"]) == 1 and "diary" in state["storage_error"]


def test_bundle_etag(server, home):
    assert ask(server, "GET", "/api/bundle")[0] == 404
    bundle_path().parent.mkdir(parents=True)
    text = json.dumps({"datasets": ["x"] * 1000}).encode()
    bundle_path().write_bytes(text)
    status, head, body = ask(server, "GET", "/api/bundle")
    etag = head["ETag"]
    assert status == 200 and body == text and "Content-Encoding" not in head
    assert _state(server)["bundle"] == etag
    for sent in (etag, f'"other", {etag}', "*"):
        status, head, body = ask(server, "GET", "/api/bundle", headers={"If-None-Match": sent})
        assert (status, head["ETag"], body) == (304, etag, b""), sent
    bundle_path().write_bytes(text + b" ")
    assert ask(server, "GET", "/api/bundle", headers={"If-None-Match": etag})[0] == 200
    assert _state(server)["bundle"] != etag


@pytest.mark.parametrize("accepts, zipped", [("gzip, deflate, br", True), ("br;q=1, GZIP;q=0.5", True),
                                             ("gzip;q=0", False), ("br", False)])
def test_bundle_gzip(server, home, accepts, zipped):
    bundle_path().parent.mkdir(parents=True)
    bundle_path().write_bytes(b"[1]" * 1000)
    _, head, body = ask(server, "GET", "/api/bundle", headers={"Accept-Encoding": accepts})
    assert (head["Content-Encoding"] == "gzip") is zipped and head["Vary"] == "Accept-Encoding"
    assert (gzip.decompress(body) if zipped else body) == b"[1]" * 1000


def test_unexpected_error_on_a_read_is_500_and_logged(server, monkeypatch, capfd):
    def broken():
        raise RuntimeError("secret detail")

    monkeypatch.setattr(server.worker, "status", broken)
    status, _, body = ask(server, "GET", "/api/state")
    assert status == 500 and b"secret" not in body and b"Traceback" not in body
    assert "secret detail" in capfd.readouterr().err


# --- writes -----------------------------------------------------------------------------------

def test_press_is_saved_before_the_answer(server):
    status, _, body = post(server, "/api/requests", [press(), {"id": "bad"}])
    assert status == 200
    results = json.loads(body)["results"]
    assert [(r["id"], r["status"]) for r in results] == [("r1", "waiting"), ("bad", "refused")]
    assert [r["id"] for r in pending.load()["waiting"]] == ["r1"]
    assert server.worker.calls == [("press", ["r1"])]  # saved before the worker was asked, asked once


def test_refused_press_does_not_ask_the_worker(server):
    assert post(server, "/api/requests", [press(activity_id=1, rpe=11)])[0] == 200
    assert post(server, "/api/requests", [])[0] == 200
    assert server.worker.calls == []


def test_too_large_and_bad_json(server):
    assert post(server, "/api/requests", b"[]", Content_Length=str(64 * 1024 + 1))[0] == 413
    assert post(server, "/api/requests", b"[]", Content_Length="9" * 5000)[0] == 413
    assert post(server, "/api/requests", b"[" + b" " * (64 * 1024 - 2) + b"]")[0] == 200
    for length in (None, "", "-1", "+2", "2.0", "0x2", "1_0"):
        assert post(server, "/api/requests", b"[]", Content_Length=length)[0] == 400, length
    row = json.dumps(press())
    for body in (b"", b"{", b"\xff", b"{}", b"null", b'"x"', f"[{row}, NaN]".encode(), f"[{row}, -Infinity]".encode(),
                 b"[" * 64000, b"[" + b"9" * 5000 + b"]"):
        status, _, text = post(server, "/api/requests", body)
        assert status == 400 and b"Traceback" not in text, body[:20]
    assert pending.load() == pending.EMPTY and server.worker.calls == []


@pytest.mark.parametrize("depth", [500, 5000, 15000, 25000])
def test_deep_nesting_is_answered_for_good(server, depth):
    """A 503 would make the phone send it again for ever."""
    deep = b"[" * depth + b"]" * depth
    for body in (b"[" + deep + b"]", b'[{"id":"r1","op":"effort.set","params":{"rpe":' + deep + b',"activity_id":1}}]'):
        status, _, text = post(server, "/api/requests", body)
        assert status == 400 or json.loads(text)["results"][0]["status"] == "refused"


def test_short_body_saves_nothing(server):
    head = ("POST /api/requests HTTP/1.1\r\nHost: localhost\r\nOrigin: http://localhost\r\n"
            "Content-Type: application/json\r\nContent-Length: 50\r\n\r\n[]")
    with socket.create_connection(("127.0.0.1", server.server_port), timeout=5) as sock:
        sock.sendall(head.encode())
        sock.shutdown(socket.SHUT_WR)
        assert sock.recv(100).startswith(b"HTTP/1.1 400")


def test_expect_continue_gets_its_100(server):
    with socket.create_connection(("127.0.0.1", server.server_port), timeout=5) as sock:
        sock.sendall(b"POST /api/refresh HTTP/1.1\r\nHost: localhost\r\nOrigin: http://localhost\r\nConnection: close\r\n"
                     b"Content-Type: application/json\r\nContent-Length: 2\r\nExpect: 100-continue\r\n\r\n")
        assert sock.recv(100) == b"HTTP/1.1 100 Continue\r\n\r\n"
        sock.sendall(b"{}")
        assert sock.recv(100).startswith(b"HTTP/1.1 200")


@pytest.mark.parametrize("error", [PaceError("internal", "requests-pending.json is busy"),
                                   OSError(errno.ENOSPC, "No space left on device"), RuntimeError("boom")])
def test_busy_store_is_503(server, monkeypatch, capfd, error):
    def fail(*args):
        raise error

    monkeypatch.setattr(pending.store, "save_json", fail)
    for path, body in (("/api/requests", [press()]), ("/api/settings", {"id": "s1", "gear": True})):
        status, _, text = post(server, path, body)
        assert status == 503 and b"Traceback" not in text and b"boom" not in text
    assert server.worker.calls == []
    assert ("Traceback" in capfd.readouterr().err) is not isinstance(error, PaceError)


def test_settings(server):
    status, _, body = post(server, "/api/settings", {"id": "s1", "gear": True, "weight_days": 3})
    assert status == 200 and json.loads(body) == {"settings": {"weight_days": 3, "gear": True, "units": "metric"}}
    for change in ({"id": "s2", "weight_days": 91}, {"id": "s3", "goal": "x"}, []):
        assert post(server, "/api/settings", change)[0] == 400, change
    assert pending.settings()["weight_days"] == 3


def test_refresh(server):
    assert json.loads(post(server, "/api/refresh", {})[2]) == {"started": True}
    assert json.loads(post(server, "/api/refresh", {"if_older_than_s": 0})[2]) == {"started": False}
    for body in ([], None, {"if_older_than_s": -1}, {"if_older_than_s": True}, {"if_older_than_s": 1.5},
                 {"if_older_than_s": "9"}, {"if_older_than_s": None}, {"older": 1}):
        assert post(server, "/api/refresh", body)[0] == 400, body
    assert server.worker.calls == [("refresh", None), ("refresh", 0)]


# --- the log and connections ------------------------------------------------------------------

def test_log_is_one_line_without_secrets(server, capfd):
    raw(server, f"GET /a\x1b[31m?token=1 HTTP/1.1\r\nHost: {TSNET}\r\nTailscale-User-Login: a@example.com\r\n"
                "Cookie: c=1\r\nConnection: close\r\n\r\n".encode())
    post(server, "/api/requests", [press("secret-id")])
    raw(server, b"nonsense\r\n\r\n")
    assert capfd.readouterr().err.splitlines() == ["GET /a\\x1b[31m 404", "POST /api/requests 200", "- - 400"]


def test_polling_is_not_logged(server, home, capfd):
    ask(server, "GET", "/api/bundle")  # 404: none yet
    bundle_path().parent.mkdir(parents=True)
    bundle_path().write_text("{}")
    etag = ask(server, "GET", "/api/bundle?x=1")[1]["ETag"]
    assert ask(server, "GET", "/api/bundle", headers={"If-None-Match": etag})[0] == 304
    ask(server, "GET", "/api/state")
    ask(server, "GET", "/api/state", headers={"Host": "evil.example"})
    ask(server, "HEAD", "/api/state")
    ask(server, "GET", "/theme.css")
    assert capfd.readouterr().err.splitlines() == ["GET /api/bundle 404", "GET /api/state 403", "HEAD /api/state 200",
                                                   "GET /theme.css 200"]


def test_client_that_leaves_is_no_traceback(server, capfd):
    with socket.create_connection(("127.0.0.1", server.server_port)) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\1\0\0\0\0\0\0\0")  # reset on close
        sock.sendall(b"GET / HTTP/1.1\r\n")
    assert ask(server, "GET", "/")[0] == 200
    assert "Traceback" not in capfd.readouterr().err


def test_idle_connection_times_out(server, monkeypatch, capfd):
    assert web.Handler.timeout == 30
    monkeypatch.setattr(web.Handler, "timeout", 0.05)
    assert raw(server, b"") == b"" and raw(server, b"POST / HTTP/1.1\r\n") == b""
    assert capfd.readouterr().err == ""


# --- the command ------------------------------------------------------------------------------

runner = CliRunner()


@pytest.fixture
def worker(home, monkeypatch):
    """The command's worker is a fake: a real one would sync and write to the account."""
    fake = FakeWorker()
    monkeypatch.setattr(serve_cmd, "Worker", lambda: fake)
    handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    yield fake
    for signum, handler in handlers.items():
        signal.signal(signum, handler)


def test_port_in_use_starts_no_job(worker):
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
        res = runner.invoke(app, ["serve", "--port", str(port)])
    doc = json.loads(res.stdout)
    assert res.exit_code == 2 and doc["error"]["code"] == "bad_args" and str(port) in doc["error"]["message"]
    assert worker.calls == []


@pytest.mark.parametrize("args", [["--port", "x"], ["--port", "70000"], ["--port", "-1"], ["--user", " "]])
def test_bad_option_is_an_envelope(worker, monkeypatch, capsys, args):
    from pace.cli import main
    monkeypatch.setattr("sys.argv", ["pace", "serve", *args])
    with pytest.raises(SystemExit) as exc:
        main()
    doc = json.loads(capsys.readouterr().out)
    assert exc.value.code == 2 and doc["error"]["code"] == "bad_args" and doc["command"] == "serve"
    assert worker.calls == []


def test_server_failure_stops_the_worker(worker, monkeypatch):
    def broken(self, poll_interval=0.5):
        raise RuntimeError("boom")

    monkeypatch.setattr(web.Server, "serve_forever", broken)
    res = runner.invoke(app, ["serve", "--port", "0"])
    assert res.exit_code == 1 and json.loads(res.stdout)["error"]["code"] == "internal"
    assert worker.calls == ["start", "stop"]


#: `pace serve` with a job that is a child sleeping in its own session: only the worker's stop can end it.
COMMAND = """
import subprocess, sys
from pace.serve import jobs
from pace.cli import main
jobs.PACE = [sys.executable, "-c", "import os, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)"
             .replace("import os", "import os, sys"), sys.argv.pop()]
main()
"""


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_signal_ends_the_job_and_exits_0(tmp_path, sig):
    env = {**os.environ, "HOME": str(tmp_path), "PACE_HOME": str(tmp_path / "data"),
           "GARMINTOKENS": str(tmp_path / "tokens")}
    job = tmp_path / "job"
    with subprocess.Popen([sys.executable, "-c", COMMAND, "serve", "--port", "0", str(job)], env=env, cwd=tmp_path,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        try:
            line = proc.stderr.readline()  # it is listening, and a refresh is due: there is no bundle
            port = int(line.rsplit(":", 1)[1].split("/")[0])
            idle = socket.create_connection(("127.0.0.1", port))
            deadline = time.monotonic() + 10
            while not (job.exists() and job.read_text()) and time.monotonic() < deadline:
                time.sleep(0.02)
            pid = int(job.read_text())
            proc.send_signal(sig)
            proc.send_signal(sig)
            out, _ = proc.communicate(timeout=10)
            idle.close()
        finally:
            proc.kill()
    assert (proc.returncode, out) == (0, "")
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
