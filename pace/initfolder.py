"""`pace init`: create or refresh an athlete folder, and adopt the default data into it.

Every refusal comes before the first write, and so does the busy check of --adopt: its locks (under ~/.pace
and the folder's .pace) are held from then until init ends, so a busy adopt leaves no marker behind. Nothing
is written through a symlink: the files are created with O_EXCL, a symlink in the skills path is unlinked
(never its target), and adopt never moves onto an existing entry and removes its source directories with
rmdir only. Adopt keeps a journal, adopting.json naming the folder, in ~/.pace and in the folder's .pace from
before its first move until its last: a rerun after a stop moves the rest, a fresh adopt into another folder is
refused, an adopt that finds the ~/.pace journal already there when it starts moves nothing (the O_EXCL create
is the mutex between two adopts; the folder it made stays empty, and a later --adopt fills it), and pace refuses
other commands whose data directory holds it (cli._root, envelope)."""

import fcntl
import json
import os
import shlex
import shutil
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any

from pace.envelope import PaceError
from pace.folder import ADOPTING, DATA_DIR, MARKER, TOKENS_DIR, adopt_pending, adopt_target, find_folder, is_folder

MANAGED = ("pace", "dash")
GITIGNORE = "garmin/\ncache.db*\n*.lock\n*.tmp\n"
BUSY_HINT = "Another pace process (a /loop session?) is using the data; stop it and retry."
VARS = ("PACE_HOME", "GARMINTOKENS")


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
    """Create path with data; False when anything (a dangling symlink too) is already there. A write that fails
    after the create (a full disk) removes the file it created before raising."""
    try:
        fh = path.open("xb")
    except FileExistsError:
        return False
    try:
        with fh:
            fh.write(data)
    except OSError:
        path.unlink(missing_ok=True)
        raise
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
        if p.is_dir():
            shutil.rmtree(p)
        elif p.exists():  # a file, a fifo or another special file: the path is pace's (links went above)
            p.unlink()
    skills.mkdir(parents=True, exist_ok=True)
    with resources.as_file(resources.files("pace") / "skills") as pkg:
        for n in MANAGED:
            shutil.copytree(pkg / n, skills / n, ignore=shutil.ignore_patterns(".*", "__pycache__"))
    return ("refreshed" if existed else "written"), replaced


def _sources(home: Path) -> tuple[list[Path], bool]:
    """The entries of ~/.pace adopt moves (all but lock files and its journal) and whether ~/.garminconnect has a
    login to move."""
    data, login = home / ".pace", home / ".garminconnect"
    entries = sorted(p for p in data.iterdir() if not _is_lock(p) and p.name != ADOPTING) if data.is_dir() else []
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
    marker, ignore = folder / DATA_DIR / MARKER, folder / DATA_DIR / ".gitignore"
    if (marker.exists() or marker.is_symlink()) and not marker.is_file():  # a link to a file is a marker
        raise PaceError("bad_args", f"{marker} exists and is not a file, so pace would never find this folder. "
                                    "Move it away and retry.")
    if ignore.is_symlink() or (ignore.exists() and not ignore.is_file()):
        raise PaceError("bad_args", f"{ignore} is not a regular file, and git does not follow a symlinked .gitignore: "
                                    "the Garmin login would not be ignored. Move it away and retry.")
    if given and folder.is_dir() and not is_folder(folder) and (inner := _inner_folder(folder)) is not None:
        raise PaceError("bad_args", f"{folder} contains the athlete folder {inner}; athlete folders do not nest.")


def _inner_folder(folder: Path) -> Path | None:
    """An athlete folder among folder's subdirectories or theirs, not under a dot name nor through a link (two levels
    bound the cost on a big tree)."""
    level = [folder]
    for _ in range(2):
        below = []
        for d in level:
            try:
                with os.scandir(d) as it:  # one stat per entry, links not followed
                    subs = sorted(Path(e.path) for e in it if not e.name.startswith(".") and e.is_dir(follow_symlinks=False))
            except OSError:
                continue
            if found := next((s for s in subs if is_folder(s)), None):
                return found
            below += subs
        level = below
    return None


