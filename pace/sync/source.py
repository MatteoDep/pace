"""The source interface: what a sync source must offer, and the types it exchanges with `pace sync`."""

import builtins
import shlex
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from pace import config, store
from pace.sync import state

STATUSES = ("ok", "in_use", "auth_required", "not_logged_in", "error")
EXTS = ("fit", "gpx", "tcx")
MAX_FILE_BYTES = 50 * 2**20  # the largest file a source hands over, and pace unpacks from gzip


@dataclass(frozen=True)
class SourceActivity:
    source_id: str
    start: datetime  # aware, UTC
    duration_s: float
    title: str | None = None
    sport: str | None = None
    ref: str | None = None  # the source's own download handle


@dataclass(frozen=True)
class Listing:
    activities: list[SourceActivity]
    skipped: int = 0


@dataclass(frozen=True)
class SourceFile:
    data: bytes
    ext: str  # one of EXTS


@dataclass(frozen=True)
class SessionInfo:
    logged_in: bool
    remembered: bool
    expires_at: datetime | None


class SourceError(Exception):
    def __init__(self, status: str, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.hint = hint


class LoginStore:
    """Private per-source login dir $PACE_HOME/sync/<name>/ (0700, `.gitignore` holding `*`, JSON files 0600)."""

    def __init__(self, name: str) -> None:
        self.name = name

    @property
    def path(self) -> Path:
        return state.sync_dir() / self.name

    def read(self, file: str) -> dict | None:
        path = self.path / file
        if not path.exists():
            return None
        return store.load_json(path, {}, f"sync {self.name} {file}")

    def write(self, file: str, data: dict) -> None:
        state.ensure_private_dir(self.path)
        store.save_json(self.path / file, data)

    def delete(self, file: str) -> bool:
        path = self.path / file
        if not path.exists():
            return False
        path.unlink()
        return True


class Source(Protocol):
    name: str
    title: str

    def login(self, store: LoginStore, remember: bool) -> None: ...

    def session(self, store: LoginStore) -> SessionInfo: ...

    def list(self, store: LoginStore, start: datetime, end: datetime, timeout_s: float) -> Listing: ...

    def download(self, store: LoginStore, activity: SourceActivity, timeout_s: float) -> SourceFile: ...

    def logout(self, store: LoginStore) -> builtins.list[str]: ...  # names of the files removed


def login_hint(name: str) -> str:
    """The command the user runs in their own terminal, from the athlete folder when there is one."""
    cmd = f"pace sync login {name} --remember"
    return f"cd {shlex.quote(str(config.FOLDER))} && {cmd}" if config.FOLDER else cmd
