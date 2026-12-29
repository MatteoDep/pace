# pace serve Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Serve the training dashboard from the athlete's computer over Tailscale, refreshing itself and applying presses without a Claude session.

**Architecture:** `pace serve` is one standard-library HTTP server on localhost with one worker thread that runs `pace sync run`, `pace requests apply` and `pace export` as subprocesses. The current page moves over on a small local `dash` script, keeps its data and unsent presses on the phone, and takes its layout from the recipe. Four fixes to token saving, call limits and cache lifetimes come first, because hourly runs depend on them.

**Tech Stack:** Python 3.14 standard library, Typer, SQLite (existing cache), plain JavaScript, d3 7.9.0 (vendored), service worker, IndexedDB, Background Sync.

**Spec:** `docs/superpowers/specs/2026-12-29-serve-dashboard-design.md`

## Global Constraints

- No new Python dependency; the page loads nothing from another site.
- Listen on `127.0.0.1` only; default port 8788.
- Refresh every 3600 s, on page open when the last attempt is over 900 s old, and export after each applied press.
- Timeouts: 300 s for sync and apply, 600 s for export. `POST` bodies at most 64 KB.
- The repo is public: no real host, tailnet, Garmin id or artifact link in code, tests, docs or commits. Examples use `box.example-tailnet.ts.net`.
- No test calls Garmin or touches the real data directory (`tests/conftest.py` guards).
- ASCII only in skills and docs; one sentence per line in markdown. The page's own text keeps its existing characters.
- Commits carry no Claude attribution.
- The installed `pace` is an editable install of the main checkout, so implement in a separate worktree and leave the main checkout on `master`.
- Use `.venv/bin/python` (or `uv ... --no-config`), never plain `uv`; `uvx --no-config` for Playwright.
- Per task, run its own test files. Run the full suite before the last commit of a task as parallel parts:
  `ls tests/test_*.py | xargs -P 6 -n 9 .venv/bin/python -m pytest -q` (exit 0 means every part passed).
- Lint with `.venv/bin/ruff check pace tests` before each commit.

## Review Focus

1. The computer wakes and the first refresh runs before the network is up: retried after 10 minutes, not an hour (Task 6).
2. The reply to a press is lost and the phone sends it again after it was applied: answered with its outcome, never queued again (Task 5).
3. The hourly call limit is reached during a coach session: commands answer `deferred` at once instead of hanging for up to an hour (Task 2).
4. `requests-pending.json` is damaged: the page still opens and says so, and the file is not overwritten (Tasks 5 and 7).
5. A new `pace` version is installed while the phone holds the old page and unsent presses: the page updates and the presses survive (Task 9).

## File map

| File | Responsibility |
|---|---|
| `pace/auth.py`, `pace/ratelimit.py`, `pace/cache.py`, `pace/spec.py`, `pace/commands/activity.py` | the four fixes |
| `pace/recipe.py`, `pace/commands/export.py` | the `layout` key |
| `pace/serve/pending.py` | waiting requests, recent outcomes, settings changes |
| `pace/serve/jobs.py` | subprocess runner and worker thread |
| `pace/serve/http.py` | access rules and routes |
| `pace/commands/serve.py` | the `pace serve` command |
| `pace/serve/web/` | the page and what it loads |
| `tests/page_check.py` | browser check, run by hand, not collected by pytest |

---

### Task 1: Save renewed Garmin tokens

**Files:**
- Modify: `pace/auth.py` (`init_api`, both the token path and the password path)
- Test: `tests/test_auth_tokens.py`

**Interfaces:**
- Produces: `auth.save_renewed_token(garth_client) -> None`, called after a successful token login.

Rules:
- When `garth_client.oauth2_token` differs from the stored `oauth2_token.json`, write only that file, with `store.save_json(path, dataclasses.asdict(token))`, under `store.locked(path)`.
- Under the lock, write only if the stored `oauth1_token.json` still equals the client's `oauth1_token`: another process may have logged in to another account meanwhile.
- A failure to write or lock is logged with `envelope.log` and never fails the command.
- A missing token store directory means a logout: write nothing, and do not create it (`store.locked` would).
- The password login's `garth.dump` runs under the same lock.
- Import `pace.store` and `pace.envelope` inside the function: `store -> envelope -> api -> auth` is a cycle otherwise.

- [ ] **Step 1: Write the failing tests** (fake garth clients with real `OAuth1Token`/`OAuth2Token` objects in `tmp_path`)

```python
def test_renewed_token_is_written_and_loads_again(store_dir):
    client = _client(store_dir, oauth2_expires_at=NEW)      # the file still holds OLD
    auth.save_renewed_token(client)
    fresh = garth.Client(); fresh.load(str(store_dir))
    assert fresh.oauth2_token.expires_at == NEW
    assert (store_dir / "oauth2_token.json").stat().st_mode & 0o777 == 0o600

def test_unchanged_token_is_not_rewritten(store_dir): ...    # same st_mtime_ns before and after
def test_other_account_logged_in_meanwhile_is_kept(store_dir): ...  # stored oauth1 differs: files byte-identical
def test_logged_out_meanwhile_is_not_recreated(store_dir): ...  # directory removed: still missing after
def test_unwritable_store_does_not_fail(store_dir, monkeypatch): ... # store.save_json raises OSError: returns None
def test_init_api_saves_after_token_login(store_dir, monkeypatch): ... # fake Garmin.login renews; file holds NEW
```

