# Athlete folders follow-ups

Three items deferred from the athlete folders branch (PR #8; its plan's "Execution notes" list them).
Spec: `docs/superpowers/specs/2026-12-02-athlete-folders-design.md`; the code is `pace/initfolder.py`.

1. Resumable adopt: when `pace init DIR --adopt` stops half way, running it again moves the rest.
   Today the rerun is refused because the folder "already holds data", and the only way out is the by-hand steps in the error hint.
2. A warning when `PACE_HOME` or `GARMINTOKENS` overrides the folder during `pace init`: the folder gets created, but every pace command in it keeps using the variable's path.
3. A hint when `~/.pace` (or `~/.garminconnect`) holds data and `--adopt` was not given: the new folder starts empty, so a returning user looks logged out with an empty diary.

## Design

### Notes in the result

`init_folder` returns a new key `notes`: a list of plain sentences for the human, `[]` when there is nothing to say.
Items 2 and 3 and the half-adopted case below are notes; an ok envelope has no other warning channel, and `pace init` is mostly typed by a human who reads the JSON.
Notes never change what init does.
The coach relays them: the `## Writes` line for `pace init` in SKILL.md gets "and tell the user any `notes` it returns".

### Resumable adopt

- A journal file `DIR/.pace/adopting.json` (`{"started": "YYYY-MM-DD"}`), created with `open("xb")` inside the lock block right before the first move, and removed once every move is done (also when `left_behind` is not empty: the data has moved).
- `resuming` = the journal is a regular file (not a symlink).
- In `_check_adopt`, when resuming:
  - "Nothing to adopt" is not an error: the run only finishes (lock files, rmdir of the sources, journal).
  - "already holds data" is skipped; instead any name that is both left in the sources and present in the folder is refused before any write (`bad_args`), naming each such pair and telling the user to compare them, keep one (a move across filesystems may leave either partial) and run the same command again.
  - The env check, the inside-source check and the reserved-name check stay as they are.
- `adopting.json` joins the reserved names, so a file of that name in `~/.pace` is refused like `folder.json`.
- The `_stopped` hint now leads with: fix the cause and run `pace init DIR --adopt` again to move the rest, and do not use the folder until then; the by-hand steps follow as the alternative.
- A run without `--adopt` in a folder whose journal exists adds the note: an adopt into this folder did not finish; run `pace init DIR --adopt` to move the rest.
- Not automated: a partial copy left by a failed move across filesystems.
  The rerun refuses on that name and the user compares by hand, as today.

### Env override note (item 2)

For each of `PACE_HOME` and `GARMINTOKENS` set and non-empty in `env` (same rule as `folder.resolve`), when `adopt` is false (adopt already refuses):
- `PACE_HOME is set, so pace commands in this folder keep their data in <value>, not <DIR/.pace>. Unset it to use the folder.`
- `GARMINTOKENS is set, so pace commands in this folder use the login in <value>, not <DIR/.pace/garmin>. Unset it to use the folder's login.`

### Default data hint (item 3)

When `adopt` is false, no journal exists, `_sources(home)` finds entries in `~/.pace` (lock files excluded) or a non-empty `~/.garminconnect`, and the folder's `.pace` holds nothing but `folder.json` and `.gitignore`:
- `<~/.pace> holds data [and <~/.garminconnect> a login] (or only the login form), which this folder does not use. If they are this athlete's, run pace init <DIR> --adopt to move them in.`
- An `OSError` while looking (unreadable `~/.pace`) skips the hint; init never fails because of a note.

## Tasks

One task, TDD, in `tests/test_init.py`:
- Resume after a mid-move failure: the first run stops at `fit`, the journal exists and the hint names `pace init <ath> --adopt`; the second run (no fault) moves `fit`, `garmin` and `plan.json`, `created` is false, the journal and both sources are gone, the data is intact.
- Resume with a clash: after the "destination already exists" stop, the rerun is `bad_args`, names the clashing entry, and changes nothing (snapshot).
- Resume with nothing left (the rest moved by hand): ok, `adopted == []`, journal removed.
- Fresh adopt into a folder with data and no journal is still refused (the existing test stays).
- `adopting.json` in `~/.pace` is refused (add it to the reserved-names parametrization).
- Notes: each env var gives its sentence; default data gives the hint (data only, login only, both); no hint when the folder already has data, when `~/.pace` holds only lock files, or when `~/.pace` is unreadable; a half-adopted folder gives the resume note.
- `test_new_folder_layout` and the CLI test expect `notes: []`.

Docs in the same commit: `docs/CONTRACT.md` (`notes`, resume, journal), README (rerun after a failed adopt; the notes), `pace schema` help for `init` (`notes`), SKILL.md Writes line and the reference.md row (relay `notes`).

## Changes after the plan review

- A half-adopted folder is refused for use: every command but `pace init` and `pace schema` fails with `bad_args` while the journal exists, its hint asking the user to run `pace init DIR --adopt`, and `pace auth login` stops with the same advice.
  Without this, the first session after a stop finds no login, the user logs in, and the resume then clashes on `garmin`; the coach could also start an intake and write a second `diary.json`.
  `adopt_pending(folder)` and the journal name live in `pace/folder.py`, which imports nothing from pace, so `pace/envelope.py` can use them.
  Session start in SKILL.md gets one line: when `pace auth status` fails because an adopt did not finish, send its hint and stop.
- The resume also holds the lock files under `DIR/.pace`, not only those under `~/.pace`, since the folder is live after a stop.
- The clash check counts a dangling symlink as present (`exists() or is_symlink()`), and one predicate (`.pace` holds nothing but `folder.json` and `.gitignore`) serves the fresh-adopt refusal and the default data hint, so the hint appears exactly when `--adopt` would be accepted.
- The env note compares resolved paths (no note when the variable points at the folder's own path) and shows the expanded value; the default data hint is left out while either variable is set, since `--adopt` would refuse.
- Notes and hints quote DIR with `shlex.quote`.
- `pace init` also prints its notes to stderr (stdout stays one envelope), and `pace auth login` prints the default data hint before logging in, since a login in the folder makes `--adopt` refuse.
- The stop message says "moved into ... by this run"; `adopted` lists this run's moves, and CONTRACT says so.
- The by-hand steps end with running `pace init DIR --adopt` once more, which finds nothing left and removes the journal.
- `_adopt(home, data_dir)` keeps its signature (the test guard in `conftest.py` wraps it).
- Not taken: tying the journal to the home it came from (a half-adopted folder copied to another machine), and tailored clash messages for `garmin` and `cache.db*` (the refusal above stops pace from creating them in a half-adopted folder).

## Changes after the implementation review

- The journal is written into `~/.pace` too (when it exists), naming the folder; it is never moved and is removed with the other.
  A fresh adopt into another folder is refused while `~/.pace` names an unfinished one: without it, a second folder took the rest and split the athlete's data, and the rerun on the first then reported success.
- The refusal moved from `envelope.run` to the root CLI callback (`pace/cli.py`), keyed on the data directory in use (`config.PACE_HOME`), so `pace export` (which builds its own envelope), plugin commands and commands run outside any folder, which would write `~/.pace`, are refused too.
  `pace auth login` needs no check of its own any more; `--help` passes (checked in argv, since the callback runs before a subcommand parses its options).
- The refusal message itself names `pace init DIR --adopt`, so a skill that relays an error's message (the dash skill) passes the command on.
- A relative `PACE_HOME` or `GARMINTOKENS` is shown as an absolute path in the note.
- Not taken: an flock on the journal for two `--adopt` runs started at once with no lock files in `~/.pace` (no overwrite is possible, only a confusing error); a separate error code for this state (`bad_args` with the message is enough for the coach).

## Changes after the re-review

- When only `~/.garminconnect` is moved, adopt makes `~/.pace` (mode 0700) for the journal and removes it at the end, so the refusals hold for a login-only source too.
- A journal pace cannot read (empty, not JSON, no folder) names its own folder in a folder's `.pace`, and counts as no journal in `~/.pace`, where the old fallback named the home directory; adopt then leaves that file in place and reports `~/.pace` in `left_behind`.
- The `--help` pass of the root callback has a test (it patches `sys.argv`).
- Not taken: a journal hand-edited to a relative path (shown as given, never equal to a folder).
