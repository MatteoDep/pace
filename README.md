# Pace

Machine-first CLI for Garmin Connect, built to be driven by an LLM coach.
Every invocation prints exactly one compact JSON envelope on stdout; humans are not the audience.

## Install

```bash
uv sync
```

## Authenticate (human step)

```bash
pace auth login      # interactive email/password + MFA; tokens cached in ~/.garminconnect
pace auth status     # {"ok":true,...,"data":{"logged_in":true,...}}
```

An agent must never run `pace auth login`; it asks the user to.

## Discover

```bash
pace schema              # every command, flag, unit, exit code
pace schema wellness     # one group
pace <group> --help      # Typer help still works
```

## Use

```bash
pace wellness sleep --days 7
pace wellness hr --to yesterday --bucket 1h
pace activity list --days 14 --type running
pace activity details <activity-id>
pace training readiness
pace workout push plan.json --dry-run
pace workout push plan.json
pace workout schedule <id> +1d
pace log weight add 66.3
pace log hydration 500
pace activity effort <activity-id> --rpe 6 --feel strong
pace activity gear <activity-id>
pace gear link <activity-id> <gear-uuid>
pace gear unlink <activity-id> <gear-uuid>
pace diary show
pace diary add --kind feedback --ref activity:<id> "felt heavy, legs tired"
pace plan add sessions.json
pace plan show --from 2026-11-20 --to 2026-11-30
pace plan set 3 --duration 50m --distance 10km
pace plan status --past 7 --ahead 0
pace zones show
pace zones estimate --max-calls 40
pace zones analyze <activity-id> --test drift
pace zones analyze <activity-id> --test race --laps 3-3 --save
pace zones add --source lab --lt1-hr 140 --lt2-hr 165 --lt2-pace 4:10
pace zones accept <record-id> --only lt2
pace zones push --dry-run
pace load --weeks 8 --weeks-ahead 4
pace export
pace requests apply requests.json --dry-run
pace chart volume --metric hours
pace chart plan --past 14 --ahead 14
pace chart recovery --past 28
pace chart sleep --past 14
pace chart weight --past 60
pace chart intensity --past 56 --ahead 14
pace chart activity <activity-id>
pace wellness sleep-range --days 14
pace workout calendar --ahead 14
```

To review which shoes are on many activities, avoid one `activity gear` call per activity (the rate limit is 10 calls a minute).
Run `pace gear list`, then `pace gear activities <uuid>` once per shoe, then `pace activity list` for the range: an activity in no shoe's list has no gear.
To change shoes, `gear link` the new one first, then `gear unlink` the old one.

Writes to Garmin require explicit user confirmation in the coaching skill; the CLI itself has no `--yes`.
The one exception is `pace requests apply`, where the athlete's press on the dashboard page is the confirmation.
A cold `pace zones estimate` takes up to about 4 minutes (the 40-call cap at 10 calls a minute); use a 10-minute shell timeout.
A cold `pace export` with the default recipe took a little over 4 minutes (its time budget is 8); use a 10-minute shell timeout there too.
`pace cache clear` does not clear `$PACE_HOME/fit/` (derived FIT data for the zones methods).
The diary, the plan and the zones records are local files under `$PACE_HOME` (default `~/.pace`), not Garmin data; the confirmation rule covers Garmin writes only (`zones push` is the one zones command that writes to Garmin), and the coaching skill decides when to ask about local writes.

`pace chart` writes PNG charts (1200 x 675 px) to `$PACE_HOME/charts/` unless `--out` names a `.png` path; the envelope returns the path.
Output contract: `docs/CONTRACT.md`.

## Claude Code skills

The `pace` and `dash` skills load in Claude Code sessions started in this repo.
The `pace` skill loads when you talk about training or your Garmin data.
To use the coach from any directory, link it into your user skills (optional):

```bash
ln -s "$PWD/.claude/skills/pace" ~/.claude/skills/pace
```

`/dash` applies the dashboard page's pending requests and settings and refreshes the dashboard, without a coach session.
It runs on Haiku in its own context and asks nothing, so it also works from a phone through Remote Control.
`/loop 1h /dash` (any interval) runs it on a schedule while the session stays open and the computer awake.
Each run costs a Haiku run, a short reply turn on the session's model and about 14 Garmin calls, even when nothing changed.
That reply turn reads the whole session on the session's model, so for a long loop start a fresh session on a small model (`claude --model haiku`) and run the loop there.

`pace` must be on PATH: this repo's `.venv/bin`, or a user-wide editable install pinned to the lock file:

```bash
uv export --format requirements-txt --no-hashes --no-emit-project > /tmp/pace-constraints.txt
uv tool install --python 3.14 --editable . -c /tmp/pace-constraints.txt
```

Without `--python 3.14` uv may pick a newer interpreter that some locked wheels do not support yet.
The coach lives in `.claude/skills/pace/`: `SKILL.md` (always loaded) plus `reference.md`, `coaching.md` and `dashboard.md`, read when needed.
`/dash` lives in `.claude/skills/dash/` and follows `dashboard.md`.
`tests/test_skill.py` keeps every `pace ...` command and flag in both in sync with `pace schema`.

## Cache and config

Responses are cached in `~/.pace/cache.db` (`PACE_HOME` overrides the directory).
TTL for today's data is short (5 min wellness, 1 h training); yesterday 1 day; older 7 days.
`~/.pace/config.toml`:

```toml
[cache_ttl_overrides]
"wellness.sleep" = 60
```

An override applies to today's TTL of one registry command (`<group>.<name>`); yesterday and older days keep their fixed 1-day / 7-day TTLs.
`profile show` is hand-written and its 7-day TTL is fixed, not overridable.

## Development

```bash
.venv/bin/python -m pytest -q
.venv/bin/python scripts/record_fixtures.py     # refresh tests/fixtures (needs login)
```

`scripts/garmin_api_reference.py` is the upstream interactive demo, kept as a reference for method names and payload shapes.
It is not part of the dependency set: running it needs `readchar` installed by hand (`.venv/bin/pip install readchar`).