- [ ] **Step 2:** Run `.venv/bin/python -m pytest -q tests/test_auth_tokens.py`; expected: FAIL, `save_renewed_token` missing.
- [ ] **Step 3:** Implement as above.
- [ ] **Step 4:** Run it with `tests/test_auth_folder.py tests/test_api_errors.py`; expected: PASS.
- [ ] **Step 5:** Commit `fix(auth): save the renewed Garmin token`.

### Task 2: Share the call limits between processes

**Files:**
- Modify: `pace/ratelimit.py`, `tests/conftest.py`, `docs/CONTRACT.md` (limits), `pace/envelope.py` (`deferred` hint)
- Test: `tests/test_ratelimit.py`

**Interfaces:**
- Produces: `RateLimiter(min_interval=2.0, per_minute=10, per_hour=100, per_day=500, shared=False, max_wait=90.0)`. The module's `limiter` uses `shared=True`.

Rules:
- With `shared=True`, the history is a table `calls(at REAL)` in `config.CACHE_DB` (read at call time), in wall-clock `time.time()`; checking the caps and adding the call is one `BEGIN IMMEDIATE` transaction with a 10 s busy timeout. Never sleep inside the transaction.
- Rows older than a day, or more than 60 s in the future (the clock moved back), are deleted.
- `pace cache clear` keeps the table: a cleared cache must not reset the limits.
- An SQLite error falls back to this process's own history and is logged.
- With `shared=False` the behavior is as today, so existing tests keep their limiter.
- Without a budget, a wait over `max_wait` raises `BudgetExhausted("the limit of 100 calls an hour is reached; free again in N min")` (or `500 calls a day`), which `api._call` already turns into `deferred`. With a budget, the existing check applies as well.
- The `deferred` hint gains: `or the shared hourly or daily call limit is reached`.
- `conftest.py`: an autouse fixture gives `pace.ratelimit.limiter` its own database under `tmp_path`.

- [ ] **Step 1: Write the failing tests**

```python
def test_two_limiters_share_one_history(db):
    # two instances stand in for two processes; per_minute=3
    ...; assert the 4th acquire, on the second instance, waits (wait_for times out at 0.2 s)

def test_two_real_processes_never_pass_the_cap(db): ...  # 2 subprocesses, 10 tries each, per_hour=12: 12 rows
def test_hour_limit_without_budget_raises_at_once(db):
    with pytest.raises(BudgetExhausted, match="100 calls an hour"): ...  # 100 rows seeded; returns in < 1 s
def test_future_rows_are_dropped(db): ...                # row at now + 3600: acquire returns at once
def test_cache_clear_keeps_the_history(db): ...
def test_unusable_database_falls_back(db): ...           # path is a directory: acquire works, own history == 1
```

- [ ] **Step 2:** Run `.venv/bin/python -m pytest -q tests/test_ratelimit.py`; expected: the new tests FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run it with `tests/test_api_errors.py tests/test_exporter.py tests/test_pagerequests.py tests/test_schema.py tests/test_cache.py`; expected: PASS.
- [ ] **Step 5:** Commit `fix(ratelimit): share the call limits between pace processes`.

### Task 3: Cache lifetimes that fit an hourly refresh

**Files:**
- Modify: `pace/cache.py`, `pace/commands/_helpers.py`, `pace/commands/activity.py`, `pace/pagerequests.py:325`, `pace/spec.py` (`gear activities`), `pace/recipe.py` (order), `docs/CONTRACT.md` (lines about `activity show` and `gear activities` lifetimes, and the default recipe)
- Test: `tests/test_cache.py`, `tests/test_activity.py`, `tests/test_gear_cmd.py`, `tests/test_exporter.py`

**Interfaces:**
- Produces: `get_or_fetch(..., ttl: int | Callable[[Any], int], ...)` and the same for `cached_call`; a callable gets the fetched value. `activity.detail_ttl(activity: Any) -> int`. `Cache.peek(key: str) -> Any | None`, the stored value even when expired.

Rules:
- `detail_ttl`: 600 when `summaryDTO.startTimeGMT` (UTC, no zone in the text) is less than 48 h ago, else `DETAIL_TTL`; missing or unreadable start -> `DETAIL_TTL`. Used by `activity show` and by `pagerequests`, which share the cache key. `splits`, `weather` and `gear` keep theirs.
- `gear activities` gets `TTL_GEAR_ACTIVITIES = 21600`.
- `activity list`, when it fetched and its newest activity id is not in the previous stored list for that key, invalidates `get_gear_activities:`, since Garmin links the default shoe to a new activity by itself.
  No previous stored list counts as changed (`pace sync run` deletes it after an upload).