def _held(dest: Path) -> list[str]:
    """What the folder's .pace holds beyond the marker and .gitignore: a fresh adopt only moves into nothing."""
    return sorted(p.name for p in dest.iterdir() if p.name not in (MARKER, ".gitignore")) if dest.is_dir() else []


def _rerun(folder: Path) -> str:
    return f"pace init {shlex.quote(str(folder))} --adopt"


def _check_adopt(folder: Path, home: Path, env: Mapping[str, str]) -> bool:
    """Refusals of --adopt; returns whether it resumes one that stopped. A rerun after a stop (a journal names this
    folder) may find data in the folder and nothing left to move, but no entry may be on both sides; an adopt into
    another folder waits for it."""
    data, login = home / ".pace", home / ".garminconnect"
    if set_vars := [v for v in VARS if env.get(v)]:
        raise PaceError("bad_args", f"--adopt needs {' and '.join(set_vars)} unset: a set variable wins over the "
                                    "folder's data or login.")
    pending = adopt_target(data)
    if pending is not None and pending != folder:
        raise PaceError("bad_args", f"An adopt from {data} into {pending} did not finish. Run `{_rerun(pending)}` "
                                    f"to move the rest there; if {pending} is gone, remove {data / ADOPTING} and "
                                    "retry.")
    resuming = adopt_pending(folder) or pending == folder
    entries, has_login = _sources(home)
    if not entries and not has_login and not resuming:
        raise PaceError("bad_args", f"Nothing to adopt: neither {data} nor {login} holds data.")
    for src in (data, login):
        if folder.is_relative_to(src.resolve()):
            raise PaceError("bad_args", f"{folder} is inside {src}, which --adopt moves. Pick a folder outside it.")
    reserved = {MARKER, ".gitignore"} | ({TOKENS_DIR} if has_login else set())
    if clash := sorted(p.name for p in entries if p.name in reserved):
        raise PaceError("bad_args", f"{data} holds {', '.join(clash)}, a name the folder keeps for its own files "
                                    f"or for the login from {login}. Move it away and retry.")
    dest = folder / DATA_DIR
    moves = [(p, dest / p.name) for p in entries] + ([(login, dest / TOKENS_DIR)] if has_login else [])
    if broken := [f"{src} -> {os.readlink(src)}" for src, dst in moves if src.is_symlink() and _breaks(src, dst, home, dest)]:
        raise PaceError("bad_args", f"{'; '.join(broken)}: moved into the folder, this symlink would point somewhere "
                                    "else. Replace it with what it points to and retry.")
    if resuming:
        if both := [f"{src} and {dst}" for src, dst in moves if dst.exists() or dst.is_symlink()]:
            raise PaceError("bad_args", f"An adopt into {folder} did not finish, and both sides hold an entry: "
                                        f"{'; '.join(both)}. Compare each pair and keep one (a move across "
                                        f"filesystems may leave either one partial), then run `{_rerun(folder)}` "
                                        "again.")
    elif held := _held(dest):
        raise PaceError("bad_args", f"{dest} already holds data ({', '.join(held)}); --adopt only moves data into a "
                                    "folder that has none.")
    return resuming


def _breaks(link: Path, dst: Path, home: Path, dest: Path) -> bool:
    """Whether the symlink `link`, moved to `dst`, would stop pointing where its target is once adopt is done: what
    is under ~/.pace ends under dest (also when an earlier run moved it), what is under ~/.garminconnect under
    dest/garmin, anything else stays. Lexical, with ~/.pace also by its real path (adopt empties a linked ~/.pace's
    target). A relative link to a sibling is fine, a relative one to outside or an absolute one into ~/.pace is not.
    Links inside a moved directory are not checked."""
    target = Path(os.readlink(link))
    now, after = Path(os.path.normpath(link.parent / target)), Path(os.path.normpath(dst.parent / target))
    data = home / ".pace"
    for src, moved in ((data, dest), (data.resolve(), dest), (home / ".garminconnect", dest / TOKENS_DIR)):
        if now.is_relative_to(src):
            return after != moved / now.relative_to(src)
    return after != now


def _locks(data: Path) -> list[Path]:
    """Every lock file under a data directory (rglob, so fit/no_rr.json.lock too)."""
    return sorted(p for p in data.rglob("*.lock") if p.is_file()) if data.is_dir() else []


