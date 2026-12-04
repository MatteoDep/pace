"""`pace init`: create or refresh an athlete folder, and adopt the default data into it.

Every refusal comes before the first write, and so does the busy check of --adopt: its locks are held
from then until init ends, so a busy adopt leaves no marker behind. Nothing is written through a symlink:
the files are created with O_EXCL, a symlink in the skills path is unlinked (never its target), and adopt
never moves onto an existing entry and removes its source directories with rmdir only."""

import fcntl
import json
import os
import shutil
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any

from pace.envelope import PaceError
from pace.folder import DATA_DIR, MARKER, TOKENS_DIR, find_folder

MANAGED = ("pace", "dash")
GITIGNORE = "garmin/\ncache.db*\n*.lock\n*.tmp\n"
BUSY_HINT = "Another pace process (a /loop session?) is using the data; stop it and retry."


def _skip(name: str) -> bool:
    return name.startswith(".") or name == "__pycache__"


def _tree(root: Path) -> dict[str, bytes] | None:
    """Relative path -> bytes of every file under root, skipping dot names and __pycache__;
    None when root is not a real directory or holds a symlink or a special file."""
    if root.is_symlink() or not root.is_dir():
        return None
    out: dict[str, bytes] = {}
    for d, dirs, names in root.walk():
        dirs[:] = [n for n in dirs if not _skip(n)]
        for n in names:  # walk() lists symlinks, to directories too, among the names
            if _skip(n):
                continue
            p = d / n
            if p.is_symlink() or not p.is_file():
                return None
            out[str(p.relative_to(root))] = p.read_bytes()
    return out


def skills_current(folder: Path) -> bool:
    """True when the folder's managed skills are real directories byte-identical to the installed package's."""
    skills = folder / ".claude" / "skills"
    if (folder / ".claude").is_symlink() or skills.is_symlink():
        return False
    try:
        with resources.as_file(resources.files("pace") / "skills") as pkg:
            return all((mine := _tree(skills / n)) is not None and mine == _tree(pkg / n) for n in MANAGED)
    except OSError:
        return False


def _write_new(path: Path, data: bytes) -> bool:
    """Create path with data; False when anything (a dangling symlink too) is already there."""
    try:
        with path.open("xb") as fh:
            fh.write(data)
    except FileExistsError:
        return False
    return True


def _write_skills(folder: Path) -> tuple[str, list[str]]:
    """Copy the managed skills in. Returns written|refreshed|unchanged and the symlinks removed on the way
    (`.claude`, `.claude/skills` or a managed skill; their targets are left alone)."""
    if skills_current(folder):
        return "unchanged", []
    skills = folder / ".claude" / "skills"
    existed = any((skills / n).exists() for n in MANAGED)
    replaced: list[str] = []
    for link in (folder / ".claude", skills, *(skills / n for n in MANAGED)):  # outermost first
        if link.is_symlink():
            link.unlink()
            replaced.append(str(link))
    for n in MANAGED:
        p = skills / n
        if p.is_file():
            p.unlink()
        elif p.is_dir():
            shutil.rmtree(p)
    skills.mkdir(parents=True, exist_ok=True)
    with resources.as_file(resources.files("pace") / "skills") as pkg:
        for n in MANAGED:
            shutil.copytree(pkg / n, skills / n, ignore=shutil.ignore_patterns(".*", "__pycache__"))
    return ("refreshed" if existed else "written"), replaced


def _sources(home: Path) -> tuple[list[Path], bool]:
    """The entries of ~/.pace adopt moves (all but lock files) and whether ~/.garminconnect has a login to move."""
    data, login = home / ".pace", home / ".garminconnect"
    entries = sorted(p for p in data.iterdir() if not _is_lock(p)) if data.is_dir() else []
    return entries, login.is_dir() and any(login.iterdir())


def _is_lock(p: Path) -> bool:
    return p.name.endswith(".lock") and p.is_file()


