# Sync sources: activities from other apps into Garmin Connect

## Intent

The athlete rides indoors on MyWhoosh.
So far each ride reached Garmin Connect by hand: download the FIT file from MyWhoosh, import it in Garmin Connect.
Pace and the coach read training only from Garmin, so a ride that is not imported is missing from the run review, the load and the dashboard (the 2026-12-15 ride is missing today for that reason).
Sync removes the manual step: pace fetches new rides from MyWhoosh and uploads them to Garmin, from a command, from the `/dash` loop and at the coach's session start.
Other athletes will want other sources, for example Strava for the years before they had a watch.
So sync is a generic core with sources as plugins, and MyWhoosh ships built in.

## Goals

- A `pace sync` command group: list sources, log in and out, enable and disable, run.
- A built-in MyWhoosh source that reads the athlete's MyWhoosh account through its private API.
- Rides already on Garmin (the manual imports of 2026-12-09 to 2026-12-14) are recognized and never uploaded again.
- Unattended: `/dash` and the coach run sync without asking; enabling a source is the athlete's yes for its uploads.
- Log in once: the MyWhoosh login is kept in the athlete folder, and with `--remember` pace logs in again by itself when the 15-day token runs out.
- Third parties can add a source as a package, through an entry point, with no change to pace's commands or skills.

## Non-goals

- No device spoofing or other FIT edits: files go to Garmin as the source made them.
  The athlete's Forerunner 55 computes neither Training Effect nor Training Status, so a fake Garmin device would buy nothing.
- No Strava source yet: it gets its own design.
  This design only keeps room for it (a date range for backfill, GPX and TCX files, a run budget that a long backfill spreads over several runs).
- No reading of the MyWhoosh Windows app's local file (`MyNewActivity-<version>.fit`): the app overwrites it every ride.
- No sync status on the dashboard page.
- No schedule inside pace: `/loop` with `/dash` does that.
- No archive of downloaded files.

## Anti-goals

- A ride uploaded twice to Garmin, including when `/dash` and a coach session run sync at the same moment.
- Sync blocking or ending the athlete's MyWhoosh app session.
- A password, token or signed download URL in stdout, stderr, logs or the envelope.
- One broken source stopping `/dash` from refreshing the dashboard.
- A run killed by its caller's timeout, so nobody learns which rides were left out.

## Constraints and findings

### MyWhoosh private API

Probed on 2026-12-16 with the athlete's account (a throwaway script, nothing stored); it matches what about a dozen community clients on GitHub do.

- Login: `POST https://services.mywhoosh.com/http-service/api/login` with JSON `{Username, Password, Platform: "Android", Action: 1001, CorrelationId: <uuid4>, DeviceId: <uuid>, Authorization: ""}`.
  Success is HTTP 200 with `{Success: true, LoginType: 1, Message: "Authentication Successful", WhooshId, AccessToken, RefreshToken, Verified, UserStatus, ...}`.
- Device trust (MyWhoosh 6.3 and later): the first login from a new `DeviceId` answers `{Success: false, LoginType: 6, Message: "Device trust verification required."}` and MyWhoosh emails the account an approval.
  After the athlete approves it, the same `DeviceId` logs in with no further email.
  So the `DeviceId` is generated once and kept.
- `{Success: false, LoginType: 4, Message: "You are already logged in from another device."}`: other clients get it while the athlete is riding; it means "in use, retry later".
  The probe ran with the app closed, and the app logged in normally afterwards.
- API and app sessions coexist (checked on 2026-12-17 with a second throwaway script).
  An API token kept working (activity list 200) after the app was opened, after the app's logout and after its login again; the app's logout only goes back to its start screen and keeps the remembered login, so a truly fresh app login could not be tested.
  An API login while the app was open and idle answered `LoginType: 1`, and the app kept working.
  Not checked: calls during a ride (Left to the builder).
- `AccessToken` is a JWT whose `exp` is 15 days after login.
  `RefreshToken` is a JWT valid 60 days, but no refresh call is known (no client found one), so a new token needs a new login with the password.