@contextmanager
def _hold_locks(*dirs: Path) -> Iterator[None]:
    """Hold every lock under dirs for the block (best effort: pace locks only while writing).

    A lock another process holds is busy before the block starts, so before anything is written."""
    with ExitStack() as held:
        for lock in (lk for d in dirs for lk in _locks(d)):
            fh = held.enter_context(lock.open("rb"))
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PaceError("internal", f"{lock} is busy", hint=BUSY_HINT) from None
        yield


def _names_in(d: Path, skip_locks: bool = False) -> str:
    try:
        names = sorted(p.name for p in d.iterdir() if not (skip_locks and (_is_lock(p) or p.name == ADOPTING)))
    except FileNotFoundError:
        names = []
    except OSError as exc:
        return f"(could not list: {exc.strerror})"
    return ", ".join(names) or "nothing"


def _stopped(src: Path, dst: Path, reason: str, moved: list[str], home: Path, data_dir: Path) -> PaceError:
    """The error of an adopt that stopped half way: what moved, what is left, and how to finish by hand."""
    src_data, src_login = home / ".pace", home / ".garminconnect"
    rerun = _rerun(data_dir.parent)
    return PaceError(
        "internal",
        f"Adopt stopped moving {src} to {dst}: {reason}. Moved into {data_dir} by this run: "
        f"{', '.join(moved) or 'nothing'}. Left in {src_data}: {_names_in(src_data, skip_locks=True)}. "
        f"Left in {src_login}: {_names_in(src_login)}.",
        hint=f"Fix the cause, then run `{rerun}` again to move the rest; until then other pace commands that would "
             f"use {data_dir} or {src_data} are refused. Or finish by hand: move each entry left in {src_data}, "
             f"except *.lock files and {ADOPTING}, into "
             f"{data_dir}, and {src_login}, when it still holds the login, to {data_dir / TOKENS_DIR}; then run "
             f"`{rerun}` once more, which finds nothing left to move and finishes. If {dst} exists, compare it with "
             f"{src} before you move {src}: a move across filesystems copies, then deletes, so either may be a "
             "partial copy.")


def _home_journal(src_data: Path, body: bytes, folder: Path) -> bool:
    """Write the ~/.pace side of the journal (making ~/.pace when it is absent); False when one is there already,
    True when this run wrote it or none can be written (a dangling ~/.pace link, or a file there).
    An OSError removes a ~/.pace made here (_write_new removed a journal it created) and fails before anything
    moved."""
    made = False
    try:
        if not src_data.exists() and not src_data.is_symlink():
            try:
                src_data.mkdir(mode=0o700)
                made = True
            except FileExistsError:  # another adopt made it a moment ago: its journal decides below
                pass
        return _write_new(src_data / ADOPTING, body) if src_data.is_dir() else True
    except OSError as exc:
        if made:
            with suppress(OSError):
                src_data.rmdir()
        raise PaceError("internal", f"Adopt could not write its journal {src_data / ADOPTING}: "
                                    f"{exc.strerror or exc}. Nothing was moved.",
                        hint=f"Fix the cause, then run `{_rerun(folder)}` again.") from None


def _adopt(home: Path, data_dir: Path, resuming: bool) -> tuple[list[str], list[str]]:
    """Move ~/.pace's entries and the ~/.garminconnect login into data_dir; the caller holds the locks.

    Writes the journal on both sides before the first move, ~/.pace's first: its O_EXCL create is the mutex between
    two adopts (one that finds it there, unless resuming into the folder it names, moves nothing). Removes both after
    the last move; ~/.pace is made for it when only the login is moved, and removed with it.
    Returns the names this run moved (`garmin` for the login) and the source directories it could not remove."""
    src_data, src_login = home / ".pace", home / ".garminconnect"
    folder = data_dir.parent
    journal, src_journal = data_dir / ADOPTING, src_data / ADOPTING
    body = (json.dumps({"folder": str(folder)}) + "\n").encode()
    if not _home_journal(src_data, body, folder) and not (resuming and adopt_target(src_data) == folder):
        other = adopt_target(src_data)
        finish = (f"run `{_rerun(other)}` to finish the adopt it names" if other is not None
                  else f"remove {src_journal}, which names no folder pace can read,")
        raise PaceError("internal", f"{src_journal} is already there: another adopt is running, or stopped. This one "
                                    "moved nothing.",
                        hint=f"Wait for the other `pace init --adopt` to end. If none is running, {finish} and retry.")
    _write_new(journal, body)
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
    if adopt_target(src_data) == folder:  # ours (anything else there stopped this run before its first move)
        src_journal.unlink()
    left_behind = []
    for src in (src_data, src_login):
        if src.exists() or src.is_symlink():
            try:
                os.rmdir(src)
            except OSError:
                left_behind.append(str(src))
    journal.unlink(missing_ok=True)
    return sorted(moved), left_behind


