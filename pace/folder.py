"""Athlete folder discovery: where data and the Garmin login live. Imports nothing from `pace`."""

import json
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


def adopt_target(data_dir: Path) -> Path | None:
    """The folder an unfinished adopt moves into, when `data_dir` (the folder's .pace, or the source ~/.pace)
    holds its journal as a regular file (a link does not count); None when it holds none. A journal pace cannot
    read names its own folder in a folder's .pace, and nothing in ~/.pace (it would name the home)."""
    journal = data_dir / ADOPTING
    if journal.is_symlink() or not journal.is_file():
        return None
    try:
        named = json.loads(journal.read_text()).get("folder")
    except (OSError, ValueError, AttributeError):
        named = None
    if isinstance(named, str) and named:
        return Path(named)
    return data_dir.parent if (data_dir / MARKER).is_file() else None


def adopt_pending(folder: Path) -> bool:
    """An adopt into `folder` stopped before it finished: its own .pace holds the journal."""
    return adopt_target(folder / DATA_DIR) is not None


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
