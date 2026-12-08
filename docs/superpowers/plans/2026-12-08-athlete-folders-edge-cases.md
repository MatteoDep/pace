# Athlete folders edge cases

The smaller items left from the reviews of PR #8 (athlete folders) and PR #9 (follow-ups).
Spec: `docs/superpowers/specs/2026-12-02-athlete-folders-design.md`.
Sources: the #8 final review and its ledger minors, and the "Not taken" lines of `2026-12-05-athlete-folders-followups.md`.
Out of scope: the folder in every envelope, and the coach relaying `replaced_links` (separate items).

## Fixed here

### `pace init`

1. A `.pace/folder.json` that is not a regular file (a directory, a dangling symlink, a fifo) makes init report success, but the folder is not found afterwards (`_is_folder` needs `is_file()`), so every command silently uses `~/.pace`.
   `_check_target` refuses it (`bad_args`, before any write).
   A marker symlink to a real file stays accepted, as `find_folder` accepts it.
   The same check covers `.pace/.gitignore`, which must be a regular file and not a symlink: git (2.32 and later) does not follow a symlinked `.gitignore`, so `garmin/` would not be ignored in a versioned folder.
   A dangling `CLAUDE.md` link stays "kept" (`test_dangling_claude_md_link_is_kept` keeps that part; its `.gitignore` part moves to the refusal test).
2. `pace init ""` acts as `pace init .` (`Path("") == Path(".")`), so `pace init "$UNSET"` turns the current directory into a folder.
   The command refuses an empty DIR inside `work()` (`bad_args` envelope), naming `.` for the current directory.
3. A relative DIR resolves against the process cwd, not the `cwd` passed to `init_folder`.
   `init_folder` resolves `cwd / target.expanduser()`.
   Same result in the CLI; tests that pass a relative target can no longer touch the real cwd.
4. A fifo or other special file at a managed skill path (`.claude/skills/pace` or `dash`) ends in a raw `FileExistsError` (`internal`) from `copytree`, after the marker is written.
   `_write_skills` removes anything that is not a directory there with `unlink` (`elif p.exists()` after the symlink loop), as it already does for a regular file: the path belongs to pace.
