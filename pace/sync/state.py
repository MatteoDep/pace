"""Sync state under $PACE_HOME/sync: per-source settings, the upload ledger, the run lock and the temp dir."""

import os
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

from pace import config, store

MAX_ATTEMPTS = 3
SINCE_DAYS = 14
LOOKBACK_DAYS = 30


def sync_dir() -> Path:
    return config.PACE_HOME / "sync"


def ensure_private_dir(path: Path) -> None:
    """Create `path` 0700 (chmod after mkdir, so the umask cannot widen it) with a `.gitignore` holding `*`."""
    if not path.exists():
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path, 0o700)
    ignore = path / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")


def tmp_dir() -> Path:
    path = sync_dir() / "tmp"
    ensure_private_dir(path)
    return path


def load_settings() -> dict[str, dict]:
    return store.load_json(sync_dir() / "sources.json", {}, "sync sources.json")


def update_settings(change: Callable[[dict[str, dict]], None]) -> dict[str, dict]:
    """Read-modify-write sources.json under its own lock, so a concurrent change is never lost."""
    path = sync_dir() / "sources.json"
    with store.locked(path):
        settings = store.load_json(path, {}, "sync sources.json")
        change(settings)
        store.save_json(path, settings)
    return settings


def load_ledger() -> dict[str, dict[str, dict]]:
    return store.load_json(sync_dir() / "ledger.json", {}, "sync ledger.json")


def save_ledger(data: dict[str, dict[str, dict]]) -> None:
    store.save_json(sync_dir() / "ledger.json", data)


def run_lock(timeout_s: float = 2.0) -> AbstractContextManager[None]:
    return store.locked(sync_dir() / "run", timeout_s)