- `DEFAULT_RECIPE` runs `activities` before `shoes` and `shoe_activities`, so that takes effect in the same export, and gains the two datasets the page needs:
  - `plan`: `plan status`, argv `["--past", "7", "--ahead", "35", "--no-effort"]`, rows `days`, columns `date`, `sessions`, `unplanned`.
  - `plan_blocks`: `plan show`, argv `["--past", "0", "--ahead", "150"]`, rows `blocks`, columns `id`, `name`, `phase`, `start`, `end`, `focus`.

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize("age_h, ttl", [(1, 600), (47, 600), (49, 86400)])
def test_detail_ttl(age_h, ttl): ...
@pytest.mark.parametrize("bad", [None, [], {}, {"summaryDTO": None}, {"summaryDTO": {"startTimeGMT": "x"}}])
def test_detail_ttl_unreadable(bad): assert detail_ttl(bad) == 86400

def test_callable_ttl_is_applied_to_the_fetched_value(cache): ...
def test_new_activity_drops_gear_lists(fake): ...        # list [2, 1] stored and expired, now [3, 2, 1]: key gone
def test_no_previous_list_drops_gear_lists(fake): ...
def test_same_activities_keep_gear_lists(fake): ...
def test_default_recipe_without_a_plan_exports(fake): ... # no plan.json: plan and plan_blocks have 0 rows, not stale
```

- [ ] **Step 2:** Run the four files; expected: the new tests FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run them again with `tests/test_pagerequests.py tests/test_recipe.py tests/test_spec.py`; expected: PASS.
- [ ] **Step 5:** Commit `fix(cache): recent activities refresh within minutes, shoe lists within hours`.

### Task 4: `layout` in the recipe, honest section times, one export at a time

**Files:**
- Modify: `pace/exporter.py`, `pace/recipe.py`, `pace/commands/export.py`, `pace/commands/schema.py` (`export` block), `docs/CONTRACT.md` (Recipe, Bundle)
- Test: `tests/test_recipe.py`, `tests/test_exporter.py`

**Interfaces:**
- Produces: `recipe.SECTIONS = ("week", "weekly_chart", "plan", "health", "predictions", "activities")`; `recipe.VIEWS = ("line", "bar", "table")`; `recipe.parse_layout(obj: Any, datasets: list[Dataset]) -> list[str | dict] | None`. The bundle has a top-level `"layout"` only when the recipe has one.

Rules, each broken one is `bad_args` with a `recipe: layout[i]: ...` message:
- A list of 1 to 20 items; a built-in name at most once.
- `line` and `bar`: exactly `title`, `dataset`, `view`, `x`, `y`; `y` is a list of 1 to 4 columns.
- `table`: exactly `title`, `dataset`, `view`, `columns`; `columns` is a list of 1 to 8 columns.
- `title` is 1 to 80 characters; `dataset` is an id in the recipe; every column is one of that dataset's columns or, for a `foreach` dataset, `parent.<placeholder>`.
- `parse_recipe` accepts the extra key; `pace export` and `--check` call `parse_layout`.
- `pace schema` -> `export` lists `layout_sections` and `layout_views`.

Rules for the export itself:
- A `foreach` section in which a child failed with `network`, `rate_limited` or `deferred`, and that has a usable previous section, keeps the previous section's `generated`. Today it gets the current time over old rows. Other codes do not hold the time back, or one deleted shoe would freeze it for good.
- `pace export` holds `store.locked(<out>, timeout_s=60)` from reading the previous bundle to writing the new one, so an export that started before a plan edit cannot overwrite a later one. The usual "busy" error comes after 60 s. `--check` and `--init` take no lock.

- [ ] **Step 1: Write the failing tests:** one accepted layout with all item kinds that round-trips into the bundle unchanged; one parametrized test with a case per rule above; one that a recipe without `layout` gives a bundle without the key; `test_foreach_network_failure_keeps_the_previous_time`, `test_foreach_missing_child_does_not_hold_the_time_back`, and `test_second_export_waits_then_is_busy` (timeout shortened).
- [ ] **Step 2:** Run `.venv/bin/python -m pytest -q tests/test_recipe.py tests/test_exporter.py`; expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run them with `tests/test_schema.py`; expected: PASS.
- [ ] **Step 5:** Commit `feat(export): layout in the recipe`.

### Task 5: Waiting requests, outcomes and settings

**Files:**
- Create: `pace/serve/__init__.py`, `pace/serve/pending.py`
- Modify: `pace/commands/requests_cmd.py` (`requests list`), `pace/commands/schema.py`, `pace/skills/pace/reference.md` (every command must be listed there)
- Test: `tests/test_serve_pending.py`, `tests/test_requests_cmd.py`

**Interfaces:**
- Consumes: `pagerequests.check(req, today)`, `store.locked/load_json/save_json`, `diary.transaction()`, `diary.set_profile(data, key, value)`.
- Produces, in `pending.py`:
  - `path() -> Path`: `$PACE_HOME/dashboard/requests-pending.json`
  - `load() -> dict`: `{"waiting": [{id, at, op, params}], "outcomes": [{id, at, op, params, status, reason, time}], "settings_ids": [str]}`; damaged file -> `PaceError("internal")`
  - `add(reqs: list, today: date) -> list[dict]`: one `{id, status, reason}` per request, status `waiting`, `applied` or `refused`
  - `settle(results: list[dict], now: datetime) -> int`: takes the `data` of `pace requests apply`, returns how many were applied
  - `settings() -> dict`: `{"weight_days", "gear", "units"}` with the defaults 7, False, "metric"
  - `apply_settings(change: dict) -> dict`: `{id, at, weight_days?, gear?, units?}` -> the settings after it

Rules:
- `add`: an id in `outcomes` returns that outcome; an id already waiting returns `waiting`; a request that fails `check` is refused and recorded as an outcome when its id is valid; when it would make more than 200 waiting -> `PaceError("internal", "... is full")`, nothing saved, so that the phone keeps its presses (503).
- `settle`: `applied` and `refused` move to `outcomes` (newest 50 kept); `failed`, and results without a known id, change nothing. Requests added meanwhile stay.
- `apply_settings`: strict JSON types (`true` is not an integer); unknown keys and an empty change are `bad_args`; all fields in one diary transaction; an id among the last 50 in `settings_ids` changes nothing and returns the current settings.
- `pace requests list` returns `{"waiting": [...], "outcomes": [...]}`; no network, no write; a missing file gives two empty lists.

- [ ] **Step 1: Write the failing tests**

```python
def test_add_survives_a_restart(home): ...               # add, then load(): waiting holds it, mode 0600
def test_repeated_id_while_waiting_is_kept_once(home): ...
def test_repeat_after_applied_returns_the_outcome(home):
    pending.add([REQ], TODAY); pending.settle([{"id": REQ["id"], "status": "applied", "reason": None}], NOW)
    assert pending.add([REQ], TODAY) == [{"id": REQ["id"], "status": "applied", "reason": None}]
    assert pending.load()["waiting"] == []
