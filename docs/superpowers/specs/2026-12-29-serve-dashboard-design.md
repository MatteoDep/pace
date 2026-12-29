# pace serve: the dashboard from the athlete's own computer

Status: approved by the athlete on 2026-12-29.

## Intent

The athlete has Tailscale and wants the dashboard to refresh itself and apply its presses (shoe, RPE and feel, weigh-ins, settings) without a Claude session.
Today a Claude session (the coach, or `/loop` with `/dash`) carries the data between the claude.ai artifact and `pace`.
The commands behind it (`pace sync run`, `pace requests apply`, `pace export`) are plain code, so a small local server can run them itself.

## Goals

- Open the dashboard from the phone over Tailscale, with data that is fresh without anyone asking for it.
- A press is written to Garmin soon after it is made, and the page shows the real outcome.
- The page opens with the last data when the computer is off, and presses made then are sent later.
- An athlete folder uses either the claude.ai page or the served one.

## Non-goals

- Both pages live for one folder.
- Waking the computer, or push notifications.
- A Garmin login from the page: an expired login still needs `pace auth login` in a terminal.
- Editing the plan or the diary from the page, or talking to the coach there.
- Access from outside the tailnet, or for more than one athlete per server.
- Installing or configuring Tailscale from `pace`.

## Anti-goals

- A press lost, applied twice, or shown as applied when it was not.
- Old data that looks fresh.
- The page or its writes reachable from the internet, or usable by another web site open in the athlete's browser.

## Approaches

1. **One `pace serve` process (chosen by the athlete).** Serves page and data, takes presses, refreshes on a timer. One thing to install, and its jobs queue so they never overlap. Costs an always-on process.
2. A systemd timer for sync and export, plus a small server for the page and presses. Refresh survives a server crash, but there are two units, locks between them, and "refresh now" must trigger the other unit.
3. A script that updates the claude.ai page without a session. Dropped: we know of no supported way for a plain script to write to it.

## Decided by the athlete

- One page or the other, per athlete folder.
- The page is cached on the phone.
- `pace serve`, one process.
- Presses made offline are also sent in the background, for about 20 minutes; after that they wait for the next page open.
- The old claude.ai page is deleted once the switch works.
- The coach changes the page through the export's configuration, not through a copy of the page.
- Refresh every hour while the computer is awake, when the page opens with data over 15 minutes old, and after each applied press.

The design below was proposed to the athlete and approved.

## Design

### Server

`pace serve [--port 8788]` runs in the foreground, for the athlete folder it starts in.
It uses the Python standard library only, and logs to stderr.
It listens on `127.0.0.1` only; `tailscale serve --bg --https=8443 8788` gives the devices of the tailnet an HTTPS address.
The README documents the setup with a systemd user unit (on WSL it needs lingering on, and runs only while WSL does); `pace` writes no unit and runs no `tailscale` command.
It is listed in `pace schema` as not exportable, and the coach never starts it.
`docs/CONTRACT.md` records it as an exception to "one JSON envelope per call": a failure to start prints the usual error envelope, a normal run prints nothing on stdout.

| Route | What |
|---|---|
| `GET /` and its static files | the page, its scripts, styles, manifest, icons and service worker |
| `GET /api/state` | settings, waiting requests, recent outcomes, last refresh (time, errors), what is running |
| `GET /api/bundle` | `bundle.json`, with an `ETag` |
| `POST /api/requests` | a list of `{id, at, op, params}`; answers once they are saved on disk |
| `POST /api/settings` | any of `weight_days`, `gear`, `units`; applied at once |
| `POST /api/refresh` | asks for a refresh; `{"if_older_than_s": 900}` on page open, none for the button |

### Jobs

One worker runs one job at a time, each as a `pace` subprocess with no stdin prompt, no terminal, in the server's own directory and environment, from which it finds the same data directory and login.
Subprocesses are needed because `pace export` redirects the whole process's stdout, and they pick up code changes without a restart.
Timeouts are those of `/dash`: 5 minutes for sync and apply, 10 for export.

- Refresh: `pace sync run`, then `pace requests apply` when anything waits, then `pace export`.
- Press: `pace requests apply`, then `pace export` when anything was applied. Waiting presses go before any queued sync or export, so a press waits for at most the one command that is running.
- Asks that arrive while a job runs are merged into one following run.
- The hourly check compares wall-clock times, since the process clock stops while Windows sleeps, so a refresh is due right after the computer wakes.
- The 15-minute rule counts attempts, not only successes, so opening the page during a Garmin outage does not send a new run each time.

### Garmin calls and freshness

