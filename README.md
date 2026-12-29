# Pace

Machine-first CLI for Garmin Connect, built to be driven by an LLM coach.
Every invocation prints exactly one compact JSON envelope on stdout; humans are not the audience.
The exception is `pace serve`, which runs [the dashboard page](#dashboard-on-your-own-devices) until you stop it.

## Getting started

You need [uv](https://docs.astral.sh/uv/) and [Claude Code](https://claude.com/claude-code) installed.
Pace runs on Linux, macOS or WSL only, not native Windows.
It needs Python 3.14, which uv fetches for you.

```bash
uv tool install --python 3.14 git+https://github.com/MatteoDep/pace
pace init ~/training
cd ~/training
pace auth login
claude
```

`pace init` makes `~/training` your athlete folder.
It holds your data (`.pace/`), your Garmin login (`.pace/garmin`), the coach skills (`.claude/skills/`) and a `CLAUDE.md` that starts the coach.
If an older pace left data in `~/.pace` or a login in `~/.garminconnect`, `pace init` says so: see [Adopting existing data](#adopting-existing-data) before you log in.
`pace auth login` asks for your Garmin email, password and MFA code.
Run it yourself; the coach never does.
When `claude` starts in the folder, say hi and the coach runs your intake.

One folder holds one athlete.
Commands find the folder by walking up from the current directory, so run `pace` and `claude` from inside it.
Outside any athlete folder, pace uses `~/.pace` and `~/.garminconnect`.

### Upgrading

```bash
uv tool upgrade pace-cli
```

Then run `pace init` in your athlete folder to refresh the copied skills; the coach also offers this when you next start it.
`pace init` replaces the `pace` and `dash` skills when they differ from the installed version and leaves your other skills and your `CLAUDE.md` alone.
If `.claude` or `.claude/skills` is a symlink, `pace init` replaces the link with a real directory, so the skills and settings it pointed to are no longer in the folder (the target itself is untouched); the result lists such links in `replaced_links`.

If you run the [dashboard server](#dashboard-on-your-own-devices), restart it too:

```bash
systemctl --user restart pace-serve
```

Until then the server runs its old code, and when the update added or removed page files, phones keep the page they have.

### Moving to a new machine

Copy the whole folder, install pace there, and run `pace auth login` again if `pace auth status` says you are logged out.
The login in `.pace/garmin` is git-ignored by the folder's `.pace/.gitignore`, as are the cache and lock files.

### Adopting existing data

If you used pace before athlete folders, `~/.pace` and `~/.garminconnect` hold your data.
Move it into a folder:

```bash
pace init ~/training --adopt
```

Stop any `/loop` session and other pace processes first.
The check for a running pace process is best effort.
`--adopt` refuses to run when `PACE_HOME` or `GARMINTOKENS` is set, when there is nothing to move, or when the folder already holds data.
If a move fails half way, fix the cause the error names and run the same command again: it moves the rest.
Until then, pace refuses to run other commands in the folder, and outside athlete folders.

## Authenticate (human step)

```bash
pace auth login      # interactive email/password + MFA
pace auth status     # {"ok":true,...,"data":{"logged_in":true,...}}
```

Inside an athlete folder the login lives in `.pace/garmin`.
Outside one it lives in `~/.garminconnect`.
`GARMINTOKENS` overrides that path when set.
`pace auth login` prints which folder it logs in for.
`pace auth status` reports the `folder`, whether the folder's skills are current (`skills_current`) and the data directory in use (`pace_home`).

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
pace requests list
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
The one exception is `pace requests apply`, where the athlete's press on the dashboard page is the confirmation; `pace serve` runs it for presses made on its own page.
A cold `pace zones estimate` takes up to about 4 minutes (the 40-call cap at 10 calls a minute); use a 10-minute shell timeout.
A cold `pace export` with the default recipe took a little over 4 minutes (its time budget is 8); use a 10-minute shell timeout there too.
`pace cache clear` does not clear `$PACE_HOME/fit/` (derived FIT data for the zones methods).
The diary, the plan and the zones records are local files under `$PACE_HOME` (the athlete folder's `.pace`, else `~/.pace`), not Garmin data; the confirmation rule covers Garmin writes only (`zones push` is the one zones command that writes to Garmin), and the coaching skill decides when to ask about local writes.

`pace chart` writes PNG charts (1200 x 675 px) to `$PACE_HOME/charts/` unless `--out` names a `.png` path; the envelope returns the path.
Output contract: `docs/CONTRACT.md`.

## Sync from other apps

`pace sync` copies rides recorded in other apps to Garmin Connect.
MyWhoosh is built in.
Rides Garmin already has are recognized and skipped, and each uploaded ride gets the title the source app gave it.

```bash
cd ~/training
pace sync login mywhoosh --remember
pace sync enable mywhoosh
```

The login is your own step: an agent never runs it.
MyWhoosh may send an email to approve the new device.
With `--remember`, pace stores your MyWhoosh password in plain text in `.pace/sync/mywhoosh/`, readable only by you.
Without it, you log in again when the 15-day token expires.

The coach and `/dash` sync the enabled sources for you, and tell you about rides they could not sync.
`pace sync run --dry-run` shows what would be uploaded, and `pace sync disable mywhoosh` stops it.
`pace sync sources` lists the sources and their state.
Other apps can be added as plugins: see `docs/PLUGINS.md`.

## Dashboard on your own devices

The training dashboard is a web page, and an athlete folder uses one of two versions of it.
The first is a claude.ai page that the coach makes and a Claude session has to refresh.
The second is served by your own computer with `pace serve`, and you open it on your phone through [Tailscale](https://tailscale.com/).
`pace serve` refreshes the data and writes your presses (shoe, RPE and feel, weigh-ins) to Garmin without a session.
It works only while the computer is on and awake, and under WSL only while WSL runs.

### Setting it up

You do these steps yourself; the coach never starts the server or runs Tailscale commands.

1. Try it by hand, from your athlete folder:

   ```bash
   cd ~/training
   pace serve
   ```

   Open `http://localhost:8788/` on the same computer.
   The first export can take a few minutes.
   Stop the server with Ctrl-C before the next step: it must not run twice for the same folder.

2. Run it as a systemd user service.
   macOS has no systemd: run `pace serve` in a terminal there, or write a launchd job for it.
   Under WSL, first make sure that systemd is on: put `systemd=true` under `[boot]` in `/etc/wsl.conf` and run `wsl --shutdown` from Windows, which stops everything running in WSL.
   Save this as `~/.config/systemd/user/pace-serve.service`, with your athlete folder as `WorkingDirectory`:

   ```ini
   [Unit]
   Description=Training dashboard (pace serve)

   [Service]
   WorkingDirectory=%h/training
   ExecStart=%h/.local/bin/pace serve
   Restart=always

   [Install]
   WantedBy=default.target
   ```

   Then start it, and let it run while you are not logged in:

   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now pace-serve
   loginctl enable-linger
   ```

   `systemctl --user status pace-serve` shows whether it runs, and `journalctl --user -u pace-serve` shows its log.
   The service does not read your shell's profile, so if you set `PACE_HOME` or `GARMINTOKENS` there, add an `Environment=` line for each.

   WSL stops an idle distribution (after 15 seconds by default) and an idle virtual machine (after 60 seconds), even while systemd services run.
   To change that, edit `%UserProfile%\.wslconfig` on Windows: `instanceIdleTimeout=-1` under `[general]` turns the first off.
   `vmIdleTimeout` under `[wsl2]` sets the second in milliseconds; you need it only if the virtual machine still stops with `instanceIdleTimeout=-1` set.
   The change takes effect after `wsl --shutdown`.
   Start WSL again after that, and once after each start of Windows: the server does not run before.

3. Give your devices an HTTPS address for it.
   Install Tailscale on the phone and on the computer (under WSL, inside WSL), and turn on MagicDNS and HTTPS certificates for your tailnet in the Tailscale admin console.
   The names of the computer and the tailnet then appear in public certificate logs.
   Then run, with `sudo` if Tailscale asks for it:

   ```bash
   tailscale serve --bg --https=8443 8788
   tailscale serve status
   ```

   `--bg` keeps the address after a restart of the computer.
   It looks like `https://box.example-tailnet.ts.net:8443/`.
   The number after `--https=` must differ from the port of `pace serve` (8788, or your `--port`), or the server refuses your devices.

4. Open that address in Chrome on the phone, then choose "Add to Home screen" in the menu.
   Brave shows the page too, but may not send offline changes while it is closed.

5. Tell the coach that you use this page.
   If you have no claude.ai page, set the address now, in your athlete folder:

   ```bash
   pace diary set dashboard.url https://box.example-tailnet.ts.net:8443/
   ```

   If you have one, see [Switching from the claude.ai page](#switching-from-the-claudeai-page) first.

### Who can open it

Without `--user`, every user of your tailnet can see the page and write to your Garmin account through it, including someone you shared the computer with.
If that is anyone but you, add `--user you@example.com` to the `ExecStart` line, with your Tailscale login exactly as Tailscale shows it, and repeat `--user` for each other person you let in.
After a change of the unit file, run `systemctl --user daemon-reload` and `systemctl --user restart pace-serve`.
Tagged devices are always refused, because they have no user login.

Use only the HTTPS (or HTTP) mode of Tailscale Serve.
Never use a TCP forward (`--tcp` or `--tls-terminated-tcp`, with `tailscale serve` or `tailscale funnel`): it does not say who is calling, so anyone who reaches it can pass as the computer itself.
Funnel in its HTTPS mode, which opens an address to the internet, is refused by the server.

### What to expect on the phone

- The data refreshes every hour while the computer is awake, and when you open the page more than 15 minutes after the last refresh.
  The page also gets new data after a press is applied, and has a Refresh button.
- Without the computer, the page opens with its last data and says that it is offline.
- A press made offline waits on the phone.
  With the page closed, Chrome tries to send it a few times in the background, which can take half an hour or more, for example with the phone locked.
  When those tries fail, it goes out the next time you open the page.
  Other browsers may send only while the page is open: Brave turns background sending off by default.
- A press that Garmin keeps failing is refused after about 12 hours at the earliest, and the page shows why.
- Clearing the site's data in the browser also removes presses that were not sent yet.
- When the Garmin login has expired, the page shows the command to run on the computer.

The page's sections come from the dashboard recipe; ask the coach to add, hide or move one.

### Switching from the claude.ai page

The claude.ai page keeps working as before until you change `dashboard.url`, so you can try the new page first.
Check these four things from the phone:

1. A press has reached Garmin.
2. A press made offline has arrived later.
3. The page opens while the server is stopped (`systemctl --user stop pace-serve`, then `start` again).
4. An hourly refresh has happened by itself.

Then switch:

1. Run `/dash`, then open the claude.ai page.
   Go on only when it shows nothing pending, in the settings panel too; otherwise run `/dash` again later.
   Stop any `/loop` that runs `/dash`.
2. Change the address in your athlete folder, or ask the coach to:

   ```bash
   pace diary set dashboard.url https://box.example-tailnet.ts.net:8443/
   ```

3. From now on use only the new page: nothing applies presses made on the old one.
   You can delete the old page when you no longer want it; the coach does that only if you ask.

### Stopping it

```bash
systemctl --user disable --now pace-serve
tailscale serve --https=8443 off
```

If you stop for good, also run `pace diary unset dashboard.url` in your athlete folder, or set it back to the address of your claude.ai page.

## Claude Code skills

The skills live in `pace/skills/` and ship in the wheel.
This repo's `.claude/skills` is a symlink to `../pace/skills`, so the skills load in Claude Code sessions started here.
`pace init` copies them into athlete folders; it never links them.
The `pace` skill loads when you talk about training or your Garmin data.

`/dash` is optional.
It applies the dashboard page's pending requests and settings and refreshes the dashboard, without a coach session.
With the page of `pace serve` you do not need it: the server does this by itself, and `/dash` only syncs rides and exports new data.
It runs on Haiku in its own context and asks nothing, so it also works from a phone through Remote Control.
`/loop 1h /dash` (any interval) runs it on a schedule while the session stays open and the computer awake.
Each run costs a Haiku run, a short reply turn on the session's model and about 14 Garmin calls, even when nothing changed.
That reply turn reads the whole session on the session's model, so for a long loop start a fresh session on a small model (`claude --model haiku`) and run the loop there.

The coach lives in `pace/skills/pace/`: `SKILL.md` (always loaded) plus `reference.md`, `coaching.md` and `dashboard.md`, read when needed.
`/dash` lives in `pace/skills/dash/` and follows `dashboard.md`.
`tests/test_skill.py` keeps every `pace ...` command and flag in both in sync with `pace schema`.

## Cache and config

The data directory is the athlete folder's `.pace`, else `~/.pace`; `PACE_HOME` overrides it.
Responses are cached in `cache.db` there.
TTL for today's data is short (5 min wellness, 1 h training); yesterday 1 day; older 7 days.
`config.toml` in the same directory:

```toml
[cache_ttl_overrides]
"wellness.sleep" = 60
```

An override applies to today's TTL of one registry command (`<group>.<name>`); yesterday and older days keep their fixed 1-day / 7-day TTLs.
`profile show` is hand-written and its 7-day TTL is fixed, not overridable.

## Development

Install for development with uv:

```bash
uv sync
```

To put the working tree's `pace` on PATH, use a user-wide editable install pinned to the lock file:

```bash
uv export --format requirements-txt --no-hashes --no-emit-project > /tmp/pace-constraints.txt
uv tool install --python 3.14 --editable . -c /tmp/pace-constraints.txt
```

Without `--python 3.14` uv may pick a newer interpreter that some locked wheels do not support yet.

```bash
.venv/bin/python -m pytest -q
.venv/bin/python scripts/record_fixtures.py     # refresh tests/fixtures (needs login)
```

`scripts/record_fixtures.py` needs a Garmin login, so run it from inside an athlete folder or with `GARMINTOKENS` set.

`scripts/garmin_api_reference.py` is the upstream interactive demo, kept as a reference for method names and payload shapes.
It is not part of the dependency set: running it needs `readchar` installed by hand (`.venv/bin/pip install readchar`).