def test_failed_stays_waiting(home): ...
def test_request_added_during_a_run_is_not_lost(home): ... # settle only knows the first id
def test_bad_request_is_refused_and_good_one_kept(home): ...
def test_damaged_file_is_never_overwritten(home): ...     # bytes identical after add() raises internal
def test_settings_change_repeated_later_is_ignored(home): ...  # change a, coach sets b, change a resent: b stays
@pytest.mark.parametrize("bad", [{"weight_days": True}, {"weight_days": 91}, {"gear": "true"}, {"units": "x"}, {"goal": "x"}, {}])
def test_bad_settings_change_nothing(home, bad): ...
def test_requests_list(home): ...
```

- [ ] **Step 2:** Run the two files; expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run them with `tests/test_schema.py tests/test_skill.py`; expected: PASS.
- [ ] **Step 5:** Commit `feat(serve): waiting requests, outcomes and settings; pace requests list`.

### Task 6: The worker

**Files:**
- Create: `pace/serve/jobs.py`
- Test: `tests/test_serve_jobs.py`

**Interfaces:**
- Consumes: `pending.load`, `pending.settle`.
- Produces:
  - `run_pace(argv: list[str], stdin: str | None, timeout: float) -> dict`: the command's envelope; a timeout, a crash or non-JSON output becomes `{"ok": False, "error": {"code": "internal", "message", "hint": None}}`
  - `class Worker(run=run_pace, clock=time.time)` with `start()`, `stop()`, `ask_press()`, `ask_refresh(if_older_than_s: int | None = None) -> bool`, `status() -> dict`, and `step() -> bool` (runs one job, False when nothing is due; the thread loops over it, tests call it directly)
  - `status()`: `{"running": "sync" | "apply" | "export" | None, "last_refresh": iso | None, "errors": [{"step", "code", "message", "hint"}]}`

Rules:
- `run_pace` runs `[sys.executable, "-P", "-m", "pace", *argv]` (`-P`: a folder named `pace` in the athlete folder must not be imported) in the server's working directory with its environment minus `EMAIL` and `PASSWORD`, stdin from the text or `/dev/null`, in its own session; a timeout or `stop()` ends the whole process group. Resolving from the same directory and environment is how the subprocess gets the server's data directory and token store, and it keeps the folder in the login hint.
- Three flags, `sync`, `apply`, `export`, served in the order apply, sync, export. A flag is cleared before its job starts, so an ask during the job gives exactly one more run.
- `ask_refresh` sets all three (`apply` only when something waits) and stamps the attempt. With `if_older_than_s` it does nothing, returning False, when the last attempt is more recent than that.
- `ask_press` sets `apply`. An apply with at least one `applied` sets `export`.
- `apply` passes the waiting requests as a JSON list on stdin to `requests apply -`; sync is `sync run`; export is `export`.
- A refresh is due 3600 s after the last attempt by the wall clock, and at once when that attempt is in the future. After a restart the last attempt is the bundle file's mtime.
- When a step failed with `network`, a result of the apply is `failed` with code `network`, or the export summary has a dataset with a `network` code in its `error` or its `errors`, the next refresh is due after 600 s instead.
- Errors: the latest per step, cleared when that step succeeds. An `internal` error with "busy" in the message is not reported, and its flag is set again at the next refresh. From a successful sync, each source with status `auth_required`, `not_logged_in` or `error` is one error with the source's `message` and `hint`; `in_use` is not. From the export summary, each stale dataset whose `reason` is `error` is one error, named by its id.
- An exception inside a job is reported as an `internal` error; the thread never ends because of one.

- [ ] **Step 1: Write the failing tests** (fake `run` that records argv and returns canned envelopes, and a settable clock)

```python
def test_refresh_order_with_waiting_request(w): ...      # ["requests apply -", "sync run", "export"]
def test_refresh_without_waiting_skips_apply(w): ...
def test_press_goes_before_queued_export(w): ...
def test_press_refused_does_not_export(w): ...
def test_asks_during_a_job_merge_into_one_run(w): ...
def test_open_within_15_minutes_of_a_failed_attempt_does_nothing(w): ...
def test_due_by_wall_clock_after_sleep(w): ...           # clock += 5 h, step() starts a refresh
def test_clock_moved_back_is_due(w): ...
def test_network_failure_retries_after_10_minutes(w): ...  # not due at 599 s, due at 600 s
def test_press_failed_on_the_network_retries_after_10_minutes(w): ...  # apply is ok, its result is failed/network
def test_foreach_network_error_retries_after_10_minutes(w): ...
def test_expired_login_keeps_requests_and_reports_the_hint(w): ...
def test_busy_is_not_reported(w): ...
def test_source_login_needed_is_reported(w): ...
def test_job_exception_does_not_end_the_worker(w): ...
def test_run_pace_timeout_kills_the_group(tmp_path): ... # child that starts a sleeping grandchild: both gone
def test_run_pace_ignores_a_pace_folder_in_cwd(tmp_path): ...  # tmp_path/pace/__init__.py raises: `schema` is ok
```

- [ ] **Step 2:** Run `.venv/bin/python -m pytest -q tests/test_serve_jobs.py`; expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run it; expected: PASS in under 10 s.
- [ ] **Step 5:** Commit `feat(serve): the worker that syncs, applies and exports`.

### Task 7: The server and the command

**Files:**
- Create: `pace/serve/http.py`, `pace/commands/serve.py`, `pace/serve/web/index.html` (a placeholder until Task 8)
- Modify: `pace/cli.py`, `pace/commands/schema.py`, `pace/diary.py:115` (`dashboard.url`), `pace/skills/pace/reference.md`, `docs/CONTRACT.md`
- Test: `tests/test_serve_http.py`, `tests/test_diary.py`, `tests/test_schema.py`

**Interfaces:**
- Consumes: `pending.*`, `Worker`.
- Produces: `http.refusal(method: str, headers, users: frozenset[str]) -> str | None` (why a request is refused); `http.make_server(port: int, worker, users: frozenset[str]) -> ThreadingHTTPServer`; `pace serve [--port 8788] [--user LOGIN]...`.

Access (`refusal`), all answered 403 with a short plain text:
- `Host`, without its port, is `localhost`, `127.0.0.1` or matches `[a-z0-9-]+(\.[a-z0-9-]+)*\.ts\.net` with `fullmatch`, ignoring case.
- A request is direct when `Host` is local and it has no header starting with `X-Forwarded-` or `Tailscale-`. Any other needs a non-empty `Tailscale-User-Login`, in `users` when `users` is not empty.
- A `POST` needs `Content-Type: application/json` and an `Origin` whose host and port equal `Host`.

Routes:
- `GET /`, and the files of `web/` by an explicit table of names; anything else 404.
- `GET /api/state`: `{"settings", "waiting", "outcomes", "bundle": etag | null, "storage_error": str | null, **worker.status()}`. A damaged pending file or diary gives `storage_error` with empty lists or default settings, not a 500.
- `GET /api/bundle`: the file with an `ETag` from its mtime and size; 304 on a match; 404 when there is none; gzipped when the browser accepts it (about 300 KB becomes 20).
- `POST /api/requests`: a JSON list -> `{"results": pending.add(...)}`, then `ask_press()` when any is `waiting`.
- `POST /api/settings`: -> `{"settings": ...}`.
- `POST /api/refresh`: `{}` or `{"if_older_than_s": int}` -> `{"started": bool}`.
- Errors: 413 over 64 KB (or a missing or invalid `Content-Length`: 400), 400 for bad JSON or `bad_args`, 503 for any other `PaceError` so that the phone tries again.
- Every answer: `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store` for `/api/` and `no-cache` for the rest, and
  `Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self'; connect-src 'self'; manifest-src 'self'; worker-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`.