- List: `POST https://service14.mywhoosh.com/v2/rider/profile/activities`, header `Authorization: Bearer <AccessToken>`, body `{page, limit, sortDate: "DESC"}`.
  Answer: `{error, code, message, data: {results: [...], currentPage, totalPages, totalCount}}`.
  A result has `id`, `activityFileId`, `startDatetime` (ISO UTC with `Z`), `rideDuration` (`"HH:MM:SS.mmm"`), `title` (the workout, e.g. "MyWhoosh - Zone 2 Endurance #1"), `routeName`, `sportType`, `type`, `distance` (km), `date`, `createdAt`.
  The probes asked for `limit: 5` and `limit: 1` and got 6 rows both times: the server ignores `limit`, so paging relies on `totalPages`.
- Download: `POST https://service14.mywhoosh.com/v2/rider/profile/download-activity-file`, Bearer header, body `{key: <WhooshId>, fileId: <activityFileId>}`, answers `{data: <presigned S3 URL>}`.
  A plain `GET` of that URL (no Bearer header) gave a FIT file byte-identical to the app's local file.
  Some clients report gzip-compressed files: gunzip when the first two bytes are `1f 8b`.
- `startDatetime` equals Garmin's `startTimeGMT` for the manual imports (`2026-12-14T17:37:14Z` on both sides).
- The FIT names manufacturer `mywhoosh`; Garmin accepted such files (the manual imports) and named them "Al Ain Virtual Cycling" (place plus type).

### Garmin

- `garminconnect.Garmin.upload_activity(path)` posts a multipart upload; the file extension picks the format (FIT, GPX, TCX).
  Its success, duplicate and pending answers are not verified yet (Left to the builder).
- `garminconnect.Garmin.set_activity_name(activity_id, title)` renames an activity (one PUT).
- Pace calls Garmin through `pace.api.safe_call` (10 calls a minute) and writes through `pace.writes`.

### Pace

- `pace schema` is static (`REGISTRY` plus `STATIC_COMMANDS` in `pace/commands/schema.py`), and `tests/test_skill.py` checks every `pace ...` command named in the skills against it.
  So the sync commands are core commands, and a source adds a name, never a command.
- `pace init` writes `.pace/.gitignore` only when it is missing, so existing folders never get new ignore lines.
- `pace/store.py` gives atomic JSON writes (0600) and an advisory `flock`.
- marcelorodrigo/mywhoosh-to-garmin is GPLv3: no code is copied; the API facts above are written from scratch.

## Approaches

1. A built-in `pace mywhoosh` command group.
   Simplest, and the schema and skills cover it, but every new source would be another command group and more skill text.
2. A separate plugin package through the existing `pace.commands` entry point.
   Optional to install, but plugin commands are not in `pace schema`: the coach and `/dash` would name commands that may not exist, and the drift tests would not cover them.
3. A generic `pace sync` core with sources as plugins, built-in sources pre-installed (chosen by the athlete).
   The skills only know `pace sync`; any number of sources; a third party adds a source without touching commands or skills.
   More work now, but the Strava backfill use case is real.

## Design

### Commands

```
pace sync sources
pace sync login SOURCE [--remember]
pace sync logout SOURCE
pace sync enable SOURCE [--since DATE]
pace sync disable SOURCE
pace sync run [--source SOURCE] [--from DATE] [--to DATE] [--max-calls N] [--max-seconds S] [--dry-run]
```

- `sources`: every known source with `name`, `title`, `builtin`, `enabled`, `since`, `logged_in`, `remembered`, `expires_at`, `last_run` (`at`, `status`, `uploaded`) and `gave_up` (the rides given up, each with `source_id`, `start`, `title`, `code`, `message` and `at`, the ISO UTC time of its last failure, so when it was given up).
  It makes no network call.
- `login`: human-only, like `pace auth login`: interactive prompts and plain text, not an envelope.
  The agent never runs it; it asks the athlete to run `cd <folder> && pace sync login mywhoosh --remember` in their own terminal.
- `logout`: the source's `logout` deletes its session and stored password; MyWhoosh keeps its device id, so the next login needs no new device approval.
- `enable`: a local write that records the source as enabled with `since` (default: 14 days before today).
  It works before the login; its output then carries `logged_in: false` and the login hint.
