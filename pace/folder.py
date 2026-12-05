"""Athlete folder discovery: where data and the Garmin login live. Imports nothing from `pace`."""

import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

DATA_DIR = ".pace"
MARKER = "folder.json"
TOKENS_DIR = "garmin"
ADOPTING = "adopting.json"  # journal of `pace init --adopt`, removed once every move is done


class Paths(NamedTuple):
    pace_home: Path
    token_store: Path
    folder: Path | None


def _is_folder(d: Path) -> bool:
    """`d/.pace` is a real directory (lstat: a planted link to one of our own folders does not count) that the
    current user owns, and it holds the marker."""
    try:
        st = (d / DATA_DIR).lstat()
        return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and (d / DATA_DIR / MARKER).is_file()
    except OSError:
        return False


def find_folder(start: Path) -> Path | None:
    """Nearest directory at or above `start` whose `.pace` is a real, owned directory holding `folder.json`."""
    for d in (start, *start.parents):
        if _is_folder(d):
            return d
    return None


def adopt_pending(folder: Path) -> bool:
    """An adopt into `folder` stopped before it finished: its journal is a regular file (a link does not count)."""
    journal = folder / DATA_DIR / ADOPTING
    return not journal.is_symlink() and journal.is_file()


def resolve(env: Mapping[str, str], cwd: Path | None, home: Path) -> Paths:
    """Data dir and token store: env wins per path, else the nearest athlete folder, else ~ defaults."""
    folder = find_folder(cwd) if cwd is not None else None
    if folder is not None:
        pace_home, token_store = folder / DATA_DIR, folder / DATA_DIR / TOKENS_DIR
    else:
        pace_home, token_store = home / ".pace", home / ".garminconnect"
    if env.get("PACE_HOME"):
        pace_home = Path(env["PACE_HOME"]).expanduser()
    if env.get("GARMINTOKENS"):
        token_store = Path(env["GARMINTOKENS"]).expanduser()
    return Paths(pace_home, token_store, folder)