def _check_target(folder: Path, home: Path, given: bool) -> None:
    if folder == home:
        raise PaceError("bad_args", f"{folder} is your home directory: every directory under it would belong to "
                                    "this athlete. Use a subdirectory, such as `pace init ~/training`.")
    if folder.parent == folder:
        raise PaceError("bad_args", f"{folder} is the filesystem root. Use a subdirectory of your home.")
    if folder in home.parents:
        raise PaceError("bad_args", f"{folder} contains your home directory {home}: every directory under it "
                                    "would belong to this athlete. Use a subdirectory of your home.")
    if given and folder.exists() and not folder.is_dir():
        raise PaceError("bad_args", f"{folder} exists and is not a directory.")
    if given and (outer := find_folder(folder.parent)) is not None:
        raise PaceError("bad_args", f"{folder} is inside the athlete folder {outer}; athlete folders do not nest.")
    if (folder / DATA_DIR).is_symlink():
        raise PaceError("bad_args", f"{folder / DATA_DIR} is a symlink; pace init never writes through one. "
                                    "Replace it with a real directory and retry.")
    claude = folder / ".claude"
    # a `.claude` or `.claude/skills` link is replaced later, so a link is no clash and nothing below one is either
    for p in (folder / DATA_DIR, claude, *([] if claude.is_symlink() else [claude / "skills"])):
        if not p.is_symlink() and p.exists() and not p.is_dir():
            raise PaceError("bad_args", f"{p} exists and is not a directory; pace init needs a directory there. "
                                        "Move it away and retry.")


def _check_adopt(folder: Path, home: Path, env: Mapping[str, str]) -> None:
    data, login = home / ".pace", home / ".garminconnect"
    if set_vars := [v for v in ("PACE_HOME", "GARMINTOKENS") if env.get(v)]:
        raise PaceError("bad_args", f"--adopt needs {' and '.join(set_vars)} unset: a set variable wins over the "
                                    "folder's data or login.")
    entries, has_login = _sources(home)
    if not entries and not has_login:
        raise PaceError("bad_args", f"Nothing to adopt: neither {data} nor {login} holds data.")
    for src in (data, login):
        if folder.is_relative_to(src.resolve()):
            raise PaceError("bad_args", f"{folder} is inside {src}, which --adopt moves. Pick a folder outside it.")
    dest = folder / DATA_DIR
    if dest.is_dir() and (held := sorted(p.name for p in dest.iterdir() if p.name not in (MARKER, ".gitignore"))):
        raise PaceError("bad_args", f"{dest} already holds data ({', '.join(held)}); --adopt only moves data into a "
                                    "folder that has none.")
    reserved = {MARKER, ".gitignore"} | ({TOKENS_DIR} if has_login else set())
    if clash := sorted(p.name for p in entries if p.name in reserved):
        raise PaceError("bad_args", f"{data} holds {', '.join(clash)}, a name the folder keeps for its own files "
                                    f"or for the login from {login}. Move it away and retry.")


def _locks(data: Path) -> list[Path]:
    """Every lock file under ~/.pace (rglob, so fit/no_rr.json.lock too)."""
    return sorted(p for p in data.rglob("*.lock") if p.is_file()) if data.is_dir() else []


@contextmanager
def _hold_locks(home: Path) -> Iterator[None]:
    """Hold every ~/.pace lock for the block (best effort: pace locks only while writing).

    A lock another process holds is busy before the block starts, so before anything is written."""
    with ExitStack() as held:
        for lock in _locks(home / ".pace"):
            fh = held.enter_context(lock.open("rb"))
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PaceError("internal", f"{lock} is busy", hint=BUSY_HINT) from None
        yield


def _names_in(d: Path, skip_locks: bool = False) -> str:
    try:
        names = sorted(p.name for p in d.iterdir() if not (skip_locks and _is_lock(p)))
    except FileNotFoundError:
        names = []
    except OSError as exc:
        return f"(could not list: {exc.strerror})"
    return ", ".join(names) or "nothing"