- `disable`: stops automatic runs for the source and keeps its login.
- `run`: syncs every enabled source, or only `--source` (which must be enabled, else `bad_args`).
  - Window: `--from` to `--to`; by default from the later of `since` and 30 days ago, to now.
    An explicit `--from` may go before `since` (backfill).
  - `--max-calls N` (default 30) and `--max-seconds S` (default 240): the run's budget, shared by all sources, with the flags and defaults of `pace export` and `pace requests apply` (Run steps).
    A big backfill passes a larger budget, for example `--max-seconds 900`.
  - `--dry-run`: makes the reads (sessions, source lists, the Garmin lookup) and reports what would be uploaded, newest first, and what is matched; no download, no upload, no rename, no ledger write.
    It counts nothing either: a pending upload that a real run would fail (step 3) is not reported in `failed`.
  - It is a Garmin write (`"write": true` in the schema).

Statuses are `ok`, `in_use` (the source is busy, for MyWhoosh a ride in progress: try next run), `auth_required` (the athlete must run `pace sync login`), `not_logged_in` and `error`.

### Where things live

Everything is under `$PACE_HOME/sync/` (the athlete folder's `.pace/sync/`):

- `sources.json`: per source `{enabled, since, last_run}`.
- `ledger.json`: per source, per source activity id: `{status, start, title, garmin_id, rename, attempts, error, at}` with `status` one of `uploaded`, `on_garmin`, `failed`, and `rename` (uploaded rides only) one of `done`, `pending`, `refused`.
- `run.lock`: the run lock.
- `<source>/`: the source's login dir, created 0700 with its own `.gitignore` holding `*`, so the login stays out of git in folders whose `.pace/.gitignore` predates sync.
  Files in it are written 0600.
- `tmp/`: the file being uploaded, deleted after the upload.

### Run steps

The whole run holds the lock on `run.lock` (`pace.store.locked`, about 2 s timeout).
A second run that finds it held fails with `internal` and "busy" in the message, which `/dash` already treats as "leave it for the next run".

The run works inside one budget for all sources: `pace.ratelimit.budget(--max-calls, --max-seconds)`, the mechanism of `pace export` and `pace requests apply`.
Past it, Garmin calls answer `deferred` without being sent, and pace stops by itself and reports what is left, instead of being killed by its caller's timeout with no output.
Source calls are not rate-limited, so the core also watches the clock for them: it passes the time left to `list` and `download` (`timeout_s`), each call finishes or fails within it (all its HTTP requests together), and a ride starts only while time is left for it.
A source failure when the budget's time is nearly spent counts as the budget running out, not as a source error.
A default run must return before the 5-minute timeout `/dash` gives it.

1. Per source, in order: the session (the source makes sure it has a usable login, MyWhoosh below), then the list of its activities in the window.
   A failure sets the source's status (`auth_required`, `in_use`, `not_logged_in`, `error`) and the run goes on with the next source.
   The core drops a listed ride it cannot match or record (no string id, no aware start, a duration outside 0 to 7 days) and adds it to the source's `skipped`.
   A listing with skipped rows and no readable ride sets `error` with "<n> <Title> rides could not be read." ("ride" for one), so a changed answer format never looks like "nothing new"; nothing is uploaded or counted for it.
   A partial count stays `ok`.
2. Drop the rides the ledger holds as `on_garmin`, as `uploaded` with a Garmin id, and as `failed` with 3 attempts (unless `--from` or `--to` was given: an explicit range retries them).
   An `uploaded` ride without a Garmin id (a pending upload) stays for the lookup in step 3 only; it is never uploaded again from that status.
3. For the rides left from all sources, one Garmin `get_activities_by_date` over their dates plus one day on each side, bypassing the cache.
   A Garmin activity whose time span overlaps the ride's span by at least half of the longer of the two is the same ride, so a short recording that happens to fall inside a ride does not hide it.
   `matched` shows the Garmin activity's name and type, so a dry run makes a wrong match visible.
   For a new ride the ledger records `on_garmin` with its id, and nothing is uploaded.
   This catches the manual imports, and a watch-recorded indoor ride of the same session.
   For a pending upload the ledger gets the id and its `rename` becomes `pending`; a pending upload still not found a day after it was sent becomes `failed` (attempts plus one), so a later run uploads it again.
   A dry run does neither.
4. Renames left `pending` by step 3 or by an earlier run, in the ledger of every enabled source (not only rides in the window): one Garmin call each.
5. Uploads: the rides left from all sources, newest first, so the latest ride (the one the coach reviews) goes out first and a backlog fills in over later runs.
   Per ride: download, gunzip when gzipped, check the FIT header (`.FIT` at bytes 8 to 11) for FIT files, write to `tmp/<source>-<id>.<ext>`, upload, delete the temp file.
   - An activity id in the answer: ledger `uploaded` with that id, then the rename at once.
   - A duplicate answer (409 or Garmin's "Duplicate Activity"): look the ride up on Garmin by time again and record `on_garmin` (id null when not found).
   - Accepted without an id (pending): ledger `uploaded` with `garmin_id: null`.
     This is Garmin's usual answer (garth's documented upload answer has empty `successes`): Garmin processes the file after answering.
     So after the uploads the run waits a few seconds and looks this run's pending rides up by time, at most twice and only while the budget allows, and renames the ones it finds; the rest are found by a later run (step 3).
   - A permanent refusal (Garmin `rejected` or another 4xx that is not 401, 409 or 429; a bad FIT header; an unsupported format): ledger `failed` with the error code and `attempts` plus one.
     At 3 attempts the ride is given up: later automatic runs skip it, and an explicit range retries it.
   - A download failure with status `error` (network, timeout, a 5xx, the file not ready, or any unexpected exception, reported by its class name only): the ride goes to `remaining`, uncounted, and the run goes on with the source's next ride, so one file the source cannot give never blocks its older rides.
     A second such failure in a row of the same source (a successful download in between resets the count) stops that source for this run with status `error`, and its rides not tried go to `remaining`, uncounted; the other sources go on.
   - A download failure with another status (`auth_required`, for example a 401 it cannot fix, `in_use`, `not_logged_in`): that source stops at once with that status, and the ride and its rides not tried go to `remaining`, uncounted.
   - `rate_limited` or no answer from Garmin: the run stops, because every later upload would meet it (both already stop the budget in `safe_call`); `stopped` names it, and the ride and the rides not tried go to `remaining`, uncounted.
   - A Garmin 5xx: the ride goes to `remaining`, uncounted, and the run goes on with the next ride, so one file Garmin cannot process never blocks the older rides; a second 5xx in a row stops the run (`stopped: "network"`).
   - An unexpected error on the upload (`internal`): counted like a refusal, for the same reason.
   - The budget spent (a `deferred` answer, or too little time left to start a ride): the run stops with `stopped: "budget"`, and the rides not tried go to `remaining`.
   The ledger is saved after each ride, so a crash loses at most one record, and step 3 catches that ride on the next run.
6. After any upload or rename, and when step 3 found the Garmin id of an earlier upload, drop the cached activity lists (the `get_activities_by_date` prefix and the other activity lists, through `pace.writes.invalidate`) and the renamed activities, so `plan status` and the export see the new rides.

Renames: when the source gives a title (MyWhoosh: `title`), it becomes the Garmin activity name of a ride pace uploaded.
Rides matched to an existing Garmin activity (`on_garmin`) are never renamed: the athlete may have named them.
The ledger's `rename` ends `done`, stays `pending` when the call was not sent or failed without a refusal (budget spent, `rate_limited`, `network`, a 5xx; step 4 of a later run sends it), or ends `refused` on a 4xx (a warning on that ride, not retried).
A rename problem never stops the run, and the upload stays `uploaded` in every case.

### Output

```json
{"ok": true, "command": "sync run", "data": {
  "stopped": "budget",
  "sources": [{
    "source": "mywhoosh", "title": "MyWhoosh", "status": "ok",
    "window": {"from": "2026-11-16", "to": "2026-12-16"},
    "uploaded": [{"source_id": "...", "start": "2026-12-15T16:52:56Z", "title": "MyWhoosh - Zone 2 Endurance #1",
                  "garmin_id": 1000000001, "rename": "done"}],
    "matched": [{"source_id": "...", "start": "...", "title": "...", "garmin_id": 1000000002,
                 "garmin_name": "Al Ain Virtual Cycling", "garmin_type": "virtual_ride"}],
    "renamed": [],
    "failed": [{"source_id": "...", "start": "...", "title": "...", "code": "rejected", "message": "...",
                "attempts": 3, "gave_up": true, "new": true, "at": "2026-12-16T08:00:00Z"}],
    "remaining": [{"source_id": "...", "start": "2026-12-02T17:05:10Z", "title": "MyWhoosh - Sweet Spot #2"}],
    "planned": [],
    "skipped": 0, "message": null, "hint": null}]}}
```

`stopped` is null when every ride was tried, `"budget"` when the budget ran out, or the Garmin error code that stopped the run.
It can also be set when every ride was tried but a rename or the same-run lookup of a pending upload was cut short (budget or throttle).
There is no top-level `window`: each source entry has its own (`from` and `to`), since each source has its own `since`.
Each entry also carries the source's `title`, `planned` (`--dry-run`: what would be uploaded), `renamed` (renames left pending earlier and sent in this run), `skipped` (Run steps, step 1) and `message` (for `error`, or when the time ran out before the source was listed).
`remaining` lists, newest first, the rides of the source that this run neither synced nor counted (not tried, or left by a failed download or a Garmin 5xx); the next run tries them.
`failed` lists every ride the ledger holds as `failed` inside the window, given up or not; `new` marks the ones this run counted, and `at` is the record's time (its last failure, ISO UTC), so for a given-up ride when it was given up.
A source's problem stays inside its entry (with `hint` for `auth_required`), and the envelope stays `ok: true`, so `/dash` goes on.
Pace's own Garmin login failing is the usual `auth_required` envelope error, as for every command.

### Source interface

A source is a class with:

- `name` (`"mywhoosh"`) and `title` (`"MyWhoosh"`).
- `login(store, remember)`: interactive, human-only; prompts for what the source needs.
- `session(store) -> SessionInfo`: `logged_in`, `remembered`, `expires_at`; no network.
- `list(store, start, end, timeout_s) -> Listing(activities, skipped)`: `activities` is a list of `SourceActivity` with `source_id`, `start` (aware UTC), `duration_s`, `title` (optional), `sport` (optional, informative) and `ref` (optional: the source's own download handle, for MyWhoosh the `activityFileId`); `skipped` counts the rows the source could not read.
- `download(store, activity, timeout_s) -> SourceFile`: `data` (bytes) and `ext` (`"fit"`, `"gpx"` or `"tcx"`).
- `logout(store) -> list[str]`: deletes the login files the source keeps (MyWhoosh: session and stored password) and returns their names.
- `timeout_s` is the run's time left: the call (all its HTTP requests together) finishes or fails within it.
- Errors are raised as `SourceError(status, message, hint)` with `status` one of the statuses above.

`store` is the source's login dir helper: read and write JSON files 0600 inside `.pace/sync/<name>/`.
Methods are plain synchronous code; the core calls `list` and `download` in a thread.
Source network calls do not go through Garmin's rate limiter.
Sources never print to stdout or stderr except in `login`.

Registry: built-in sources are listed in pace's code; third-party sources come from the `pace.sources` entry point group (name to class).
A built-in wins a name clash; a source that fails to load is logged (visible with `--verbose`) and left out, as `pace/plugins.py` does for command plugins.

### MyWhoosh source

- Login dir: `device.json` (`device_id`, kept by logout), `session.json` (`access_token`, `whoosh_id`, `expires_at` from the JWT `exp`, read without checking the signature), and `credentials.json` (`email`, `password`) only with `--remember`.
  A login without `--remember` removes `credentials.json`.
- `login`: prompts for email and password (`getpass`).
  Device trust: prints that MyWhoosh emailed the account a device approval, waits for Enter after the athlete approved it, and tries again (3 tries).
  `LoginType 4`: says MyWhoosh reports the account in use (a ride in progress) and to retry after the ride.
  A wrong password: says so and prompts again.
- Session before a run: a token valid for more than one hour is used.
  With a remembered password, a token that expires within 2 days is renewed by a new login; if that login answers `LoginType 4`, or fails in transport or with an HTTP error, the old token is used and the renewal waits for the next run.
  A renewal MyWhoosh refuses (a wrong password or device trust) gives `auth_required` with the login hint at once, so the athlete hears it before the token runs out.
  An answer of unknown shape (neither a login nor a refusal, for example a maintenance message) keeps the old token and the password, like `LoginType 4`.
  A refusal with `Success: false` or device trust also forgets the remembered password, so later runs neither retry it (the account could lock) nor trigger a device approval email each time.
  An expired token with a remembered password: new login (`LoginType 4` gives `in_use`, device trust gives `auth_required`).
  Without a remembered password: `auth_required` with the hint `cd <folder> && pace sync login mywhoosh --remember`.
- `list`: pages with `sortDate: "DESC"` (and `limit: 20`, which the server ignores today), until a page's oldest ride starts before the window or `currentPage >= totalPages`; rides outside the window are dropped.
  A row without `id`, `activityFileId`, a parseable `rideDuration` or a parseable `startDatetime` is skipped and counted in a `skipped` field of the source's output (none readable makes the source `error`, Run steps).
- `download`: as in the findings; the S3 `GET` carries no Bearer header.
- HTTP 401 on `list` or `download`: with a remembered password, one new login and one retry; without, `auth_required`.
- Requests send a neutral `User-Agent` (`pace`), with timeouts of 30 s (API) and 60 s (file), each capped by the time left of the call.
  The file is read in chunks, up to 50 MB, and only from an `https` URL.

### Coach skill

- Session start: `pace sync run --max-seconds 60` joins the first parallel batch (`pace auth status`, `pace diary show`), so the run review and `plan status` see new rides.
  The short budget keeps the session start quick: one new ride takes about 10 s, and a backlog is left to `/dash` and later sessions.
  With no source enabled it returns at once with no network call.
- Its output in the session: one line per uploaded ride ("Synced from MyWhoosh: Zone 2 Endurance #1, 15/12"); a source in `auth_required` or `not_logged_in` gets one line asking the athlete to run its `hint` command in their own terminal, and the session goes on (unlike pace's own Garmin login, which stops it); each given-up ride whose `at` is on or after D (the run review's date: the date of `checkin.last`, at most 21 days back; 7 days back when unset) gets one line, once per session, with its message and an offer to retry it (`pace sync run --source SOURCE --from DATE --to DATE`, which needs no further yes), because `/dash` runs retry and give up rides too and `new` alone would miss those; older give-ups only when the athlete asks, from `pace sync sources`; a non-zero `skipped` on a source in `ok` gets one line; `in_use` and "busy" (a `/dash` run holds the lock) say nothing; `error` gets one line; rides in `remaining` get one line ("5 MyWhoosh rides are not on Garmin yet, the next sync sends them"), and a `stopped` Garmin error code is named in it.
- On the athlete's request: `pace sync sources` to show them, `pace sync enable SOURCE` and `pace sync disable SOURCE`, saying what was done; when the source is not logged in, ask the athlete to run the login themselves.
- Writes section: `pace sync run` runs without asking, because enabling a source is the athlete's yes for its uploads; `pace sync enable` runs only on the athlete's request, because it is that yes.
- `reference.md`: the sync commands in the command map.

### /dash

- `allowed-tools` gains `Bash(pace sync run *)`.
- Step 1 gains `pace sync run` (5-minute timeout) in parallel with the other two, so it finishes before the export in step 4.
- Reply: "synced N rides from MyWhoosh" when any were uploaded, plus "M left for the next run" when `remaining` is not empty (and the `stopped` Garmin error code, when it is not `budget`); a source in `auth_required` or `not_logged_in`: "MyWhoosh login needed: run `<hint>`"; rides given up in this run (`gave_up` and `new`): "N MyWhoosh rides could not be synced, ask the coach"; `in_use`: nothing; `error`: named once; "busy": nothing.
- Cost per `/dash` run with MyWhoosh enabled and no new ride: one MyWhoosh list call and no Garmin call.

### Docs

- README: a Sync section (log in yourself, `--remember` and its trade-off: the password kept in plain text, readable only by you; enable; what runs it, and that the coach and `/dash` report rides they could not sync).
- `docs/PLUGINS.md`: a "Sync sources" section with the `pace.sources` entry point, the source interface and its rules.
- `pace schema`: a `sync` group, five sync commands in `STATIC_COMMANDS` (`sync run` with `"write": true`), and a note on the statuses.
  `sync login` is human-only and not in the schema, like `pace auth login`.
- `tests/test_skill.py`: `sync login` joins `auth login` as human-only; `DASH_TOOLS` gains the new rule.

### Tests

All ids in tests and fixtures are synthetic.

- Matching: exact start, a start a few minutes off, a watch-recorded indoor ride overlapping the source ride, an adjacent run that does not overlap enough, a short recording inside a ride.
- Ledger: `uploaded` and `on_garmin` skipped; permanent refusals counted up to 3 attempts, transient failures not counted; an explicit range retries given-up rides.
- Run flow with a fake source and a fake `safe_call`: success then rename, a refused rename, a deferred rename sent by the next run, duplicate, pending then id found on the next run, `--dry-run` with no download and no upload, lock busy, a source error next to a healthy source.
- A listing with only skipped rows (`error`) and one with some (`ok`); a failed download skipped while a second in a row stops its source; a dry run counting no lost pending upload; a found pending upload dropping the cached lists.
- Budget: two sources uploaded newest first across both; the budget running out mid-run (`stopped: "budget"`, `remaining` listing the rides not tried, nothing counted); a Garmin `rate_limited` stopping the run while a source failure stops only its source; a slow source download cut by `timeout_s`.
- MyWhoosh client with fake HTTP: login success, device trust, `LoginType 4`, wrong password, 401 with and without a remembered password, renewal near expiry (refused: `auth_required` at once; in use, no answer or an unknown answer: the old token), paging stop, gzip, a bad FIT header.
- Registry: built-in plus an entry point source, a name clash, a source that fails to load.
- Login dir: modes 0700 and 0600, its `.gitignore`, logout keeping the device id.
- Skill drift tests as above.

## Left to the builder

- Garmin's upload answers for success, duplicate and pending: check them live on the first real run, which is the 2026-12-15 ride (run `pace sync run --dry-run` first and show the athlete the result before the real run).
- Whether MyWhoosh token calls work during a ride (an open, idle app is fine, see the findings); if they fail in a way not listed above, treat it as `in_use`.
- The time a ride needs before it may start (the margin under `--max-seconds`), as long as a default run returns inside `/dash`'s 5-minute timeout.
- Module layout, exact wording of the skills and the login prompts.

## Calls made in design (not asked of the athlete)

- Uploaded rides are renamed to the MyWhoosh workout title.
- `enable` defaults `since` to 14 days before today; automatic runs look back at most 30 days.
- Same ride: time spans overlapping by at least half of the longer one.
- Logout keeps the device id; enable works before login.
- The coach runs sync at every session start; a source login problem does not stop the session.
- Login dirs carry their own `.gitignore`.
- Only permanent refusals count toward a ride's 3 attempts; transient failures retry on the next run without counting.
  A given-up ride is retried only by an explicit range; the coach raises, once per session, each give-up whose `at` is on or after D, including those of `/dash` runs.
- `not_logged_in` is handled like `auth_required` in the coach and `/dash`.
- Garmin throttling or not answering stops the whole run (every source uploads to the same Garmin); a 5xx skips the ride and only a second one in a row stops the run; a source failure stops only that source.
- A failed download skips its ride, and only a second one in a row of the same source stops that source, as a 5xx does for the run.
- A listing with skipped rows and no readable ride is an `error`, not "nothing new".
- A renewal MyWhoosh refuses asks for a login at once; in use, no answer or an unknown answer keeps the old token.
- A rename that was not sent (budget spent, throttle, no answer) is sent by the next run; a refused rename is not retried.
- Built-in sources listed in code, third-party ones from the entry point.