- A refused `POST` whose body was not read closes the connection.
- A 30 s socket timeout per connection.

Command:
- `pace serve` logs to stderr and prints nothing on stdout; a port in use or a bad option is the usual error envelope. SIGTERM and Ctrl-C stop the worker and exit 0.
- In `pace schema`: `exportable: false`, and help that says the athlete runs it, never the coach.
- `dashboard.url` accepts `https://claude.ai/...` or `https://<name>.<tailnet>.ts.net[:port][/...]`; the message names both.

- [ ] **Step 1: Write the failing tests** (a server on port 0 with a fake worker; raw `http.client` requests so that headers can be forged)

```python
@pytest.mark.parametrize("headers, ok", [
    ({"Host": "localhost:8788"}, True),
    ({"Host": "evil.example"}, False),
    ({"Host": "box.example-tailnet.ts.net"}, False),                                  # Funnel or tagged device
    ({"Host": "box.example-tailnet.ts.net", "Tailscale-User-Login": "a@example.com"}, True),
    ({"Host": "localhost", "X-Forwarded-For": "100.64.0.1"}, False),                  # false Host through the proxy
    ({"Host": "localhost", "X-Forwarded-For": "100.64.0.1", "Tailscale-User-Login": "a@example.com"}, True),
    ({"Host": "box.example-tailnet.ts.net.evil.example", "Tailscale-User-Login": "a@example.com"}, False),
])
def test_access(headers, ok): ...
def test_user_option_limits_logins(): ...
def test_post_needs_same_origin_and_json(server): ...    # other origin, no origin, other port, text/plain: 403
def test_press_is_saved_before_the_answer(server): ...   # pending.load() holds it, worker asked once
def test_too_large_and_bad_json(server): ...             # 413 and 400, nothing saved
def test_busy_store_is_503(server, monkeypatch): ...
def test_state_with_a_damaged_pending_file(server): ...  # 200, storage_error set, settings present
def test_bundle_etag(server): ...
def test_no_path_escapes(server): ...                    # /../diary.json, /%2e%2e/diary.json, /web/x: 404
def test_listens_on_localhost_only(server): assert server.server_address[0] == "127.0.0.1"
def test_dashboard_url(): ...                            # ts.net with port ok; http://, x.ts.net.evil.example refused
```