def default_data_note(folder: Path, home: Path, env: Mapping[str, str]) -> str | None:
    """The hint for a folder with no data while ~/.pace or ~/.garminconnect holds some, given exactly when a
    fresh --adopt would pass on that count; None otherwise (also during an unfinished adopt), and when looking fails."""
    if any(env.get(v) for v in VARS) or adopt_target(home / ".pace") is not None:
        return None
    try:
        entries, has_login = _sources(home)
        held = _held(folder / DATA_DIR)
    except OSError:
        return None
    if held or not (entries or has_login):
        return None
    data, login = home / ".pace", home / ".garminconnect"
    what = (f"{data} holds data and {login} a login" if entries and has_login
            else f"{data} holds data" if entries else f"{login} holds a login")
    return (f"{what}, which this folder does not use. If they are this athlete's, run `{_rerun(folder)}` to move "
            "them in.")


def _notes(folder: Path, home: Path, env: Mapping[str, str]) -> list[str]:
    """What a pace init without --adopt tells the human: variables that win over the folder, an unfinished
    adopt, or default data the folder does not use."""
    data_dir, notes = folder / DATA_DIR, []
    for var, own, uses, fix in (("PACE_HOME", data_dir, "keep their data in", "the folder"),
                                ("GARMINTOKENS", data_dir / TOKENS_DIR, "use the login in", "the folder's login")):
        if value := env.get(var):
            try:
                path = Path(value).expanduser().absolute()
                same = path.resolve() == own.resolve()
            except (OSError, RuntimeError):  # a symlink loop, or ~ with no home: say it as given
                path, same = Path(value), False
            if not same:
                notes.append(f"{var} is set, so pace commands in this folder {uses} {path}, not {own}. "
                             f"Unset it to use {fix}.")
    pending = adopt_target(home / ".pace")
    if adopt_pending(folder) or pending == folder:
        notes.append(f"An adopt into this folder did not finish, and other pace commands here are refused until it "
                     f"does: run `{_rerun(folder)}` to move the rest.")
    elif pending is not None:
        notes.append(f"An adopt from {home / '.pace'} into {pending} did not finish: run `{_rerun(pending)}` to move "
                     "the rest there.")
    elif note := default_data_note(folder, home, env):
        notes.append(note)
    return notes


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
        folder = (cwd / target.expanduser()).resolve()
    _check_target(folder, home, given=target is not None)
    resuming = _check_adopt(folder, home, env) if adopt else False
    data_dir = folder / DATA_DIR
    with _hold_locks(home / ".pace", data_dir) if adopt else nullcontext():
        folder.mkdir(parents=True, exist_ok=True)
        data_dir.mkdir(exist_ok=True)
        data_dir.chmod(0o700)  # mkdir's mode is cut by the umask
        created = _write_new(data_dir / MARKER, (json.dumps({"created": date.today().isoformat()}) + "\n").encode())
        _write_new(data_dir / ".gitignore", GITIGNORE.encode())
        skills, replaced_links = _write_skills(folder)
        template = (resources.files("pace") / "templates" / "athlete-claude.md").read_bytes()
        claude_md = "written" if _write_new(folder / "CLAUDE.md", template) else "kept"
        adopted, left_behind = _adopt(home, data_dir, resuming) if adopt else (None, [])
    return {"folder": str(folder), "created": created, "skills": skills, "replaced_links": replaced_links,
            "claude_md": claude_md, "adopted": adopted, "left_behind": left_behind,
            "notes": [] if adopt else _notes(folder, home, env)}