5. Nesting is refused upward only: `pace init ~/x` succeeds when `~/x/inner` is already an athlete folder.
   Claude Code loads the `CLAUDE.md` of parent directories, so a session in `inner` would also get the outer folder's.
   When DIR is given and is not yet an athlete folder, `_check_target` looks two levels down (DIR's subdirectories and theirs, skipping names that start with `.` and symlinks) and refuses when one is an athlete folder (`bad_args`, naming it).
   Two levels bound the cost (a full walk took 1.6 s over a warm `/usr` and could take minutes on a WSL `/mnt/c` path) and cover the likely mistake, `pace init` on the parent of existing folders.
   A refresh of an existing folder does not look: `pace init` cannot create a folder under it, and one moved there by hand is the user's choice.
   The check runs after the cheap ones.

### `pace init --adopt`

6. A symlink among what adopt moves (an entry of `~/.pace`, or `~/.garminconnect` itself when it holds a login) is moved as the link; a relative link then dangles (the login or the data looks gone).
   `_check_adopt` refuses a symlink with a relative target there (`bad_args`, naming it: replace it with what it points to, or with an absolute link, and retry).
   An absolute link moves and keeps working.
   A symlinked `~/.pace` itself stays allowed: its entries move out of the target, and the link is reported in `left_behind`.
7. Two adopts started at once can split the data between two folders.
   This reverses the #9 ruling ("only a confusing error"): if B passes its checks before A writes the `~/.pace` journal, B's journal write fails silently and B races A for the entries A has not moved yet.
   The `O_EXCL` create of `~/.pace/adopting.json` becomes the mutex (no flock, so no check-then-lock gap and nothing filesystem-specific):
   - `_check_adopt` returns `resuming`, and `init_folder` passes it to `_adopt`.
   - When the create fails (the journal exists) and either the run is not resuming or the journal names another folder, `_adopt` raises before any move: `internal`, `BUSY_HINT`, saying another adopt started and nothing was moved.
   - With no `~/.pace` journal possible (a dangling `~/.pace` link), only the login moves, in one step, so there is nothing to split.
8. Today the `~/.pace` side of the journal is written after the folder's: when `mkdir ~/.pace` (login-only adopt) or that write fails, the error is a raw `OSError`, the folder is left half-adopted with nothing moved, and a rerun fails the same way.
   `_adopt` writes the `~/.pace` side first (`mkdir(mode=0o700, exist_ok=True)` when absent and not a symlink, then the journal); an `OSError` there removes a `~/.pace` this run made and raises `PaceError("internal", ...)` saying nothing was moved.
   Then the folder's journal.
   A stop between the two writes leaves `~/.pace` naming the folder, so the rerun is still resuming.

### Login command

9. Inside a folder the `auth_required` hint says `cd <folder> && pace auth login` even when `GARMINTOKENS` overrides the token store, so the login does not land where pace reads it; and the coach builds the same command itself from `pace auth status` (`SKILL.md:41`, `reference.md:25`).
   One helper, `envelope.login_command() -> str`:
   - the token store (made absolute; no call that can raise) is the folder's own `.pace/garmin`: `cd <quoted folder> && pace auth login`;
   - otherwise, `GARMINTOKENS` set: `GARMINTOKENS=<quoted absolute store> pace auth login` (in or outside a folder);
   - otherwise `pace auth login`.
   The `auth_required` hint is `Ask the user to run `<login_command>` in their own terminal (interactive MFA). Do not run it yourself.` (assigned once).
   `pace auth status` gains `login_command`.
   SKILL.md:41 and reference.md:25 tell the coach to send `login_command` (or the error's hint) instead of building the command; `dash/SKILL.md:53` and `dashboard.md:26` keep "copied from the hint" with the folder form as an example.

### Coach

10. F1 after F3 has no mechanics: the skill says "one drift test (F1) at the ramp's LT1 HR", but `pace zones test-workout drift` takes its target from the current LT1 record (or the newest estimate), and the ramp's record is not current until accepted.
    A drift retest has the same gap: `zones analyze --test drift` returns `retest_hr` and no record.
    New option `pace zones test-workout drift --lt1-hr BPM`: the HR-target form of the drift workout (the estimate branch of methods doc 14.3) with that HR, whatever the current record.
    Refused (`bad_args`) with another kind, or outside `HR_MIN..HR_MAX` (as `zones add`).
    SKILL.md and coaching.md: F1 after F3 uses `--lt1-hr <the ramp's LT1 HR>`; a drift result with `retest_hr` is retested with `--lt1-hr <retest_hr>`.
    Methods doc 14.3, schema help, CONTRACT and reference.md list the option.
11. The LT1 rule has no branch for an unset `devices`: SKILL.md and coaching.md say to ask about a chest strap first.
12. SKILL.md blends step interference with the "not monotonic" mark ("which pace detects and marks").
    Reworded: pace drops the alpha1 windows with step interference, and separately marks alpha1 unreliable after two "not monotonic" runs or ramps in a row.
13. coaching.md's "Evidence: weak/expert opinion (one athlete, one ramp)" sits right after the LT1 test choice and reads as that rule's grade.
    Reworded to say it grades the observation and the choice built on it.

### Small

14. `test_every_login_instruction_names_the_folder` only checks skill lines that contain "run"; it checks every line with `auth login`, accepting `<folder>`, `hint` or `login_command`.
15. `pace/config.py` has three blank lines after the imports; `pace/commands/auth.py` imports `pace.initfolder` before `pace.envelope`.

### Docs

- `docs/CONTRACT.md`: init refusals (marker, `.gitignore`, empty DIR, nesting below), adopt refusals (relative links) and the busy case, `login_command` in `auth status` and the hint forms, `--lt1-hr`.
- `README.md`: the adopt refusals list (relative links).
- `pace/commands/schema.py`: `init` help (refusals), `auth status` fields, `zones test-workout` help.
- The spec's `pace init` section: nesting refused in both directions (two levels down).
- Methods doc 14.3: the `--lt1-hr` branch.

## Not taken, with the reason

- Nested lock files left in the folder after an adopt that stopped: lock files are ordinary pace files (git-ignored, created on demand), so a leftover one changes nothing.
- Deleting top-level lock files in `~/.pace` while a writer waits on one: a pace process that started before the journal existed is not refused by it, and `store.locked` can recreate `~/.pace` and write there after the adopt; only the README's "stop any `/loop` session and other pace processes first" covers it, and adopt is a one-off human step.
- Tying the journal to the home it came from (a half-adopted folder copied to another machine), a journal hand-edited to a relative path, a separate error code for the half-adopted state, tailored clash messages for `garmin` and `cache.db*`: unchanged from the #9 rulings.
- A raw `OSError` from the folder-side journal write: the folder's `.pace` was made by this run a moment before, and after item 8 a rerun resumes.
- README stating the human-only login and the fallback paths twice: once in Getting started, once in the Authenticate reference; both places need it.
- An automated check that the wheel ships `pace/skills`: it needs a wheel build in the suite; checked by hand in #8.
- A full downward walk for nesting, or a use-time warning about an outer folder: see item 5.

## Tests (written first)

`tests/test_init.py`:
- `.pace/folder.json` as a directory, a dangling symlink and a fifo, and `.pace/.gitignore` as a directory and as a symlink to a real file: `bad_args` naming it, snapshot unchanged.
- A marker symlink to a real file: init succeeds, `find_folder` finds the folder.
- `pace init ""` through the CLI: `bad_args` envelope, nothing written in the cwd.
- A relative target resolves against the passed `cwd` (the process cwd elsewhere).
- A fifo at `.claude/skills/pace`: init succeeds, `skills_current` is true.
- An athlete folder one and two levels below DIR: `bad_args` naming it, nothing written; three levels below, under a dot directory, or behind a symlink: init succeeds; a folder planted under an existing folder does not block its refresh.
- `--adopt` with a relative symlink as `~/.garminconnect` (holding a login) and as an entry of `~/.pace`: `bad_args`, nothing written; an absolute symlink entry moves and still resolves; a symlinked `~/.pace` still adopts and reports the link in `left_behind`.
- The race: `_check_adopt` wrapped to plant another folder's journal in `~/.pace` right after it passes: `internal` busy, nothing moved, no journal in the folder; the same with a journal naming this folder on a fresh run.
- Making `~/.pace` fails (login-only home, `Path.mkdir` patched to raise only for `home/.pace`): `internal` saying nothing moved, no journal on either side, no `~/.pace`, a later `--adopt` succeeds.
- `tests/conftest.py`: `guarded_adopt` passes the new argument through.

`tests/test_auth_folder.py`, every case with `env` and `config.TOKEN_STORE` set explicitly:
- In a folder with its own store: the `cd` command, in the hint and in `auth status` `login_command`.
- In a folder with `GARMINTOKENS` elsewhere (absolute and relative): `GARMINTOKENS=<absolute> pace auth login`.
- Outside a folder with and without `GARMINTOKENS`.
- `tests/test_api_errors.py:184` sets `TOKEN_STORE` too.

`tests/test_zones_cmd.py`: `test-workout drift --lt1-hr 147` while a record with pace is current gives HR targets 144-150 and no pace target; refused for `ramp`, `0` and `300`.

`tests/test_skill.py`: the LT1 lines name `--lt1-hr` and ask when `devices` is unset; `retest_hr` is named; the session-start login line names `login_command`; the login-line test covers every line.

## Order

One branch, `folder-edge-cases`, one commit per group (init, adopt, login command, coach, small), the full suite and ruff after each.
Then an implementation review on fable, then the PR.

## Changes after the plan review

- Item 7 uses the `O_EXCL` journal as the mutex instead of a flock on the source directories, which was taken after the checks (a check-then-lock gap) and depends on the filesystem.
- Item 9 grew into `login_command`, shared by the hint and `auth status`, since the coach builds the command itself at session start; relative `GARMINTOKENS` is shown absolute.
- Item 10 is `--lt1-hr BPM` instead of `--record ID`: it covers drift retests too, needs no record lookup and reuses the HR branch of 14.3.
- Item 5 looks two levels down instead of walking the whole tree.
- Item 6 covers symlinked entries of `~/.pace` too, and refuses only relative links (absolute ones keep working after the move).
- Item 1 covers `.pace/.gitignore`.
- Item 8 removes a `~/.pace` it made when the journal write fails.
- The docs list is complete; the reason for not taking the lock-deletion race is corrected.

## Changes after the implementation review

- Item 6 decides by where a link points before and after the move (`_breaks`, lexical): a relative link to a sibling that moves with it is fine, an absolute link into what moves is refused (it dangled), and the message no longer suggests an absolute link.
- Item 7's busy error carries its own hint (wait for the other adopt, or rerun the one the journal names, or remove a journal no folder can be read from) instead of `BUSY_HINT`.
  Two runs of the same `--adopt` at once still race into that one folder (a live journal cannot be told from a stale one); nothing splits, and CONTRACT says so.
- Item 8: `_write_new` removes a file it created when the write then fails (a full disk), so a failed journal write leaves no empty journal that would make the rerun busy, and the `~/.pace` made for it can be removed.
- `_inner_folder` uses `os.scandir` (one stat per entry); `HINTS["auth_required"]` matches the default hint; two comments corrected.
- After the re-review, `_breaks` maps targets by source directory instead of by the entries left to move: on a rerun after a stop, a sibling link whose target the first run moved was refused, leaving the adopt stuck.
  It also checks `~/.pace` by its real path, so an absolute link into a symlinked `~/.pace`'s target is refused.
- Kept: a symlinked `.pace/.gitignore` is refused on refresh too, since the login would not be ignored in a versioned folder either way.