- [ ] **Step 2:** Run the three files; expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run them with `tests/test_skill.py tests/test_cli.py`; expected: PASS.
- [ ] **Step 5:** Commit `feat(serve): pace serve`.

### Task 8: The page

**Files:**
- Create: `pace/serve/web/index.html`, `page.js`, `page.css`, `theme.css`, `dash.js`, `views.js`, `d3.min.js`, `LICENSE-d3`, `tests/page_check.py`
- Modify: `pace/serve/http.py` (the file table)

**Interfaces:**
- Consumes: `/api/state`, `/api/bundle`, the bundle's `layout`.
- Produces, on `window.dash`:
  - as the page uses today: `data(id) -> {status: "loading" | "ok" | "missing" | "error", data}`, `calc(id, {inputs, fn})`, `draw(name, fn?)`, `onData(fn)`, `params()`, `setParams(obj)` (kept in `localStorage`), `colors`
  - new: `send(requests) -> Promise`, `saveSettings(change) -> Promise`, `refresh()`, `state()`
  - built-in datasets: `settings_current`, `settings_pending`, `requests_pending` (each row with `state`: `phone`, `computer` or `applied`), `requests_refused`

Source of the page: `files/index.html` of the athlete's current artifact (the session that wrote this plan saved it as `page.html` in its scratchpad; read it again from the artifact when that is gone). Do not put its link in the repo.

Port:
- Inline scripts move to `page.js`, in the same order, and styles to `page.css`; `style=` attributes stay. The `dash.loader` calls go: `dash.data("<id>")` reads `bundle.datasets["<id>"].rows` by itself. The two `claude.use('db')` uses become `dash.send` and `dash.saveSettings`.
- `theme.css` defines every `--cds-*`, `--color-*` and `--font-*` variable the page uses, light and dark by `prefers-color-scheme`, with system fonts. Load the `dataviz` skill for the two series colors and check them with its validator in both modes.
- d3 is version 7.9.0 from the npm package `d3` (`dist/d3.min.js` and `LICENSE`); note its SHA-256 in the commit message.
- `requests_pending` includes an applied outcome until its section is newer than the outcome's `time`: `activity_effort` for `effort.set`, `shoe_activities` for `shoe.set`, `weight` for `weight.add`; a section that is stale, or has an error for that activity's parent, is not newer. The page already draws pending values on top of the bundle, so an applied press never looks undone.
- The bundle is fetched again when the state's `bundle` changes. State is polled every 3 s while something waits or runs, else every 60 s, and only while the page is visible.
- On open, and when the page comes back to the front: `POST /api/refresh {"if_older_than_s": 900}`.

Layout (`views.js`): wrap the page's parts in one element per built-in name (`week` holds the lede cards; `predictions` leaves `health`; the metric and sport buttons stay at the top), then order and hide them by `layout`. `line`, `bar` and `table` items are drawn with d3, dates on `x` when they look like `YYYY-MM-DD`, and all text set with `textContent`. A part whose datasets are all missing is hidden; an unknown name is skipped.

