# Athlete folders: design

## Intent

Make pace usable by other people, and easy for the author to reinstall.
One athlete per folder: each folder holds that athlete's data, their Garmin login and the coach skills.
One `pace` program per machine serves several folders, for example the author's own `~/training` plus one folder per athlete they coach.
The person at the keyboard of a session is always the athlete whose folder it is (user's answer, 2026-12-02), so the coach keeps addressing the user as the athlete.

Today `~/training` was set up by hand: a `CLAUDE.md` that starts the coach and a symlink to this repo's `.claude/skills`.
Data and login are global (`~/.pace`, `~/.garminconnect`), so one machine can hold only one athlete.
The wheel ships only the `pace` package, not the skills, so only people who clone the repo get the coach.
The skills also describe the author as if he were every athlete: a Forerunner 55 without HRV or sleep score, a chest strap on almost every run, his 2026-09-09 ramp result.
Those lines came from the coach design work in this repo on 2026-11-17 (`docs/superpowers/specs/2026-11-17-coach-plan-design.md`, `2026-11-17-zones-methods.md`), which checked his account and was written for him as the only athlete; the skill was built from those specs on 2026-11-18.

## Goals

1. `pace init DIR` turns a folder into an athlete folder: a data directory, a `CLAUDE.md` that starts the coach, and the skills.
2. Every `pace` command run in an athlete folder, or below it, uses that folder's data and Garmin login, found from the current directory the way git finds `.git`.
3. The skills ship inside the pace package, so a plain install has them and they match the installed CLI.
4. `pace init ~/training --adopt` moves the author's existing data and login into the folder, so the coach keeps its history.
5. A folder whose skills differ from the installed pace's is noticed at session start.
6. The README takes a new person from install to the first coach session.
7. The shipped skills hold no facts about one athlete; the coach learns each athlete's watch and sensors at intake and keeps them in that athlete's diary.

## Non-goals

- A separate copy of the pace program per folder.
- Access control between athletes: anything running as the same OS user can read every folder.
- Backing up or syncing folders: a folder is the unit to copy, and how is up to the user.
- Switching athletes inside one Claude session.
- Pre-approved tool permissions in the folder's Claude settings.
- Publishing to PyPI.
- A mode that links skills instead of copying them.
- Coaching an athlete on their behalf (relaying their answers, logging in for them).
- Native Windows: `pace/store.py` locks files with `fcntl`; Linux, macOS and WSL are supported.
- Upper version bounds on dependencies.

## Anti-goals

- A command acting for the wrong athlete without saying so, above all `pace auth login` in a terminal landing in the default login when the user meant a folder.
- `pace init` overwriting an athlete's data, or writing through a symlink into another place (such as this repo).
- Garmin login files ending up in git or a sync service by default.
- Breaking existing setups that never run `pace init`.
- One athlete's facts in shipped skill text, where they would steer every other athlete's coaching.

## Constraints

- `PACE_HOME` and `GARMINTOKENS` still win when set, each for its own path; tests and existing setups rely on them.
- All state flows through `config.PACE_HOME` (with `CACHE_DB` and `CONFIG_FILE` derived from it) and `config.TOKEN_STORE`, computed at import; `pace/auth.py` also imports `TOKEN_STORE` by name, so the change must reach both.
- Commands keep the JSON envelope; `pace auth login` stays an interactive command for a human.
- Agents never read the login files; `pace init --adopt` moves them as files.
- Skill markdown: one sentence per line, ASCII only; `tests/test_skill.py` checks skill text against `pace schema`.
- Public repo: synthetic ids only in tests and docs.

## Approaches

1. **pace finds the athlete folder from the current directory (chosen).**
   Works the same from a Claude session and from the user's own terminal, which matters because the coach asks the user to run `pace auth login` themselves.
2. **The folder's Claude settings set `PACE_HOME` and `GARMINTOKENS`.**
   No CLI change, but only Claude sessions see the variables: `pace auth login` in a terminal would silently use the default login.
3. **Named athletes** (`pace --athlete NAME`, data under `~/.pace/athletes/NAME`).
   Same terminal problem as 2, a flag on every call, and the folder no longer holds the data.

The user picked 1 on 2026-12-02.

## Design

### Folder layout

```
DIR/
  CLAUDE.md              starts the coach; written when missing, never overwritten
  .claude/skills/pace/   copied from the package
  .claude/skills/dash/   copied from the package
  .pace/                 this athlete's PACE_HOME, same layout as ~/.pace today
    folder.json          marker written by pace init
    garmin/              this athlete's Garmin login (token store), mode 0700
    .gitignore           ignores garmin/, cache.db and *.lock
```

### Resolution

At startup, each path is resolved on its own:

- data directory: `$PACE_HOME` if set; else `DIR/.pace` for the nearest athlete folder at or above the current directory; else `~/.pace`;
- Garmin login: `$GARMINTOKENS` if set; else `DIR/.pace/garmin` for that folder; else `~/.garminconnect`.

An athlete folder is a directory that holds `.pace/folder.json`; the nearest one wins.
With no athlete folder above the current directory, behavior is exactly today's.

### pace init

`pace init [DIR] [--adopt]`

- With DIR: DIR is created if missing, then set up.
  Refused for `$HOME`, the filesystem root, and a DIR inside another athlete folder.
  When it creates a folder, also refused for a DIR with an athlete folder among its subdirectories or theirs (two levels bound the cost; edge-cases follow-up, 2026-12-08).
- Without DIR: refreshes the athlete folder the current directory is in.
  Outside an athlete folder it is an error, so a stray `pace init` never turns the current directory (a repo, say) into an athlete folder; `pace init .` is the explicit form.
- Writes the marker, `.pace/.gitignore`, and creates `.pace/` and `.pace/garmin/` with mode 0700.
- Skills: replaces `DIR/.claude/skills/pace/` and `DIR/.claude/skills/dash/` wholesale with the package's copy.
  These two directories are managed: local edits there are lost on refresh, and other skills in the folder are left alone.
  When `.claude`, `.claude/skills` or a managed skill directory is a symlink, init removes the link (never its target) and writes real directories.
- `CLAUDE.md`: written from the template when missing; kept untouched when present, and the result says so.
- Re-running is safe: it refreshes the skills and keeps everything else.
- `--adopt`: moves the contents of `~/.pace` into `DIR/.pace/` and the contents of `~/.garminconnect` into `DIR/.pace/garmin/`.
  Refused when `DIR/.pace/` already holds data (any file other than init's own), when `PACE_HOME` or `GARMINTOKENS` is set (they would override the folder), or when there is nothing to adopt.
  Lock files are not moved, and the emptied source directories are removed.
  Running pace processes (a `/loop` session) must be stopped first; the README says so.
- Result: the folder path, whether it was created, `skills` (`written`, `refreshed` or `unchanged`), `claude_md` (`written` or `kept`), and `adopted` (the moved items, or null).

### Skills in the package

- The skills move from `.claude/skills/` to `pace/skills/`, inside the package, so the wheel ships them.
- The repo's `.claude/skills` becomes a relative symlink to `../pace/skills`, so sessions in the repo still load them.
- The `CLAUDE.md` template ships in the package under a name Claude Code does not load as memory (not `CLAUDE.md`), since the repo's own sessions must not pick up the coach's start rule.
- Template text: today's `~/training/CLAUDE.md`.
- `pyproject.toml` declares `garth`, which pace imports directly but gets today only through `garminconnect`.

### General skills

- Every line of the shipped skills that states a fact about one athlete becomes a general rule driven by the athlete's data or diary.
  Known today: `SKILL.md` lines 18-20 (watch, strap, RPE habit) and 186 (LT1 method "on this athlete"), `coaching.md` lines 79 and 134 and the "For this athlete:" framing of its sections, `reference.md` line 87; the builder sweeps all four skill files for others.
- Rules that depend on the device read the data instead: HRV and sleep score are used only when rows have them (already the rule), and the LT1 method choice follows `pace zones show` (prefer the drift test when it marks alpha1 unreliable).
- A new profile key `devices` (free text) holds the athlete's watch and sensors, for example whether they run with a chest strap.
  The intake fills it from `pace device list` plus one question about chest straps or other sensors; afterwards it is a gap like any other unset key.
- The author's own facts move to his diary in the migration below.
- The repo's design docs and fixtures keep describing the author's account; they are development records and are not shipped.

### Session start and skill text

- `pace auth status` adds `folder` (the athlete folder's path, or null) and `skills_current` (null outside a folder; true when the folder's managed skill files are byte-identical to the package's).
- The coach's login message becomes: run `cd <folder> && pace auth login` in your own terminal, or plain `pace auth login` when `folder` is null.
- When `skills_current` is false, the coach says once that pace was updated and offers to run `pace init`; the new skills load from the next session.
- When `folder` is null and the diary is empty, the coach asks whether the user meant to work in an athlete folder before starting an intake; this covers sessions in the repo after the author's data has moved.
- `pace auth login` prints which folder it logs in for, or that it uses the default login because the current directory is not in an athlete folder.
- `dashboard.md`: the bundle path comes from the `path` in the `pace export` result, not from `$PACE_HOME`.
- References to files that exist only in the repo (`dashboard.md` to `CONTRACT.md`, `coaching.md` to the zones-methods spec) become links to the public GitHub repo, or the needed text moves into the skill, since athlete folders do not contain the repo.

### README

A "Getting started" section for a new person:

```bash
uv tool install --python 3.14 git+https://github.com/MatteoDep/pace
pace init ~/training
cd ~/training
pace auth login
claude
```

It also covers:

- the first message to the coach;
- Python 3.14, which uv fetches, and Linux, macOS or WSL only;
- upgrading (`uv tool upgrade pace-cli`, then the coach offers `pace init`);
- one folder per athlete;
- moving to a new machine (copy the folder; the login may need `pace auth login` again);
- adopting existing data (`--adopt`).

The development section says the repo's `.claude/skills` is a symlink to `pace/skills`, and that scripts needing a login (`scripts/record_fixtures.py`) run from inside an athlete folder or with `GARMINTOKENS` set.

### The author's migration (once, after merge)

1. Stop any `/loop` session in `~/training`.
2. Run `pace init ~/training --adopt`: it replaces the skills symlink with copies, keeps `CLAUDE.md`, and moves `~/.pace` and `~/.garminconnect` in.
3. From `~/training`, check `pace auth status` (`logged_in` true, `folder` is `~/training`, `skills_current` true) and `pace diary show`.
4. Set his profile's `devices` (Forerunner 55 without HRV status, sleep score or Garmin lactate threshold; chest strap on almost every run).
5. Start a coach session there, and run `/dash` once.

## Left to the builder

- The marker's exact name and content, and result field names beyond those named above.
- How the template is stored (a package file or a string).
- Refusal error codes and messages, following the envelope's existing codes.
- How tests keep discovery away from the real current directory, the real `~/.pace` and the real `~/.garminconnect`.
- How to check that the built wheel contains `pace/skills/`.
- Whether a test guards the shipped skills against athlete-specific text (for example device model names), and how.