Refreshing every hour, each job in its own process, exposes four things in today's `pace` that are fixed as part of this work, before the server:

- **Renewed logins are not saved.** Garmin's short-lived token is renewed from the long-lived one in memory only, so once the stored one expires, every process renews it again. A successful renewal is written back to the token store, under a lock.
- **The call limits (10 a minute, 100 an hour, 500 a day) start from zero in every process.** The call history moves to a file in the data directory, shared under a lock.
- **The activities of each shoe are cached for 5 minutes,** so 7 shoes cost 7 calls an hour for lists that rarely change. They are cached for 6 hours; a shoe change made through `pace` already clears them.
- **An activity's details are cached for a day,** so an RPE entered on the watch or in the app after the first refresh shows up a day late. An activity that started less than 48 hours ago is cached for 10 minutes instead.

"Data as of" shows the time of the oldest section, so a refresh that failed in part never makes old rows look new.
Today a section built from several calls gets the new time even when its calls failed and the old rows were kept; the export keeps the old time then.

### Presses

`POST /api/requests` runs the shape and range checks that need no Garmin call (`pagerequests.check`), then saves the good ones to `$PACE_HOME/dashboard/requests-pending.json` before it answers, so a restart loses nothing.
An id already waiting is accepted and not added twice.
An id in the applied log is left to `pace requests apply`, which already answers "already applied".
A result of `applied` or `refused` removes the request and joins the recent outcomes (the last 50, in the same file); `failed` keeps it for the next run.
Until an export newer than the outcome arrives, the page shows applied values on top of the bundle, so an applied press never looks undone.
`pace requests list` (new, reads files only) returns what waits and the recent outcomes, for the coach.
The rule that a press is the athlete's yes stays as it is, because only the athlete's own devices reach the server (Access).

### Settings

`POST /api/settings` writes `checkin.weight_days`, `checkin.gear` and `units` through the same validation as `pace diary set`, under the diary's lock.
There is no pending step: the page shows the diary's values.
A change carries an id, and an id seen before is ignored, so a repeated send cannot undo a later change.

### Page

The current page is moved, not redesigned.
Its code uses a small API from the claude.ai Data type (`dash.data`, `calc`, `draw`, `onData`, `params`, `setParams`, `colors`, `loader`), its store for presses and settings (`claude.use('db')`, two places), d3, and that type's CSS variables.
The repo gets that page as the shipped default, plus:

- a small `dash` script with the same calls, that reads each section of the bundle by its id, so the `loader` boilerplate goes away;
- calls to the server in place of the store;
- d3, vendored with its license, so the page loads nothing from other sites;
- a style sheet that defines the variables used, light and dark, with system fonts in place of Anthropic's.

Changes the athlete will see:

- "Send to the coach" becomes "Save to Garmin", and each press shows waiting on this phone, waiting on the computer, applied, or refused with the reason.
- "Data as of HH:MM" in the header, a refresh button, and a line when a section is old or a login has expired, with the command to run.
- Settings apply at once.

```
Training Load                              [refresh] [profile]
Data as of 14:05 - offline, 1 change waiting on this phone
[Distance|Climb|Time]  [Running|All sports]
This week | Last week | Next session
...the sections of today's page, in the same order...
```

The page itself is code and ships with `pace`, so every folder gets its updates; there is no copy per folder.
What differs per athlete is in the recipe file (`$PACE_HOME/dashboard/recipe.json`), which already says what data is exported and gets an optional `layout`, an ordered list of what the page shows:

```json
"layout": ["week", "weekly_chart", "plan", "health",
           {"title": "Sleep score", "dataset": "sleep", "view": "line", "x": "date", "y": ["score"]},
           "activities"]
```

- A name is a built-in section of today's page: leaving it out hides it, moving it moves it.
- An object is a simple view of any dataset in the recipe: `line`, `bar` or `table`, with its columns.
- Without `layout`, the page shows its built-in sections in today's order.
- `pace export --check` validates it, and `pace export` puts it in the bundle, where the page reads it.
- A section whose data is missing from the bundle is hidden.

So a request like "add my sleep score" or "hide the race predictions" is one edit of the recipe by the coach.
A new kind of chart or a new design is a change to the page's code in the `pace` repo.

`plan` and `plan_blocks`, which the page shows and only the athlete's own recipe has, join the default recipe.

### On the phone

The page installs as an app (manifest and service worker).
It opens at once from its copies of the page and the data, then asks the computer for newer data.
Without an answer in 3 seconds it counts as offline.
An offline page says so and shows the time of its data.
Presses and settings changes are kept in the browser's storage (IndexedDB, which the service worker can read too) until the server confirms it saved them.
They are sent at the first of these that reaches the computer:

- the page is open, comes back to the front, or the connection returns;
- Background Sync, with the page closed: Chrome tries when the phone has a network, then about 5 and 20 minutes later, and then gives up (Chromium's limits, checked on 2026-12-29).

This covers a phone without signal and a short outage.
With the computer off for longer, a press waits for the next time the page opens, and the page shows it as waiting until then.
The page and the service worker may send the same press at the same time, which the ids make harmless.
Browsers without Background Sync send only with the page open.
Request ids are made on the phone at the press, so a repeated send is harmless.
A change made offline still wins when it arrives late, even over a newer value: it was the athlete's own press, and the page lists what waits, with its time and a way to discard it.
The copy holds training, weight and heart rate data; clearing the site's data in the browser removes it.

### Access

- `Host` must be `localhost`, `127.0.0.1` or a `*.ts.net` name (stops DNS rebinding).
- A request must carry `Tailscale-User-Login`, unless it is a direct local one: `Host` is `localhost` or `127.0.0.1` and there is no `X-Forwarded-*` or `Tailscale-*` header.
  `Host` alone is not enough: `tailscale serve` passes the caller's `Host` on unchanged (checked on 2026-12-29), so a remote caller can claim to be `localhost`.
- Tailscale sets that header for users of the tailnet, removes any copy sent by the caller, and leaves it out for Funnel, so a mistaken Funnel shows nothing. It is also absent for tagged devices, which are refused.
- These rules are tested through the real proxy too, with a false `Host`.
- `--user LOGIN` (repeatable) limits access to those logins, for a tailnet with other people in it; the README says to use it there.
- A `POST` needs `Content-Type: application/json` and an `Origin` that matches its `Host` (stops other web sites), and at most 64 KB.
- The content security policy lets the page load from and talk to its own server only; inline style attributes stay allowed, inline scripts do not. Text from Garmin and from the recipe is only ever set as text, never as HTML.
- Errors in `/api/state` carry the messages too, since only the athlete reads them.

### Choosing the page

`dashboard.url` in the diary decides, and now also accepts `https://<host>.<tailnet>.ts.net[:port]/`:

| `dashboard.url` | Who applies and refreshes |
|---|---|
| `https://claude.ai/...` | as today: the coach and `/dash` |
| `https://....ts.net...` | the server |
| unset | nobody; the coach may offer either |

With a served page, the coach skips the store documents, uploads and page checks.
At the end of a check-in or a batch of plan edits it only runs `pace export`, and the page shows the new file.
Two exports never run at once: the second waits, so an older one cannot overwrite a newer one.
At session start settings are already in the diary, and the coach runs `pace requests list`: a press still waiting is taken into account in the run review, and a refused one is told once.
`/dash` on such a folder runs `pace sync run` and `pace export`, and says the server does this by itself.

The server itself does not look at `dashboard.url`: it applies only presses made on its own page, so it can be tried before switching.

To switch: set up and open the served page, and try it.
The switch works when, from the phone, a press has reached Garmin, a press made offline has arrived later, the page has opened with the server stopped, and an hourly refresh has run by itself.
Then the old artifact is deleted for good: run `/dash` a last time so nothing waits on it, set `dashboard.url`, and delete it.
Until then the old page stays in use as today.

## Errors

- Garmin login expired: the last bundle stays, the page shows the command from the error's `hint`, and requests keep waiting.
- A rides source that needs a login: shown the same way; the rest goes on.
- "busy" from apply or sync (a coach session is running it): retried at the next run, not shown.
- A stale section: its time is shown on it, whatever the reason.
- A job past its timeout is stopped, and shown as the last refresh's error.

## Tests and docs

- Tests for the four fixes above, the access rules, the pending file (restart, repeated ids, each kind of outcome), merging of asks, the wall-clock check, the settings route, the `layout` rules, and the `dashboard.url` rule. Jobs are faked; no test calls Garmin.
- The page is checked in a real browser: online, offline with a press made there, back online, and the background send with the page closed (on the phone too).
- Updated in the same change: README (setup and switching), `docs/CONTRACT.md`, `pace schema`, `dashboard.md`, the `pace` and `dash` skills, `tests/test_skill.py`.
- The repo is public: examples use made-up names and ids, never the athlete's host, tailnet or Garmin ids.

## Left to the builder

Module layout, the shapes inside `/api/state`, how the `dash` script recomputes, the names of the built-in sections, the icon, and exact wording on the page.