Copy on the page:
- Buttons: `Save to Garmin`; settings: `Save`.
- Header: `Data as of 14:05` (with the day when it is not today), the oldest `generated` among the sections, never the bundle's own `Generated`; a refresh button, `Refreshing...` while a job runs.
- Press states: `Waiting on this phone: ...`, `Waiting on the computer: ...`, `Saved to Garmin, page updating: ...`, `Not saved: <what> (<reason>)`.
- Errors: `<message>`, then the command inside the hint when there is one; a stale section shows `Data from <day> <time>`.
- The notes that speak of coach sessions are reworded to say that the computer refreshes every hour and writes changes to Garmin.

- [ ] **Step 1:** Write `tests/page_check.py`: it starts `make_server` on port 0 with a fake worker, a temporary `PACE_HOME` and a made-up bundle, and drives headless Chrome; run with `uvx --no-config --with playwright python tests/page_check.py --python .venv/bin/python` (the server runs as a subprocess of that interpreter). Checks, run in parallel pages so that the whole script ends within a minute:
  - every `data-draw` element is filled, there is no console error, no CSP violation and no request to another host, light and dark, at 390 px and 1200 px without sideways scrolling
  - an RPE press reaches `requests-pending.json`; after a settled outcome with an old bundle the card still shows the new RPE; after a newer bundle the waiting line is gone
  - a refused press shows its reason
  - a recipe layout hides, reorders and adds one view of each kind; a title with `<img onerror>` shows as text
  - an expired login shows its command
  - a bundle generated now with one section from yesterday: the header shows yesterday's time
- [ ] **Step 2:** Run it; expected: FAIL on the placeholder page.
- [ ] **Step 3:** Port the page and write the scripts.
- [ ] **Step 4:** Run it; expected: `all checks passed`. Look at its four screenshots next to the current page and fix what differs without a reason.
- [ ] **Step 5:** Commit `feat(serve): the dashboard page`.

### Task 9: On the phone

**Files:**
- Create: `pace/serve/web/outbox.js`, `sw.js`, `manifest.json`, `icon-192.png`, `icon-512.png`
- Modify: `pace/serve/web/dash.js`, `index.html`, `pace/serve/http.py` (serves `sw.js` with the version filled in, worked out per request)
- Test: `tests/page_check.py`, `tests/test_serve_http.py`

**Interfaces:**
- Produces, in `outbox.js` (used by the page and, through `importScripts`, by the worker): `outbox.add(kind, body) -> Promise<id>` with kind `request` or `settings`, `outbox.all()`, `outbox.discard(id)`, `outbox.flush(timeoutMs) -> Promise<boolean>` (true when nothing is left).

Rules:
- A press is written to IndexedDB with an id from `crypto.randomUUID()` and the press time before anything is sent. `flush` sends settings and requests oldest first, at most 20 requests in one `POST` (a full outbox must not pass 64 KB), and removes an item only when the server answered for its id: any status in `results`, or a 200 for settings. On a 400 the item leaves the outbox and shows as `Not saved` with the server's message. A network failure, a timeout, 403, 413 or 5xx keeps it.
- `flush` runs on open, on `visibilitychange` to visible, on `online`, right after a press, and on the `sync` event with tag `outbox`. In the worker it rejects when something is left, so that Chrome tries again (3 tries in all, about 20 minutes); after that the item waits for the next open. No periodic sync.
- The page registers the `sync` tag right after the IndexedDB write and before sending, so locking the phone in that moment loses nothing. Timeouts: 10 s in the page, 20 s in the worker.
- The page keeps the last state and bundle in Cache Storage and draws them at once on open, then asks the computer with a 3 s timeout. Without an answer the header shows `Offline, data as of ...` and how many changes wait, each with its time and a `Discard` button.
- The worker keeps the page's own files in a cache named by a hash of all files in `web/`, answers them from there, and never touches `/api/`. A new version is installed, takes over and reloads an open page once, only when no form has unsaved input. IndexedDB is not versioned by it, so unsent presses survive.
- The manifest: name `Training Load`, `display: standalone`, `start_url: "/"`, both icons.

- [ ] **Step 1: Add the failing checks** to `tests/page_check.py`:
  - server stopped after a first visit: the page opens, shows the data and `Offline`; a press shows `Waiting on this phone`; server back and the page brought to the front: the press is in `requests-pending.json` once
  - page closed with a press waiting, `sync` event dispatched through the DevTools protocol (`ServiceWorker.dispatchSyncEvent`): the press arrives
  - the server saves a press but drops the connection before answering: after the resend it is there once
  - the same press sent by page and worker together: there once
  - `web/` changed while a press waits: the new page loads and the press is still there
  - discard removes the press for good

  and to `tests/test_serve_http.py`: `sw.js` changes when any file in `web/` changes, and is served with `Cache-Control: no-cache`.
- [ ] **Step 2:** Run both; expected: the new checks FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run both; expected: PASS, the browser check within a minute.
- [ ] **Step 5:** Commit `feat(serve): the page on the phone, offline and background send`.

### Task 10: Docs and skills

**Files:**
- Modify: `README.md`, `docs/CONTRACT.md`, `pace/skills/pace/SKILL.md`, `pace/skills/pace/dashboard.md`, `pace/skills/dash/SKILL.md`
- Test: `tests/test_skill.py`