def _stopped(src: Path, dst: Path, reason: str, moved: list[str], home: Path, data_dir: Path) -> PaceError:
    """The error of an adopt that stopped half way: what moved, what is left, and how to finish by hand."""
    src_data, src_login = home / ".pace", home / ".garminconnect"
    return PaceError(
        "internal",
        f"Adopt stopped moving {src} to {dst}: {reason}. Already moved into {data_dir}: "
        f"{', '.join(moved) or 'nothing'}. Left in {src_data}: {_names_in(src_data, skip_locks=True)}. "
        f"Left in {src_login}: {_names_in(src_login)}.",
        hint=f"Finish by hand: move each entry left in {src_data}, except *.lock files, into {data_dir}, and "
             f"{src_login}, when it still holds the login, to {data_dir / TOKENS_DIR}; then remove {src_data} (only "
             f"lock files are left in it) and the emptied {src_login}. If {dst} exists, compare it with {src} before "
             f"you move {src}: a move across filesystems copies, then deletes, so either may be a partial copy.")


def _adopt(home: Path, data_dir: Path) -> tuple[list[str], list[str]]:
    """Move ~/.pace's entries and the ~/.garminconnect login into data_dir; the caller holds the locks.

    Returns the moved names (`garmin` for the login) and the source directories that could not be removed."""
    src_data, src_login = home / ".pace", home / ".garminconnect"
    locks = _locks(src_data)
    moved: list[str] = []
    entries, has_login = _sources(home)
    moves = [(p, data_dir / p.name) for p in entries] + ([(src_login, data_dir / TOKENS_DIR)] if has_login else [])
    for src, dst in moves:
        if dst.exists() or dst.is_symlink():  # made after the checks: shutil.move would overwrite it or move into it
            raise _stopped(src, dst, "the destination already exists", moved, home, data_dir)
        try:
            shutil.move(src, dst)
        except OSError as exc:
            raise _stopped(src, dst, str(exc), moved, home, data_dir) from None
        moved.append(dst.name)
    for lock in locks:  # a nested lock file travelled with its directory
        rel = lock.relative_to(src_data)
        (data_dir / rel if len(rel.parts) > 1 else lock).unlink(missing_ok=True)
    left_behind = []
    for src in (src_data, src_login):
        if src.exists() or src.is_symlink():
            try:
                os.rmdir(src)
            except OSError:
                left_behind.append(str(src))
    return sorted(moved), left_behind


def init_folder(target: Path | None, adopt: bool, *, cwd: Path, home: Path,
                env: Mapping[str, str]) -> dict[str, Any]:
    """Create or refresh the athlete folder `target` (None: the one cwd is in); with adopt, move the default data in."""
    home = home.resolve()
    if target is None:
        if (found := find_folder(cwd)) is None:
            raise PaceError("bad_args", "The current directory is not inside an athlete folder. `pace init DIR` "
                                        "creates one at DIR; `pace init .` makes the current directory one.")
        folder = found.resolve()
    else:
        folder = target.expanduser().resolve()
    _check_target(folder, home, given=target is not None)
    if adopt:
        _check_adopt(folder, home, env)
    data_dir = folder / DATA_DIR
    with _hold_locks(home) if adopt else nullcontext():
        folder.mkdir(parents=True, exist_ok=True)
        data_dir.mkdir(exist_ok=True)
        data_dir.chmod(0o700)  # mkdir's mode is cut by the umask
        created = _write_new(data_dir / MARKER, (json.dumps({"created": date.today().isoformat()}) + "\n").encode())
        _write_new(data_dir / ".gitignore", GITIGNORE.encode())
        skills, replaced_links = _write_skills(folder)
        template = (resources.files("pace") / "templates" / "athlete-claude.md").read_bytes()
        claude_md = "written" if _write_new(folder / "CLAUDE.md", template) else "kept"
        adopted, left_behind = _adopt(home, data_dir) if adopt else (None, [])
    return {"folder": str(folder), "created": created, "skills": skills, "replaced_links": replaced_links,
            "claude_md": claude_md, "adopted": adopted, "left_behind": left_behind}
