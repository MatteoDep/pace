# Athlete Folders Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One athlete per folder: `pace init DIR` sets a folder up (data, Garmin login, `CLAUDE.md`, coach skills), and every `pace` command run inside it uses that folder's data and login.

**Architecture:** A pure module `pace/folder.py` finds the nearest athlete folder above the current directory; `pace/config.py` resolves `PACE_HOME`, `TOKEN_STORE` and the new `FOLDER` from it at import, with the env vars still winning.
The skills move into the package (`pace/skills/`) so the wheel ships them; `pace/initfolder.py` copies them into a folder, writes the template `CLAUDE.md`, and adopts the default data.
The skill text becomes general (no facts about one athlete) and folder-aware.

**Tech Stack:** Python 3.14, typer, pytest, hatchling wheel.

**Spec:** `docs/superpowers/specs/2026-12-02-athlete-folders-design.md`

## Global Constraints

- `PACE_HOME` and `GARMINTOKENS` still win when set (non-empty), each for its own path.
- An athlete folder is a directory holding `.pace/folder.json`; the nearest one at or above the current directory wins; with none, behavior is exactly today's (`~/.pace`, `~/.garminconnect`).
- Folder data directory: `DIR/.pace`; folder login: `DIR/.pace/garmin`.
- Managed skills: `pace` and `dash`, copied (never linked) into `DIR/.claude/skills/`.
- Every command keeps the JSON envelope; `pace auth login` stays human-only and outside the envelope.
- Markdown: one sentence per line, ASCII only, no em dashes or unicode arrows.
- Public repo: synthetic ids and synthetic token file contents only; never read the real `~/.garminconnect` or `~/.pace`.
- Work in the worktree `~/projects/trainscout-wt/athlete-folders` (branch `athlete-folders`); never in `~/projects/trainscout`, which the installed `pace` and the live coach use.
- Run tests from the worktree root with `~/projects/trainscout/.venv/bin/python -m pytest -q` (it imports the worktree's `pace`); never `uv sync`.
- Every commit: suite green, `~/projects/trainscout/.venv/bin/ruff check .` clean, and `~/projects/trainscout/.venv/bin/ty check <touched pace files>` with no new diagnostics (master has 113 in `pace/`).
- uv commands (`uv lock`, `uv build`, `uv venv`, `uv pip`) are run by the controller, not task implementers, always with `--no-config`.
- No test may touch the real home: `HOME`, `home=` and cwd always point into `tmp_path`.
- Commits: conventional messages, no Claude attribution of any kind.

**Spec correction (technical):** the spec says init creates `.pace/garmin/`.
It must not: `auth status` reports `logged_in` from the token store's existence, so an empty `garmin/` would read as logged in.
`.pace/` is created 0700, which protects `garmin/` when `pace auth login` (garth) creates it.

## Review Focus

1. A fresh athlete folder: `pace auth status` there says `logged_in: false` (no empty `garmin/` dir). Test in Task 3.
2. `pace init --adopt` while a `/loop` session holds a pace lock: refused as busy, nothing moved. Test in Task 3.
3. A command run from a subdirectory of the athlete folder (`~/training/notes`) acts for that athlete, also as a real process (import-time resolution). Test in Task 1.
4. An existing user without folders: a `.pace` directory without the marker (as `~/.pace` itself) is not an athlete folder. Test in Task 1.
5. Re-running `pace init` on `~/training`, whose `.claude/skills` is today an absolute symlink into this repo (so its files are byte-identical to the package's): the link counts as out of date, is replaced by copies, and the repo's files are untouched. Test in Task 3.
6. A `.pace/folder.json` planted by another user in a shared ancestor (`/tmp`): ignored, so the login never lands in a directory another user controls. Test in Task 1.

**Changes after the plan review (2026-12-02):** worktree rule; symlinks make skills out of date; refusals for a symlinked `.pace`, ancestors of HOME and targets inside the adopted dirs; folders owned by another user ignored; adopt takes every lock under `~/.pace`, runs last, removes source dirs only when empty, and a conftest guard keeps tests off the real home; `pace auth login` fixed in Task 1; `pace init` in reference.md in Task 3; every `pace auth login` mention folder-aware; LT1 method rule as in the spec; wheel installed and smoke-tested outside the editable layout; `requests` declared too; `uv --no-config`.

---

### Task 1: Folder discovery and path resolution

**Files:**
- Create: `pace/folder.py`
- Modify: `pace/config.py:10-13`, `pace/auth.py:21,83,118` and `pace/commands/auth.py:29` (use `config.TOKEN_STORE`, drop the by-name import; `auth login` reads `auth_mod.TOKEN_STORE` today)
- Modify: `tests/test_cli.py:19` (drop the `pace.auth.TOKEN_STORE` monkeypatch), `tests/conftest.py` (autouse: `pace.config.FOLDER` is None, so a clone inside an athlete folder stays hermetic)
- Test: `tests/test_folder.py`

**Interfaces:**
- Produces:
  - `pace.folder.DATA_DIR = ".pace"`, `MARKER = "folder.json"`, `TOKENS_DIR = "garmin"`
  - `class Paths(NamedTuple): pace_home: Path; token_store: Path; folder: Path | None`
  - `find_folder(start: Path) -> Path | None`: `start` and its parents, first directory `d` with `(d / DATA_DIR / MARKER).is_file()` and `(d / DATA_DIR).stat().st_uid == os.getuid()`; a marker owned by another user is skipped and the walk goes on.
  - `resolve(env: Mapping[str, str], cwd: Path | None, home: Path) -> Paths`; an empty env value counts as unset; `cwd=None` means no folder.
  - `pace.config.FOLDER: Path | None` next to `PACE_HOME`, `CACHE_DB`, `CONFIG_FILE`, `TOKEN_STORE`; `Path.cwd()` raising `OSError` (deleted cwd) means `cwd=None`.
- `pace/folder.py` imports nothing from `pace` (config imports it at startup).

- [ ] **Step 1: Write the failing tests**

```python
def _folder(p: Path) -> Path:
    (p / ".pace").mkdir(parents=True)
    (p / ".pace" / "folder.json").write_text("{}")
    return p

def test_no_folder_uses_home_defaults(tmp_path):
    h = tmp_path / "h"
    assert resolve({}, tmp_path / "x", h) == Paths(h / ".pace", h / ".garminconnect", None)

def test_subdirectory_resolves_to_its_folder(tmp_path):
    ath = _folder(tmp_path / "ath"); deep = ath / "notes" / "old"; deep.mkdir(parents=True)
    assert resolve({}, deep, tmp_path / "h") == Paths(ath / ".pace", ath / ".pace" / "garmin", ath)

def test_nearest_folder_wins(tmp_path):
    outer = _folder(tmp_path / "a"); inner = _folder(outer / "b")
    assert find_folder(inner / ".pace") == inner and find_folder(outer) == outer

def test_dot_pace_without_marker_is_not_a_folder(tmp_path):
    (tmp_path / "h" / ".pace").mkdir(parents=True)
    assert find_folder(tmp_path / "h") is None

def test_env_wins_each_path_on_its_own(tmp_path):
    ath = _folder(tmp_path / "ath")
    p = resolve({"PACE_HOME": str(tmp_path / "data")}, ath, tmp_path / "h")
    assert p.pace_home == tmp_path / "data" and p.token_store == ath / ".pace" / "garmin" and p.folder == ath

def test_empty_env_counts_as_unset(tmp_path):
    ath = _folder(tmp_path / "ath")
    assert resolve({"PACE_HOME": "", "GARMINTOKENS": ""}, ath, tmp_path / "h").pace_home == ath / ".pace"

def test_no_cwd_means_no_folder(tmp_path):
    assert resolve({}, None, tmp_path / "h").folder is None

def test_folder_owned_by_another_user_is_ignored(tmp_path, monkeypatch):
    ath = _folder(tmp_path / "ath")
    monkeypatch.setattr("os.getuid", lambda: (ath / ".pace").stat().st_uid + 1)
    assert find_folder(ath) is None

def test_process_started_in_a_subdirectory_uses_the_folder(tmp_path):
    ath = _folder(tmp_path / "ath"); sub = ath / "notes"; sub.mkdir()
    env = {k: v for k, v in os.environ.items() if k not in ("PACE_HOME", "GARMINTOKENS")} | {
        "HOME": str(tmp_path / "h"), "PYTHONPATH": str(ROOT)}  # ROOT = the worktree, not the editable install
    out = subprocess.run([sys.executable, "-m", "pace", "auth", "status"], cwd=sub, env=env,
                         capture_output=True, text=True, check=True)
    data = json.loads(out.stdout)["data"]
    assert data["token_store"] == str(ath / ".pace" / "garmin") and data["logged_in"] is False
```

- [ ] **Step 2: Run and see them fail**

Run: `~/projects/trainscout/.venv/bin/python -m pytest tests/test_folder.py -q`
Expected: FAIL (`ModuleNotFoundError: pace.folder`).

- [ ] **Step 3: Implement `pace/folder.py`, wire `pace/config.py`, make `pace/auth.py` and `pace/commands/auth.py` read `config.TOKEN_STORE`, drop the stale monkeypatch in `tests/test_cli.py`, add the conftest fixture**

- [ ] **Step 4: Run the new tests and the full suite, ruff and ty**

Run: `~/projects/trainscout/.venv/bin/python -m pytest -q`
Expected: all pass (1065 today, plus the new ones).

- [ ] **Step 5: Commit**

```bash
git add pace/folder.py pace/config.py pace/auth.py pace/commands/auth.py tests/test_folder.py tests/test_cli.py tests/conftest.py
git commit -m "feat: resolve data and login from the nearest athlete folder"
```

### Task 2: Ship the skills and the CLAUDE.md template in the package

**Files:**
- Move: `.claude/skills/pace/` to `pace/skills/pace/`, `.claude/skills/dash/` to `pace/skills/dash/` (`git mv`)
- Create: `.claude/skills` as a relative symlink to `../pace/skills`
- Create: `pace/templates/athlete-claude.md`
- Modify: `tests/test_skill.py:10,16` (paths), `pyproject.toml` (declare `garth` and `requests`), `uv.lock`
- Test: `tests/test_skill.py`

**Interfaces:**
- Produces: package files `pace/skills/{pace,dash}/...` and `pace/templates/athlete-claude.md`, found at runtime with `importlib.resources.files("pace")`.

- [ ] **Step 1: Write the failing tests in `tests/test_skill.py`**

```python
def test_repo_skills_link_to_the_package():
    link = ROOT / ".claude" / "skills"
    assert link.is_symlink() and os.readlink(link) == "../pace/skills"
    assert (link / "pace" / "SKILL.md").is_file() and (link / "dash" / "SKILL.md").is_file()

def test_template_starts_the_coach_except_for_dash():
    text = (ROOT / "pace" / "templates" / "athlete-claude.md").read_text()
    assert "invoke the `pace` skill and follow its Session start" in text and "`/dash`" in text
```

- [ ] **Step 2: Run and see them fail**

Run: `~/projects/trainscout/.venv/bin/python -m pytest tests/test_skill.py -q -k "link or template"`
Expected: FAIL.

- [ ] **Step 3: Move the skills, create the link, write the template, point `SKILL_DIR` and `DASH` at `ROOT / "pace" / "skills"`**

Template: `cp ~/training/CLAUDE.md pace/templates/athlete-claude.md`, then `diff` the two (no differences).
The template's name must not be `CLAUDE.md`: Claude Code would load it as memory in this repo's own sessions.

- [ ] **Step 4 (controller): Declare `garth>=0.5` and `requests>=2` in `pyproject.toml` dependencies, run `uv lock --no-config`**

Expected: the `uv.lock` diff only adds the two names (and their specifiers) to the `pace-cli` entry; `grep -ci codeartifact uv.lock` prints 0.
If `uv lock` fails, stop and report; do not run `uv sync`.

- [ ] **Step 5 (controller): Check the wheel's contents**

Run, with `S` set to a scratch directory:
`uv build --no-config --wheel --out-dir "$S/wheel" && unzip -l "$S"/wheel/*.whl | grep -E "pace/(skills/(pace|dash)/SKILL.md|templates/athlete-claude.md)"`
Expected: three lines.
The install smoke test comes after Task 4 (see the last section).

- [ ] **Step 6: Full suite, ruff, then commit**

Run: `~/projects/trainscout/.venv/bin/python -m pytest -q`; expected: all pass.

```bash
git add -A .claude/skills pace/skills pace/templates tests/test_skill.py pyproject.toml uv.lock
git commit -m "build: ship the coach skills and the athlete CLAUDE.md template in the package"
```

### Task 3: `pace init`

**Files:**
- Create: `pace/initfolder.py`, `pace/commands/init.py`
- Modify: `pace/cli.py` (register `init` as a top-level command), `pace/commands/schema.py` (command entry, `known`, a `folder` block, the local-writes note), `pace/skills/pace/reference.md` (a row for `pace init`, required by `test_every_group_and_command_in_reference`)
- Modify: `tests/conftest.py` (autouse guard: `pace.initfolder._adopt` fails the test when `home` resolves to the real home recorded at import, in the style of the existing `_no_real_fit_dir` guard)
- Test: `tests/test_init.py`

**Interfaces:**
- Consumes: `pace.folder.find_folder`, `DATA_DIR`, `MARKER`, `TOKENS_DIR` (Task 1); package files (Task 2).
- Produces:
  - `pace.initfolder.MANAGED = ("pace", "dash")`
  - `skills_current(folder: Path) -> bool`: False when `.claude`, `.claude/skills` or a managed dir is a symlink; otherwise, for each managed name, the same relative file paths and identical bytes in `folder/.claude/skills/<name>` and the package copy, ignoring names that start with `.` and `__pycache__`.
  - `init_folder(target: Path | None, adopt: bool, *, cwd: Path, home: Path, env: Mapping[str, str]) -> dict[str, Any]` returning `{"folder": str, "created": bool, "skills": "written" | "refreshed" | "unchanged", "claude_md": "written" | "kept", "adopted": list[str] | None, "left_behind": list[str]}`; refusals raise `PaceError`.
  - `_adopt(home: Path, data_dir: Path) -> tuple[list[str], list[str]]` (moved names, paths left behind); `init_folder` calls it as a module attribute so the conftest guard can wrap it.
  - CLI: `pace init [DIR] [--adopt]`, `data` = the dict above.

Behavior (from the spec), checked in this order, all refusals before any write:
- `home` is compared as `home.resolve()`.
- `target` None: the folder found from `cwd`, else `bad_args` naming `pace init DIR` and `pace init .`.
- `target` given: `expanduser().resolve()`; `bad_args` for `home`, an ancestor of `home` (it would capture every directory under it), a filesystem root, an existing non-directory, a path whose parent is inside another athlete folder, and a `target/.pace` that is a symlink.
- `--adopt`: `bad_args` when `PACE_HOME` or `GARMINTOKENS` is set (non-empty), when neither `home/.pace` nor `home/.garminconnect` has anything to move, when the target is inside either of them, or when `target/.pace` holds anything besides `folder.json` and `.gitignore`.
- Writes, in this order: `target/.pace` with mode 0700 (chmod after mkdir, umask), `folder.json` (`{"created": "<YYYY-MM-DD>"}`) and `.gitignore` (`garmin/`, `cache.db*`, `*.lock`, `*.tmp`, one per line) when missing, never `garmin/`; then the skills; then `CLAUDE.md`; the adopt last.
- Skills: `unchanged` when `skills_current`; otherwise unlink any symlink at `.claude`, `.claude/skills` or a managed dir (never its target), remove the managed dirs, copy the package's; `written` when no managed dir existed before, else `refreshed`.
  Other entries in `.claude/skills/` are left alone.
- `CLAUDE.md`: write the template when there is no `CLAUDE.md` (`exists()` or `is_symlink()`, so a dangling link counts as present): `written`; else `kept`.
- Adopt (best effort against other pace processes, which lock only while writing): take every `*.lock` under `home/.pace` (`rglob`, so `fit/no_rr.json.lock` too) with `LOCK_EX | LOCK_NB` and hold them through the move; a held lock is `PaceError("internal", "<name> is busy", hint="Another pace process (a /loop session?) is using the data; stop it and retry.")` before anything moves.
  `shutil.move` each entry of `home/.pace` except lock files into `target/.pace/`, and `home/.garminconnect` to `target/.pace/garmin`; delete the lock files; remove the source dirs with `rmdir` only (never `rmtree`), and list anything still there in `left_behind`.
  A failure mid-move raises `PaceError("internal", ...)` naming what was already moved.
  `adopted` lists the moved names (`garmin` for the login).
- `created`: the folder had no marker before this run.

- [ ] **Step 1: Write the failing tests** (HOME, cwd and env always point into `tmp_path`)

```python
def test_new_folder_layout(tmp_path): ...
    # r = init_folder(tmp_path/"ath", False, cwd=tmp_path, home=tmp_path/"h", env={})
    # r == {"folder": str(ath), "created": True, "skills": "written", "claude_md": "written", "adopted": None, "left_behind": []}
    # (ath/".pace").stat().st_mode & 0o777 == 0o700; not (ath/".pace"/"garmin").exists()
    # (ath/".pace"/".gitignore").read_text().split() == ["garmin/", "cache.db*", "*.lock", "*.tmp"]
    # (ath/"CLAUDE.md").read_text() == template; skills_current(ath) is True

def test_second_run_keeps_claude_md_and_changes_nothing(tmp_path): ...
    # edit CLAUDE.md; second run: created False, skills "unchanged", claude_md "kept", text preserved

def test_refresh_from_inside_restores_edited_skills_and_spares_other_skills(tmp_path): ...
    # edit .claude/skills/pace/SKILL.md, add .claude/skills/pace/extra.md and .claude/skills/mine/SKILL.md
    # skills_current False; init_folder(None, False, cwd=ath/"notes") -> "refreshed"; extra.md gone; mine kept; current True

def test_symlinked_skills_dir_is_replaced_not_followed(tmp_path): ...
    # elsewhere/pace/SKILL.md = "sentinel"; ath/.claude/skills -> elsewhere (absolute link)
    # after init: .claude/skills is a real dir, skills_current True, elsewhere/pace/SKILL.md still "sentinel"

def test_link_to_identical_skills_is_still_replaced(tmp_path): ...
    # copytree the package skills to elsewhere/; ath/.claude/skills -> elsewhere (the ~/training case)
    # skills_current(ath) is False; init -> "refreshed"; .claude/skills is a real dir; elsewhere unchanged

def test_dangling_claude_md_link_is_kept(tmp_path): ...
    # ath/CLAUDE.md -> tmp/missing.md (dangling); init -> claude_md "kept"; tmp/missing.md not created

def test_refusals_write_nothing(tmp_path): ...
    # parametrize: (None, cwd outside any folder), (home), (an ancestor of home), (Path("/")), (a file),
    # (inside another folder), (target/.pace is a symlink), (--adopt with target inside h/.pace)
    # each raises PaceError code bad_args; tmp tree unchanged

def test_adopt_moves_data_and_login(tmp_path): ...
    # h/.pace: diary.json, plan.json, dashboard/recipe.json, diary.json.lock, fit/no_rr.json.lock; h/.garminconnect/oauth1_token.json = '{"synthetic": 1}'
    # adopted == sorted names incl. "garmin"; ath/.pace/diary.json and ath/.pace/garmin/oauth1_token.json exist
    # no lock file moved; h/.pace and h/.garminconnect gone; left_behind == []

def test_adopt_refusals(tmp_path): ...
    # env PACE_HOME set; env GARMINTOKENS set; nothing to adopt; ath/.pace/diary.json already there -> bad_args, nothing moved

def test_adopt_refused_while_a_lock_is_held(tmp_path): ...
    # parametrize the lock: h/.pace/diary.json.lock and h/.pace/fit/no_rr.json.lock
    # hold fcntl.flock(LOCK_EX) on it in the test -> PaceError internal, "busy" in message; nothing moved

def test_adopt_reports_what_it_could_not_remove(tmp_path, monkeypatch): ...
    # monkeypatch the rmdir initfolder uses to raise OSError for h/.pace
    # -> ok, left_behind == [str(h/".pace")]; shutil.rmtree never called (patch it to fail the test)

def test_fresh_folder_is_not_logged_in(tmp_path, monkeypatch): ...
    # after init, monkeypatch pace.config.TOKEN_STORE = ath/.pace/garmin; `pace auth status` logged_in False

def test_cli_init_envelope_and_tilde(tmp_path, monkeypatch): ...
    # HOME=tmp/h, PACE_HOME/GARMINTOKENS deleted; runner.invoke(app, ["init", "~/ath"]) -> ok, data.folder == str(tmp/h/ath)
```

Test names and assertions above are the contract; write each body in the style of `tests/test_cli.py`.

- [ ] **Step 2: Run and see them fail**

Run: `~/projects/trainscout/.venv/bin/python -m pytest tests/test_init.py -q`
Expected: FAIL (`ModuleNotFoundError: pace.initfolder`).

- [ ] **Step 3: Implement `pace/initfolder.py` and `pace/commands/init.py`, register `init` in `pace/cli.py`, add the conftest guard**

The command passes `Path.cwd()`, `Path.home()` and `os.environ`; the package dirs come from `importlib.resources.files("pace") / "skills"` and `/ "templates" / "athlete-claude.md"`.

- [ ] **Step 4: Schema and reference**

Add to `STATIC_COMMANDS` in `pace/commands/schema.py`:

```python
{"name": "init", "help": "Create or refresh an athlete folder: DIR/.pace (this athlete's data and Garmin login), CLAUDE.md (kept when present) and the coach skills pace and dash in DIR/.claude/skills (replaced when they differ from the installed pace; other skills are left alone). Without DIR, refreshes the athlete folder the current directory is in. --adopt moves the default data (~/.pace) and login (~/.garminconnect) into the folder; a human step, never run by the coach. data = {folder, created, skills: written|refreshed|unchanged, claude_md: written|kept, adopted, left_behind}.", "keyed": "none", "args": ["[DIR]"], "flags": ["--adopt"], "default_fields": [], "series": [], "ttl_s": 0, "local_write": True},
```

Add `init` to the local-writes note (line 80: "local_write commands (diary, plan edits, zones, init)").
Add `"init"` to `known` and to `groups` ("Athlete folders: create or refresh one; adopt the default data."), and a top-level block:

```python
"folder": {"data_dir": ".pace", "marker": ".pace/folder.json", "token_store": ".pace/garmin",
           "rule": "the nearest athlete folder at or above the current directory; PACE_HOME and GARMINTOKENS win when set; no folder: ~/.pace and ~/.garminconnect",
           "managed_skills": ["pace", "dash"]},
```

Add a `pace/skills/pace/reference.md` row for `pace init` in the style of its other rows: refreshes the skills when `auth status` says `skills_current` false; `--adopt` is the user's own step.

- [ ] **Step 5: Full suite (includes `test_every_cli_command_is_in_schema` and `test_every_group_and_command_in_reference`), ruff, ty, then commit**

Run: `~/projects/trainscout/.venv/bin/python -m pytest -q`; expected: all pass.

```bash
git add pace/initfolder.py pace/commands/init.py pace/cli.py pace/commands/schema.py pace/skills/pace/reference.md tests/test_init.py tests/conftest.py
git commit -m "feat: pace init creates, refreshes and adopts athlete folders"
```

### Task 4: Folder-aware `auth status`, `auth login` and the login hint

**Files:**
- Modify: `pace/commands/auth.py` (status fields, login lines), `pace/envelope.py` (`auth_required` hint), `pace/commands/schema.py` (`auth status` help)
- Test: `tests/test_cli.py` or `tests/test_init.py`

**Interfaces:**
- Consumes: `config.FOLDER` (Task 1), `initfolder.skills_current` (Task 3).
- Produces: `auth status` data gains `folder` (`str | None`), `skills_current` (`bool | None`, null outside a folder) and `pace_home` (the data directory in use).

- [ ] **Step 1: Write the failing tests**

```python
def test_auth_status_reports_folder_and_skill_freshness(tmp_path, monkeypatch):
    # init_folder(ath); monkeypatch pace.config.FOLDER = ath and pace.config.PACE_HOME = ath/".pace"
    # status data: folder == str(ath), pace_home == str(ath/".pace"), skills_current True; edit a managed file -> False
    # FOLDER None -> folder None and skills_current None

def test_auth_required_hint_names_the_folder(monkeypatch, tmp_path):
    # FOLDER = tmp/"my ath": PaceError("auth_required", "x").hint contains f"cd {shlex.quote(str(tmp/'my ath'))} && pace auth login"
    # FOLDER None: the hint is today's text

def test_login_says_which_folder(monkeypatch, tmp_path, capsys):
    # patch auth_mod.init_api to return object(); FOLDER = ath, TOKEN_STORE = t
    # -> output contains f"Athlete folder: {ath}" and str(t)
    # FOLDER None -> output contains "Not inside an athlete folder" and str(t)
```

- [ ] **Step 2: Run and see them fail**

Run: `~/projects/trainscout/.venv/bin/python -m pytest -q -k "folder_and_skill or hint_names or which_folder"`
Expected: FAIL.

- [ ] **Step 3: Implement**

- `auth status`: add the three fields.
- `auth login`: before the login, print `Athlete folder: <FOLDER> (login stored at <TOKEN_STORE>)`, or `Not inside an athlete folder: the login goes to <TOKEN_STORE> (pace init DIR creates a folder).`; keep the existing "Logged in. Tokens stored at ..." line.
- `PaceError`: when `code == "auth_required"`, no explicit hint, and `config.FOLDER` is set, the hint is ``f"Ask the user to run `cd {shlex.quote(str(FOLDER))} && pace auth login` in their own terminal (interactive MFA). Do not run it yourself."``; read `config.FOLDER` at error time, not at import.
- Schema `auth status` help: `"Whether tokens exist. data = {logged_in, token_store, oauth2_expires_at, folder (the athlete folder, or null), skills_current (null outside a folder), pace_home (the data directory in use)}. If logged_in is false, the USER must run `pace auth login` in the athlete folder."`

- [ ] **Step 4: Full suite, ruff, ty, then commit**

Run: `~/projects/trainscout/.venv/bin/python -m pytest -q`; expected: all pass.

```bash
git add pace/commands/auth.py pace/envelope.py pace/commands/schema.py tests/
git commit -m "feat: auth status and login name the athlete folder"
```

### Task 5: General, folder-aware skills and the `devices` profile key

**Files:**
- Modify: `pace/diary.py:16-18` (`devices` after `preferences` in `PROFILE_KEYS`; not a bookkeeping key)
- Modify: `pace/skills/pace/SKILL.md`, `coaching.md`, `reference.md`, `dashboard.md`, `pace/skills/dash/SKILL.md`
- Test: `tests/test_skill.py`, `tests/test_diary.py` (or the existing diary test file)

**Interfaces:**
- Consumes: `pace init`, `auth status` `folder` and `skills_current` (Tasks 3-4).
- Produces: profile key `devices` (free text, set with `pace diary set devices TEXT`).

- [ ] **Step 1: Write the failing tests**

```python
ATHLETE_FACTS = re.compile(r"(?i)forerunner|fenix|epix|vivoactive|venu|instinct|enduro|coros|polar|suunto|"
                           r"this athlete|their ramp|2026-09-09")

def test_skills_hold_no_athlete_facts():
    for f in sorted((ROOT / "pace" / "skills").rglob("*.md")):
        hits = [l for l in f.read_text().splitlines() if ATHLETE_FACTS.search(l)]
        assert not hits, (f.name, hits)

def test_skills_need_no_repo_files():
    base = "https://github.com/MatteoDep/pace/blob/master/"
    for f in sorted((ROOT / "pace" / "skills").rglob("*.md")):
        for l in f.read_text().splitlines():
            assert "CONTRACT.md" not in l.replace(base + "docs/CONTRACT.md", ""), (f.name, l)
            assert "docs/superpowers" not in l.replace(base + "docs/superpowers", ""), (f.name, l)

def test_session_start_is_folder_aware():
    lines = SKILL.read_text().splitlines()
    assert _line_with(lines, "cd <folder> && pace auth login")
    assert _line_with(lines, "skills_current", "pace init", "next session")
    assert _line_with(lines, "`folder` is null", "athlete folder")
    assert _line_with(lines, "--adopt", "never")

def test_every_login_instruction_names_the_folder():
    # every skill line telling the user to run `pace auth login` also names the folder or the error's hint
    for f in sorted((ROOT / "pace" / "skills").rglob("*.md")):
        for l in f.read_text().splitlines():
            if "auth login" in l and "run" in l:
                assert "<folder>" in l or "hint" in l, (f.name, l)

def test_intake_asks_for_devices():
    assert _line_with(SKILL.read_text().splitlines(), "pace device list", "devices", "chest strap")

def test_dashboard_bundle_path_comes_from_export():
    text = DASHBOARD.read_text()
    assert "${PACE_HOME" not in text and "$HOME/.pace" not in text

def test_devices_is_a_profile_key(...):  # in the diary tests
    # pace diary set devices "watch X; chest strap on most runs" -> ok; diary show profile has it; schema profile_keys has "devices"
```

`_line_with(lines: list[str], *words)` in `tests/test_skill.py` returns the first line holding every word and fails the test when there is none.

- [ ] **Step 2: Run and see them fail**

Run: `~/projects/trainscout/.venv/bin/python -m pytest tests/test_skill.py -q`
Expected: FAIL on the new tests, with the athlete-fact hits listed.

- [ ] **Step 3: Add `devices` to `PROFILE_KEYS`**

- [ ] **Step 4: Rewrite the skill text**

General rules, not facts about one athlete:
- `SKILL.md` 18-20: read the profile's `devices`; the watch decides which data exist (some watches record no HRV status, sleep score or Garmin lactate threshold) and a chest strap decides whether FIT files hold RR intervals (alpha1 needs them); use resting HR, sleep, RPE/feel and load, and HRV and the sleep score only when rows have them.
- `SKILL.md` 186-187, the LT1 test choice follows the data (spec): no chest strap (per `devices`): the drift test (F1); a strap and alpha1 not marked unreliable by `pace zones show`: offer F1 or the ramp (F3), each with its evidence grade from coaching.md; alpha1 marked unreliable: F1. Alpha1 can fail on ramps from step interference (methods doc section 6), which pace detects and marks.
- `coaching.md`: "For this athlete:" becomes "In practice:" (line 4 says "what it means in practice"); line 79-80 the general HRV rule; the section "What was observed on this athlete" becomes evidence ("during pace's development, one athlete, one ramp", no date), and its closing rule becomes the LT1 rule above.
- `reference.md` 87: "(absent on watches without HRV status)".
- Intake: `devices` in the profile key list; read `pace device list` first, then ask only about chest straps or other sensors, then `pace diary set devices ...`; an unset `devices` is a gap like any other.

Folder-aware rules:
- Session start, login: "send one message asking the user to run `cd <folder> && pace auth login` in their own terminal (`folder` from `pace auth status`; plain `pace auth login` when it is null)".
- The other login instructions name the folder too: `reference.md` 25 (the `auth` row), `dashboard.md` 26, and `dash/SKILL.md` 53, whose reply becomes "Garmin login expired: " plus the command in the `auth_required` error's hint (Task 4 puts the folder there; `/dash` cannot run `auth status`). Keep the `auth_required` phrase that `test_dash_flow` checks.
- Session start, after `auth status`: when `skills_current` is false, say once that pace was updated and offer to run `pace init`; the new skills load from the next session.
- Session start, empty data: when `folder` is null and the diary is empty, ask whether the user meant to work in an athlete folder before starting an intake (`pace init DIR` creates one).
- The coach never runs `pace init --adopt`; that is the user's own step.
- `dashboard.md` line 9: the bundle path is the `path` in the `pace export` result; lines 4 and 81 name the recipe as `dashboard/recipe.json` in the athlete's data directory (`pace export --init` returns its path).
- `dashboard.md` 81 CONTRACT reference and `coaching.md` 103 zones-methods reference become links under `https://github.com/MatteoDep/pace/blob/master/`.

Sweep all five skill files with `grep -n -i -E "forerunner|this athlete|their|chest strap|auth login|docs/|PACE_HOME|~/.pace|20[0-9]{2}-"` and fix any other athlete fact or repo-only reference the tests do not catch (format examples such as `SKILL.md` 138 `Sleep, 2026-11-01 to 2026-11-14` are fine).
Line limits: `SKILL.md` must stay within the test's 250 lines (227 today), `dash/SKILL.md` within 70 (60 today).

- [ ] **Step 5: Full suite, ruff, then commit**

Run: `~/projects/trainscout/.venv/bin/python -m pytest -q`; expected: all pass.

```bash
git add pace/diary.py pace/skills tests/
git commit -m "feat: general, folder-aware coach skills; devices profile key"
```

### Task 6: README and CONTRACT

**Files:**
- Modify: `README.md`, `docs/CONTRACT.md`
- Test: `tests/test_skill.py`

- [ ] **Step 1: Write the failing test**

```python
def test_readme_gets_a_new_person_started():
    text = (ROOT / "README.md").read_text()
    for phrase in ("uv tool install --python 3.14 git+https://github.com/MatteoDep/pace", "pace init ~/training",
                   "pace init ~/training --adopt", "uv tool upgrade pace-cli", "Linux, macOS or WSL", "GARMINTOKENS"):
        assert phrase in text, phrase
```

- [ ] **Step 2: Run and see it fail**

Run: `~/projects/trainscout/.venv/bin/python -m pytest tests/test_skill.py -q -k readme`
Expected: FAIL.

- [ ] **Step 3: Write the docs**

README:
- A "Getting started" section first: the spec's five commands (`uv tool install --python 3.14 git+https://github.com/MatteoDep/pace`, `pace init ~/training`, `cd ~/training`, `pace auth login`, `claude`), then saying hi to the coach.
- Also: prerequisites (uv and Claude Code installed); Linux, macOS or WSL only, Python 3.14 (uv fetches it); upgrading (`uv tool upgrade pace-cli`, then the coach offers `pace init`); one folder per athlete; moving to a new machine (copy the folder, `pace auth login` again if asked); adopting existing data (`pace init ~/training --adopt`, after stopping any `/loop` session and other pace processes: the busy check is best effort).
- The auth section: the login lives in the athlete folder (`.pace/garmin`), else `~/.garminconnect`.
- `PACE_HOME` mentions (lines 82, 117-119): the athlete folder's `.pace`, else `~/.pace`, and `PACE_HOME` overrides.
- The current Install section becomes the development install; the "Claude Code skills" section says the skills live in `pace/skills/` and `.claude/skills` links there, drops the optional `~/.claude/skills` link, and says scripts that need a login (`scripts/record_fixtures.py`) run from inside an athlete folder or with `GARMINTOKENS` set.

CONTRACT: a short "Athlete folders" section with the resolution rule, `pace init` (behavior and `data`), and the two new `auth status` fields.

Run the new prose through the `humanizer:humanizer` skill (docs register: neutral and plain), keep one sentence per line.

- [ ] **Step 4: Full suite, then commit**

Run: `~/projects/trainscout/.venv/bin/python -m pytest -q && ~/projects/trainscout/.venv/bin/ruff check .`; expected: all pass, ruff clean.

```bash
git add README.md docs/CONTRACT.md tests/test_skill.py
git commit -m "docs: getting started with athlete folders"
```

### After the branch: review, PR, migration

- [ ] Install smoke test (controller), outside the editable layout, with `S` from Task 2:
  `uv build --no-config --wheel --out-dir "$S/wheel"`, `uv venv --no-config --python 3.14 "$S/venv"`, `uv pip install --no-config -p "$S/venv" "$S"/wheel/*.whl`; then with `HOME="$S/h"` and `PACE_HOME`/`GARMINTOKENS` unset: `"$S/venv/bin/pace" init "$S/h/ath"` gives `skills: written`, `claude_md: written`; from `"$S/h/ath"`, `"$S/venv/bin/pace" auth status` gives `folder` `$S/h/ath`, `skills_current` true, `logged_in` false.
- [ ] Whole-branch review on `model: fable` (fresh agent, not a fork) with the spec, this plan and the diff; verify each finding before acting.
- [ ] `grep` the diff for real Garmin ids and real token content before pushing.
- [ ] Push and open a PR (humanized body, no attribution lines).
- [ ] After the user merges, with their go-ahead: stop any `/loop` session in `~/training`; run `pace init ~/training --adopt`; check `pace auth status` from `~/training` (`logged_in` true, `folder` `~/training`, `skills_current` true) and `pace diary show`.
  Check `pace zones show`: if it does not mark alpha1 unreliable, add a diary note recording that on one 13-step ramp alpha1 did not fall with intensity (step interference) and that the drift test is preferred for LT1, so the general F3-first rule does not change his coaching.
  Then set `devices` (Forerunner 55 without HRV status, sleep score or Garmin lactate threshold; chest strap on almost every run); start a coach session and run `/dash` once; update the memory note `coach-runs-in-training-folder`.

## Execution notes (2026-12-02)

Executed task by task with a fresh implementer and a task review each, then a whole-branch review on fable and one fix wave.
Rulings made during execution:
- Task 2: the controller ran the uv steps (`uv lock --no-config`, the wheel build) and committed them separately.
- Task 5: the brand names in `ATHLETE_FACTS` carry word boundaries, since a bare "polar" matches "polarized".
- Task 3: `pace init` got a line in SKILL.md `## Writes`, which `test_writes_section_complete` requires for every local-write command.
- Task 3: extra refusals approved: for the folder found from cwd, for `folder.json`, `.gitignore` or `garmin` collisions in `~/.pace`; an empty `~/.garminconnect` is nothing to move; nested lock files are removed at the destination; the three written files use `open("xb")`.
- Task 3: `--adopt` takes its locks right after the refusals and before the first write, so a busy lock leaves nothing behind.
- Task 5: the LT1 test choice follows the zones methods doc (sections 9a and 14.8): ramp first, then one drift test at the ramp's LT1 HR, with a chest strap and alpha1 not marked unreliable; the drift test alone otherwise.
- Task 5: the folder question comes before the login message at session start, so a session outside any folder never sends the user to the default login.
- Final review fixes: `.pace` must be a real directory owned by the user (no symlink); `pace init` reports replaced links in `replaced_links`; a non-directory `.pace`, `.claude` or `.claude/skills` is refused before any write; adopt stops before overwriting or nesting and its error says how to finish by hand; the `auth_required` message leaves the command to the hint.
- Deferred to a follow-up: resumable adopt, a warning when `PACE_HOME` or `GARMINTOKENS` overrides a folder during `pace init`, a hint when `~/.pace` holds data and `--adopt` was not given, the folder in every envelope, and smaller items from the reviews.

Checks outside the suite: the built wheel installed in a scratch venv runs `pace init` and `pace auth status` correctly from a scratch HOME, and `uv tool upgrade pace-cli` picks up a new commit of a git install with an unchanged version.