Content, from the spec's "Choosing the page" and "Server":
- README: setup in order (`pace serve` by hand, a systemd user unit in full with `WorkingDirectory=` the athlete folder and `ExecStart=%h/.local/bin/pace serve`, lingering, `tailscale serve --bg --https=8443 8788`, `Add to Home screen`), `--user` for a shared tailnet, how to stop it, that it runs only while the computer (and WSL) does, that the unit needs a restart after `pace` is updated, and the switch from the claude.ai page with its four checks before the old one is deleted.
- CONTRACT: `pace serve` as the exception to one envelope per call, routes, access rules, `requests list`, the waiting file.
- `dashboard.md`: a first section `## Which page`, with the spec's table. For a `ts.net` address: Refresh is `pace export` alone (on "busy", once more after a minute), Settings and Requests are the server's job, and Add a view, Change a view edit the recipe's `layout`. The artifact procedures apply to `https://claude.ai/` only.
- `SKILL.md`: at session start with a `ts.net` address, `pace requests list` instead of the store documents; waiting presses count in the run review; a refused one is told once, tracked by its time against `checkin.last`. The coach never starts `pace serve`.
- `/dash`: with a `ts.net` address, step 1 is followed by `pace export` only, and the reply says that the server does this by itself.

- [ ] **Step 1: Write the failing tests** in `tests/test_skill.py`: `dashboard.md` has `## Which page` naming both address kinds; `/dash` names the `ts.net` branch and allows `Bash(pace export *)`; `SKILL.md` names `pace requests list` in Session start; `pace serve` is in the reference and in "never" wording in `SKILL.md`.
- [ ] **Step 2:** Run it; expected: FAIL.
- [ ] **Step 3:** Write the docs; run human-facing text through the `humanizer:humanizer` skill.
- [ ] **Step 4:** Run `tests/test_skill.py`, then the full suite in parallel parts; expected: PASS.
- [ ] **Step 5:** Commit `docs: serve the dashboard over Tailscale`.

### Task 11: Real check and switch (with the athlete, after the merge)

Not for a subagent: it uses the real Garmin account, changes this computer's services and ends with a deletion.

- [ ] Run `pace init ~/training` to refresh the skill copies; move `activities` before `shoes` in the athlete's own recipe and run `pace export --check`.
- [ ] Set up the unit and `tailscale serve --bg --https=8443 8788`. The root address stays with the page already there.
- [ ] Through the real proxy: a normal request is 200; the same with `Host: localhost` is 200 only because the login header is there; `Host: evil.example` is 403.
- [ ] Watch two hourly refreshes: `calls` in the export summary, and `expires_at` of the stored token in the future.
- [ ] The athlete checks on the phone: a press reaches Garmin; a press made offline arrives later; the page opens with the server stopped; an hourly refresh ran by itself.
- [ ] Then, and only then: `/dash` a last time, `pace diary set dashboard.url <address>`, and delete the old artifact (approved on condition that the switch works).

## Execution notes

Tasks 1 to 10 were built and reviewed one by one, then the whole branch was reviewed and one round of fixes made.
Where this plan and `docs/CONTRACT.md` differ, the contract describes the code.

Decided during the build:

- `requests apply`: a failure counts as an attempt only 6 hours after the last counted one, and the 7 days until a request is given up start again after 48 hours without a failure.
  With the server's quick retries the old rules dropped a press after 20 minutes of a Garmin outage, or after two tries when the computer had been off for a week.
- After a network failure the next refresh comes after 10 minutes, then 20, 40 and 60, and after 10 again once a refresh went well.
- All four users of the `get_activity` cache key share the short lifetime of recent activities, not only the two this plan names.
- A section with failed days keeps its earlier time, as one with failed children does.
- The page sends at most 50 presses at once, and drops a press only on its own result: 400, 403, 404, 413 and 503 keep it.
- A settings change made offline wins over a newer one of the coach, as the design says.
- A new version of the page never reloads over unsaved input.
  When Chrome holds it back, the page asks 5 times, reloads once, and else takes it at a later open.
- `sw.js` is 503 while page files are missing or unknown to the running server, so a phone never takes half an update.
- A `ts.net` name on the server's own port is refused, because only a forged DNS answer leads there.
- A refused press is tracked by `checkin.last`, so the coach may tell it twice.

Known and left:

- A coach's read of an activity that overlaps the server's write can put the old value back into the cache for some minutes.
- A `pace` process that hangs with a lock stops the refresh without a message; "Data as of" stays right.
- An activity that arrives with an older start than the newest one shows its shoe up to 6 hours late.
- A forged DNS answer is not caught with `pace serve --port 80`.
- Without `activity_effort` in a custom recipe, an applied RPE goes back to "Not set" on the page.
- `parse_layout` messages do not name the wrong key, and a title of spaces is accepted.

To check on the real phone and tailnet: the access rules behind Tailscale Serve, the background send of Chrome with the page closed, the wake from sleep under WSL, the Garmin calls of a day with the server running, and whether the default shoe is linked when a new activity first shows.
