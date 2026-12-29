"""`pace serve`: the dashboard page on the athlete's own devices, until a signal ends it."""

import signal
import sys
import threading

import typer

from pace.envelope import PaceError, fail
from pace.serve.http import HOST, make_server
from pace.serve.jobs import Worker

CMD = "serve"
DEFAULT_PORT = 8788


def serve(
    port: int = typer.Option(DEFAULT_PORT, "--port", min=0, max=65535, help="Port on 127.0.0.1; 0 takes a free one."),
    user: list[str] | None = typer.Option(None, "--user", metavar="LOGIN",
                                          help="Tailscale login allowed in, repeatable (default: every user of the "
                                               "tailnet)."),
) -> None:
    """Serve the dashboard page, apply its presses, and refresh its data every hour."""
    users = frozenset(u.strip() for u in user or [])
    if "" in users:
        fail(CMD, PaceError("bad_args", "--user must not be empty."))
    worker = Worker()
    try:
        server = make_server(port, worker, users)  # before the worker starts: a port in use runs no job
    except OSError as err:
        fail(CMD, PaceError("bad_args", f"cannot listen on {HOST}:{port}: {err.strerror or err}",
                            hint="Another `pace serve` may be running: stop it, or give another --port."))

    def stop(signum: int, frame: object) -> None:
        # not an exception: a second signal would then break off worker.stop() and leave its job running
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            if signal.getsignal(signum) != signal.SIG_IGN:  # nohup
                signal.signal(signum, stop)
        try:
            worker.start()
            print(f"pace serve listens on http://{HOST}:{server.server_port}/", file=sys.stderr, flush=True)
            server.serve_forever()
        finally:
            worker.stop()
            server.server_close()
    except Exception as exc:  # noqa: BLE001 -- the usual envelope
        fail(CMD, PaceError("internal", f"{type(exc).__name__}: {exc}"))
