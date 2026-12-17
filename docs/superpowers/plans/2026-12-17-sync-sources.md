# Sync Sources Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `pace sync` fetches rides from other apps (MyWhoosh built in) and uploads them to Garmin Connect, from the CLI, from `/dash` and at the coach's session start.

**Architecture:** A new package `pace/sync/`: `source.py` (the source interface and its login dir), `state.py` (`sources.json`, `ledger.json`, the run lock), `registry.py` (built-in sources plus the `pace.sources` entry point), `match.py` (the pure same-ride rule), `run.py` (list, match, then upload newest first inside one `pace.ratelimit.budget`) and `mywhoosh.py` (the built-in source).
`pace/commands/sync.py` is the command group; the schema, the two skills, the README and `docs/PLUGINS.md` follow.

**Tech Stack:** Python 3.14, typer, requests, garminconnect 0.2.38 (`upload_activity`, `set_activity_name`, `get_activities_by_date`), pytest.

**Spec:** `docs/superpowers/specs/2026-12-16-sync-sources-design.md`

## Global Constraints

- Every command prints one JSON envelope, except `pace sync login`, which is human-only plain text like `pace auth login`; the agent never runs `pace sync login`.
- A password, token or signed download URL never reaches stdout, stderr, `--verbose` logs, an exception message or the envelope.
- Login dirs `$PACE_HOME/sync/<source>/` are created 0700 with a `.gitignore` holding `*`; every JSON file under `$PACE_HOME/sync/` is written with `pace.store.save_json` (atomic, 0600).
- Files go to Garmin as the source made them (only gunzipped): no FIT edits, no device spoofing.
- No code copied from marcelorodrigo/mywhoosh-to-garmin (GPLv3).
- No new dependencies (`requests` is one already).
- Tests and docs use synthetic ids only (Garmin ids like `1000000001`, source ids like `"r1"`); tests never reach MyWhoosh or Garmin.
- Markdown is ASCII with one sentence per line; `pace/skills/pace/SKILL.md` stays at most 250 lines (234 now) and `pace/skills/dash/SKILL.md` at most 70 (60 now).
- Values from the spec: `since` default 14 days back; automatic lookback 30 days; 3 attempts; budget 30 Garmin calls and 240 s; coach `--max-seconds 60`; `/dash` 5-minute timeout; MyWhoosh timeouts 30 s (API) and 60 s (file); a token is used as is when valid for more than 1 h and renewed within 2 days of expiry; page `limit: 20`; User-Agent `pace`.
- Tests: `.venv/bin/python -m pytest -q` (baseline 1165 passed, 10 skipped).
- Commits: conventional messages, no Claude attribution.

## Decisions this plan adds to the spec

1. `pace sync login` stays out of `pace schema`, like `pace auth login` (`ALLOWED` in `tests/test_skill.py` and `EXEMPT` in `tests/test_schema.py` require it), so the schema lists five sync commands, not six.
2. `Source.list` returns a `Listing(activities, skipped)` so the `skipped` count can reach the output; `SourceActivity` gains `ref`, the source's download handle (MyWhoosh `activityFileId`); `list` and `download` take `timeout_s`, a deadline for the whole call; `Source` gains `logout(store) -> list[str]` (spec, Source interface).
3. The window is per source (each source has its own `since`), so each source entry carries `window`; there is no top-level `window`.
4. A source entry also has `title`, `planned` (`--dry-run`), `renamed` (renames sent in step 4), `skipped` and `message` (for `error`).
5. Ledger records also keep `title`, so a later run can rename: `{status, start, title, garmin_id, rename, attempts, error, at}`.
6. `sync enable`, `sync disable` and `sync logout` are `local_write`; `enable` without `--since` keeps an existing `since`.
7. A ride starts only while at least 20 s of the budget remain, and source calls get the time left minus 10 s; a source failure with less than 10 s left counts as the budget running out.
   Worst case for a default run: a ride starting with 20 s left (220 s), a 10 s download, then garth's upload (10 s timeout, up to 3 retries) ends near 270 s, and the rename after the deadline is deferred: inside `/dash`'s 300 s.
8. Upload outcomes by code: counted refusals are `rejected` (except HTTP 409, the duplicate answer), `not_found`, `endpoint_unavailable`, `bad_args`, `internal`, a bad file and a 2xx answer listing a failure that is not a duplicate; `auth_required` ends the command; `rate_limited`, `network` without an HTTP status and `deferred` stop the run; a 5xx skips the ride and a second 5xx in a row stops the run (spec, Run steps).
9. `sources.json` is changed only through `state.update_settings` under its own file lock, so `enable` during a long run is not lost when the run records `last_run`.
10. Temp file names use the source id with every character outside `[A-Za-z0-9_-]` replaced by `_`; a non-dry run empties `tmp/` under the lock before it starts (a killed run leaves its file), and `tmp/` has its own `.gitignore` holding `*`.
11. Invalidation and `last_run` happen in a `finally`, so an `auth_required` after an upload still drops the stale activity lists.
12. Any exception from a source call that is not a `SourceError` becomes that source's `error`, with the exception's class name only (its text may hold a URL).
13. MyWhoosh reads the file in chunks up to `MAX_FILE_BYTES = 50 * 2**20`, only from an `https` URL, and `prepare_file` stops gunzipping at the same size; a row whose `rideDuration` does not parse is skipped and counted (matching needs it).

## Review Focus

1. A ride near midnight at a window edge: windows are local calendar dates and a ride belongs to the day of its local start (Task 3, `test_window_is_local_days`).
2. A MyWhoosh or S3 failure whose exception text holds the signed URL or the token: messages never carry exception text (Task 5, `test_errors_never_carry_urls_or_secrets`).
3. Garmin lookup rows with a missing or garbled `startTimeGMT` or `duration`, and a source ride of duration 0: skipped or clamped to 60 s, never a crash (Task 2, `test_bad_rows_are_skipped`, `test_zero_duration_ride_uses_a_minute`).
4. The same ride twice in one listing (MyWhoosh pages shift when a ride lands mid-listing): planned and uploaded once (Task 3, `test_duplicate_rows_count_once`).
5. Unreadable `ledger.json` or `sources.json`: an `internal` error naming the file, which is never overwritten (Task 1, `test_unreadable_state_is_internal_and_kept`).

---

### Task 1: Sync state, source interface and registry

**Files:**
- Create: `pace/sync/__init__.py` (docstring only), `pace/sync/source.py`, `pace/sync/state.py`, `pace/sync/registry.py`
- Test: `tests/test_sync_state.py`

**Interfaces:**
- Consumes: `pace.config.PACE_HOME`, `pace.config.FOLDER`, `pace.store.load_json`, `save_json`, `locked`, `pace.envelope.PaceError`, `log`.
- Produces, in `pace/sync/source.py`:
  ```python
  STATUSES = ("ok", "in_use", "auth_required", "not_logged_in", "error")
  EXTS = ("fit", "gpx", "tcx")

  @dataclass(frozen=True)
  class SourceActivity:
      source_id: str
      start: datetime          # aware, UTC
      duration_s: float
      title: str | None = None
      sport: str | None = None
      ref: str | None = None   # the source's own download handle

  @dataclass(frozen=True)
  class Listing:
      activities: list[SourceActivity]
      skipped: int = 0

  @dataclass(frozen=True)
  class SourceFile:
      data: bytes
      ext: str                 # one of EXTS

  @dataclass(frozen=True)
  class SessionInfo:
      logged_in: bool
      remembered: bool
      expires_at: datetime | None

  class SourceError(Exception):
      def __init__(self, status: str, message: str, hint: str | None = None) -> None  # attrs status, message, hint

  class LoginStore:
      def __init__(self, name: str) -> None
      path: Path                                   # property: state.sync_dir() / name
      def read(self, file: str) -> dict | None     # None when missing; unreadable raises PaceError internal
      def write(self, file: str, data: dict) -> None
      def delete(self, file: str) -> bool

  class Source(Protocol):
      name: str
      title: str
      def login(self, store: LoginStore, remember: bool) -> None: ...
      def session(self, store: LoginStore) -> SessionInfo: ...
      def list(self, store: LoginStore, start: datetime, end: datetime, timeout_s: float) -> Listing: ...
      def download(self, store: LoginStore, activity: SourceActivity, timeout_s: float) -> SourceFile: ...
      def logout(self, store: LoginStore) -> list[str]: ...   # names of the files removed

  def login_hint(name: str) -> str
  ```
- Produces, in `pace/sync/state.py`:
  ```python
  MAX_ATTEMPTS = 3
  SINCE_DAYS = 14
  LOOKBACK_DAYS = 30
  def sync_dir() -> Path                       # config.PACE_HOME / "sync", read at call time
  def tmp_dir() -> Path                        # sync_dir() / "tmp", created 0700 with a `.gitignore` holding `*`
  def load_settings() -> dict[str, dict]       # sources.json: {name: {"enabled", "since", "last_run"}}
  def update_settings(change: Callable[[dict[str, dict]], None]) -> dict[str, dict]  # read-modify-write under store.locked
  def load_ledger() -> dict[str, dict[str, dict]]   # ledger.json: {source: {source_id: record}}
  def save_ledger(data: dict[str, dict[str, dict]]) -> None
  def run_lock(timeout_s: float = 2.0) -> AbstractContextManager[None]   # store.locked(sync_dir() / "run") -> run.lock
  ```
- Produces, in `pace/sync/registry.py`:
  ```python
  ENTRY_POINT = "pace.sources"
  BUILTIN: dict[str, str] = {"mywhoosh": "pace.sync.mywhoosh:MyWhooshSource"}   # resolved lazily
  def available() -> dict[str, Source]   # built-ins first, then entry points; instances
  def is_builtin(name: str) -> bool
  ```

- [ ] **Step 1: Write the failing tests in `tests/test_sync_state.py`**

A module-level autouse fixture sets `pace.config.PACE_HOME` to `tmp_path`.

```python
def test_login_store_dir_and_files_are_private():
    s = LoginStore("demo")
    s.write("session.json", {"a": 1})
    assert stat.S_IMODE(s.path.stat().st_mode) == 0o700
    assert stat.S_IMODE((s.path / "session.json").stat().st_mode) == 0o600
    assert (s.path / ".gitignore").read_text() == "*\n"
    assert s.read("session.json") == {"a": 1} and s.read("missing.json") is None
    assert s.delete("session.json") and not s.delete("session.json")


def test_unreadable_state_is_internal_and_kept():
    sync_dir().mkdir(parents=True)
    for name, load in (("ledger.json", load_ledger), ("sources.json", load_settings)):
        (sync_dir() / name).write_text("{oops")
        with pytest.raises(PaceError) as err:
            load()
        assert err.value.code == "internal" and name.split(".")[0] in err.value.message
        assert (sync_dir() / name).read_text() == "{oops"


def test_update_settings_keeps_other_sources():
    update_settings(lambda s: s.update(a={"enabled": True, "since": "2026-12-01", "last_run": None}))
    update_settings(lambda s: s.update(b={"enabled": False, "since": "2026-12-02", "last_run": None}))
    assert set(load_settings()) == {"a", "b"}


def test_run_lock_busy():
    with run_lock():
        with pytest.raises(PaceError) as err:
            with run_lock(timeout_s=0.1):
                pass
    assert err.value.code == "internal" and "busy" in err.value.message


def test_login_hint_names_the_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "FOLDER", tmp_path / "my training")
    assert login_hint("mywhoosh") == f"cd '{tmp_path}/my training' && pace sync login mywhoosh --remember"
    monkeypatch.setattr(config, "FOLDER", None)
    assert login_hint("mywhoosh") == "pace sync login mywhoosh --remember"


def test_registry_builtin_wins_and_bad_plugins_are_skipped(monkeypatch):
    # DemoSource, OtherDemo, ExtraSource, TmpSource: minimal classes in this test module with
    # name "demo", "demo", "extra", "tmp"; FakeEP(name, obj=None, error=None).load() returns obj or raises error.
    monkeypatch.setattr(registry, "BUILTIN", {"demo": "tests.test_sync_state:DemoSource"})
    eps = [FakeEP("demo", OtherDemo), FakeEP("extra", ExtraSource), FakeEP("broken", error=ImportError("x")),
           FakeEP("tmp", TmpSource), FakeEP("misnamed", ExtraSource)]
    monkeypatch.setattr(registry, "entry_points", lambda group: eps if group == "pace.sources" else [])
    got = registry.available()
    assert list(got) == ["demo", "extra"] and isinstance(got["demo"], DemoSource)
    assert registry.is_builtin("demo") and not registry.is_builtin("extra")
```

- [ ] **Step 2: Run them to see them fail**

Run: `.venv/bin/python -m pytest tests/test_sync_state.py -q`
Expected: FAIL, `ModuleNotFoundError: No module named 'pace.sync'`.

- [ ] **Step 3: Implement the three modules**

`LoginStore.write` creates the dir with mode 0700 when missing (`os.chmod` after `mkdir`, so the umask cannot widen it) and writes `.gitignore` (`*\n`) when missing, then `save_json`.
`load_settings` and `load_ledger` use `store.load_json(path, {}, "sync sources.json")` and `"sync ledger.json"`, so the message names the file.
`login_hint` quotes the folder with `shlex.quote`, as `PaceError` does for `pace auth login`.
`registry.py` imports `entry_points` from `importlib.metadata` as a module-level name (the test patches it).
`available()` accepts a name only when it matches `^[a-z][a-z0-9_-]{0,31}$`, is not `tmp`, and equals the instance's `name`; a built-in wins a clash; every skip is logged with `pace.envelope.log` (`pace: sync source 'x' ...`), never raised.

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m pytest tests/test_sync_state.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add pace/sync tests/test_sync_state.py
git commit -m "feat(sync): source interface, sync state and source registry"
```

---

### Task 2: Same-ride matching

**Files:**
- Create: `pace/sync/match.py`
- Test: `tests/test_sync_match.py`

**Interfaces:**
- Consumes: `SourceActivity` (Task 1).
- Produces:
  ```python
  MIN_SPAN_S = 60.0
  OVERLAP = 0.5
  def garmin_span(row: dict) -> tuple[datetime, float] | None   # startTimeGMT "YYYY-MM-DD HH:MM:SS" read as UTC, duration in s
  def find_match(ride: SourceActivity, rows: list[dict]) -> dict | None
  ```

- [ ] **Step 1: Write the failing tests**

```python
def ride(start="2026-12-15T16:52:56", dur=3600.0):
    return SourceActivity("r1", datetime.fromisoformat(start).replace(tzinfo=UTC), dur)

def row(aid, start, dur):
    return {"activityId": aid, "startTimeGMT": start, "duration": dur}

def test_exact_start_matches():
    assert find_match(ride(), [row(1000000001, "2026-12-15 16:52:56", 3600)])["activityId"] == 1000000001

def test_start_minutes_off_matches():
    assert find_match(ride(), [row(1000000001, "2026-12-15 16:55:00", 3500)])

def test_watch_recording_of_the_same_session_matches():
    assert find_match(ride(), [row(1000000001, "2026-12-15 16:50:00", 3800)])

def test_adjacent_activity_does_not_match():
    # 776 s of overlap against half of the longer 3600 s
    assert find_match(ride(), [row(1000000001, "2026-12-15 17:40:00", 1800)]) is None

def test_largest_overlap_wins():
    rows = [row(1000000001, "2026-12-15 17:10:00", 3600), row(1000000002, "2026-12-15 16:53:00", 3600)]
    assert find_match(ride(), rows)["activityId"] == 1000000002

def test_bad_rows_are_skipped():
    rows = [{"activityId": 1000000001, "startTimeGMT": None, "duration": 3600},
            {"activityId": 1000000002, "startTimeGMT": "garbage", "duration": 3600},
            {"activityId": 1000000003, "startTimeGMT": "2026-12-15 16:52:56"},
            {"activityId": 1000000004, "startTimeGMT": "2026-12-15 16:52:56", "duration": "x"}]
    assert find_match(ride(), rows) is None

def test_short_recording_inside_a_ride_does_not_hide_it():
    assert find_match(ride(), [row(1000000001, "2026-12-15 17:10:00", 300)]) is None

def test_zero_duration_ride_uses_a_minute():
    assert find_match(ride(dur=0), [row(1000000001, "2026-12-15 16:53:00", 60)])
    assert find_match(ride(dur=0), [row(1000000001, "2026-12-15 16:53:20", 3600)]) is None
```

- [ ] **Step 2: Run them to see them fail**

Run: `.venv/bin/python -m pytest tests/test_sync_match.py -q`
Expected: FAIL, `ModuleNotFoundError`.

- [ ] **Step 3: Implement `garmin_span` and `find_match`**

Spans shorter than `MIN_SPAN_S` count as `MIN_SPAN_S`; a row is the same ride when the overlap is at least `OVERLAP` times the longer span; among those, the largest overlap wins.

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m pytest tests/test_sync_match.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add pace/sync/match.py tests/test_sync_match.py
git commit -m "feat(sync): same-ride rule against Garmin activities"
```

---

### Task 3: The run, up to the upload decision

Steps 1 to 3 of the spec's Run steps, the lock, the checks and the output; every new ride ends in `planned` (`--dry-run`) or, for now, in `remaining`.
Task 4 replaces that `remaining` placeholder with the uploads.

**Files:**
- Create: `pace/sync/run.py`
- Test: `tests/test_sync_run.py`

**Interfaces:**
- Consumes: Task 1 (`state`, `source`), Task 2 (`find_match`), `pace.api.safe_call`, `pace.auth.auth_status`, `pace.writes.invalidate`.
- Produces:
  ```python
  MAX_CALLS = 30
  MAX_SECONDS = 240
  RIDE_MIN_S = 20.0
  SOURCE_MARGIN_S = 10.0
  PENDING_GRACE = timedelta(days=1)

  @dataclass(frozen=True)
  class RunArgs:
      source: str | None = None
      from_: date | None = None
      to: date | None = None
      max_calls: int = MAX_CALLS
      max_seconds: float = MAX_SECONDS
      dry_run: bool = False

  async def run_sync(args: RunArgs, sources: dict[str, Source], *, now: datetime,
                     clock: Callable[[], float] = time.monotonic,
                     sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> dict[str, Any]
  ```
  `now` is aware local time (the command passes `datetime.now().astimezone()`); its tzinfo defines the local days.
  The result is `{"stopped": str | None, "sources": [entry, ...]}`, one entry per source run, in name order, each with exactly the keys `source, title, status, window {from, to}, uploaded, matched, renamed, planned, failed, remaining, skipped, hint, message`.
  Ride lists hold `{source_id, start, title}` (`start` as ISO UTC with `Z`), plus `garmin_id`, `garmin_name` and `garmin_type` (the row's `activityName` and `activityType.typeKey`) in `matched`, `garmin_id` and `rename` in `uploaded` and `renamed`, and `code, message, attempts, gave_up, new` in `failed`.
  Module-level `safe_call` and `invalidate` names, so tests patch `pace.sync.run.safe_call` and `pace.sync.run.invalidate`; the login check calls `pace.auth.auth_status()` through the module, as `pace/commands/requests_cmd.py` does, so tests can patch it.

- [ ] **Step 1: Write the failing tests**

Test scaffolding at the top of `tests/test_sync_run.py`, reused by Task 4:
- autouse fixture: `PACE_HOME` and `CACHE_DB` in `tmp_path`, `pace.auth.auth_status` returning `{"authenticated": True}`;
- `FIT = bytes(8) + b".FIT" + bytes(4)`;
- `FakeSource(name, rides, *, session=SessionInfo(True, True, None), list_error=None, download_errors={}, files={}, on_list=None)` recording `calls` as `("list", (store, start, end, timeout_s))` and `("download", (store, activity, timeout_s))` (sessions are not recorded), whose `list` calls `on_list()` when given and returns every ride it holds (the core filters), and whose `download` returns `files.get(id, SourceFile(FIT, "fit"))` or raises `download_errors[id]`;
- `seed(source, {source_id: record})` writing the ledger with `save_ledger`;
- `Fake` Garmin `safe_call` as in `tests/test_pagerequests.py` (answers per method, a value, an `ApiError` or a callable), patched on `pace.sync.run.safe_call`;
- `enable(name, since)` via `update_settings`, `ride(id, start_utc, dur=3600, title="T")`, `NOW = datetime(2026, 12, 16, 9, 0, tzinfo=ZoneInfo("Europe/Rome"))`, `go(*sources, clock=time.monotonic, sleep=no_sleep, **args)` running `run_sync(RunArgs(**args), {s.name: s for s in sources}, now=NOW, clock=clock, sleep=sleep)`, where `no_sleep` is an async no-op that records its delays.

```python
def test_no_enabled_source_makes_no_call(fake):
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")])
    assert go(src) == {"stopped": None, "sources": []}
    assert src.calls == [] and fake.calls == []

def test_window_is_local_days(fake):
    enable("a", "2026-11-01")  # older than the 30-day lookback
    src = FakeSource("a", [ride("in", "2026-11-15T23:30:00"), ride("out", "2026-11-15T22:30:00")])
    entry = go(src, dry_run=True)["sources"][0]
    assert entry["window"] == {"from": "2026-11-16", "to": "2026-12-16"}
    _, start, end, _ = src.calls[0][1]  # ("list", (store, start, end, timeout_s))
    assert start == datetime(2026, 11, 15, 23, 0, tzinfo=UTC) and end == datetime(2026, 12, 16, 23, 0, tzinfo=UTC)
    assert [r["source_id"] for r in entry["planned"]] == ["in"]

def test_explicit_from_may_precede_since(fake):
    enable("a", "2026-12-10")
    assert go(FakeSource("a", []), dry_run=True)["sources"][0]["window"]["from"] == "2026-12-10"
    entry = go(FakeSource("a", []), dry_run=True, from_=date(2026, 10, 1))["sources"][0]
    assert entry["window"]["from"] == "2026-10-01"

def test_ledger_skips_known_rides_and_given_up_unless_explicit(fake):
    # ledger: "g" on_garmin, "u" uploaded with id, "f3" failed attempts 3, "f1" failed attempts 1; "new" unknown
    entry = go(src, dry_run=True)["sources"][0]
    assert [r["source_id"] for r in entry["planned"]] == ["new", "f1"]          # newest first
    entry = go(src, dry_run=True, from_=date(2026, 12, 1), to=date(2026, 12, 16))["sources"][0]
    assert "f3" in [r["source_id"] for r in entry["planned"]]

def test_matches_go_to_the_ledger_and_are_never_renamed(fake):
    # r1 starts 2026-12-14T16:00Z, r2 2026-12-15T16:00Z; Garmin rows 1000000001 and 1000000002 overlap them
    data = go(src)
    assert fake.methods() == ["get_activities_by_date"]           # no upload, no rename
    assert fake.calls[0][1] == ("2026-12-13", "2026-12-16", None)  # local dates minus and plus one day
    rec = load_ledger()["a"]["r1"]
    assert (rec["status"], rec["garmin_id"]) == ("on_garmin", 1000000001)
    assert [m["source_id"] for m in data["sources"][0]["matched"]] == ["r2", "r1"]

def test_dry_run_writes_nothing(fake):
    go(src, dry_run=True)
    assert load_ledger() == {} and load_settings()["a"]["last_run"] is None
    assert not any(c[0] == "download" for c in src.calls) and "upload_activity" not in fake.methods()

def test_pending_upload_found_later_or_failed_after_a_day(fake):
    # ledger: "p1" uploaded, garmin_id None, at NOW - 2 h, matched by a Garmin row;
    #         "p2" uploaded, garmin_id None, at NOW - 2 days, no row; "p3" same as p2 but at NOW - 2 h
    go(src)
    led = load_ledger()["a"]
    assert led["p1"]["garmin_id"] == 1000000001 and led["p1"]["rename"] in ("pending", "done")  # Task 4 sends it
    assert led["p2"]["status"] == "failed" and led["p2"]["attempts"] == 1   # uploaded by a later run, not this one
    assert led["p3"]["status"] == "uploaded" and led["p3"]["garmin_id"] is None

def test_duplicate_rows_count_once(fake):
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00"), ride("r1", "2026-12-15T16:00:00")])
    assert len(go(src, dry_run=True)["sources"][0]["planned"]) == 1

def test_source_problems_stay_in_their_entry(fake):
    # "a" list raises SourceError("auth_required", "expired", "HINT"); "b" has one new ride; "c" is not logged in
    data = go(bad, good, out, dry_run=True)
    a, b, c = data["sources"]
    assert (a["status"], a["hint"]) == ("auth_required", "HINT")
    assert b["status"] == "ok" and len(b["planned"]) == 1
    assert c["status"] == "not_logged_in" and c["hint"] == login_hint("c") and out.calls == []

def test_in_use_and_unexpected_source_errors(fake):
    # "a" list raises SourceError("in_use", "riding"); "b" list raises KeyError("https://x?X-Amz-Signature=SECRET")
    a, b = go(busy, broken)["sources"]
    assert a["status"] == "in_use" and a["planned"] == a["remaining"] == []
    assert b["status"] == "error" and "KeyError" in b["message"] and "SECRET" not in b["message"]
    assert load_settings()["b"]["last_run"]["status"] == "error"

def test_bad_source_args(fake):
    for args in ({"source": "nope"}, {"source": "off"}):  # unknown; known but disabled
        with pytest.raises(PaceError) as err:
            go(FakeSource("off", []), **args)
        assert err.value.code == "bad_args"

def test_no_garmin_tokens_is_auth_required(fake, monkeypatch):
    monkeypatch.setattr("pace.auth.auth_status", lambda: {"authenticated": False})
    with pytest.raises(PaceError) as err:
        go(src)
    assert err.value.code == "auth_required" and src.calls == []

def test_busy_lock(fake):
    with run_lock():
        with pytest.raises(PaceError) as err:
            go(src)
    assert "busy" in err.value.message
    go(src, dry_run=True)  # dry runs take no lock

def test_garmin_lookup_failure_stops_the_run(fake):
    fake.answers["get_activities_by_date"] = ApiError("rate_limited", "429", 429)
    data = go(src)
    assert data["stopped"] == "rate_limited" and len(data["sources"][0]["remaining"]) == 2
    fake.answers["get_activities_by_date"] = ApiError("auth_required", "401", 401)
    with pytest.raises(PaceError):
        go(src)

def test_nothing_new_makes_no_garmin_call(fake):
    # every listed ride is on_garmin in the ledger
    go(src)
    assert fake.calls == []
```

- [ ] **Step 2: Run them to see them fail**

Run: `.venv/bin/python -m pytest tests/test_sync_run.py -q`
Expected: FAIL, `ModuleNotFoundError: No module named 'pace.sync.run'`.

- [ ] **Step 3: Implement `run_sync` up to the upload decision**

Order: resolve the sources to run (only `pace.auth.auth_status()` through the module) (`args.source` unknown or disabled is `bad_args`; none enabled returns at once), check `auth_status()` (`auth_required` before any source call), take `run_lock()` unless `dry_run` and then empty `tmp_dir()`, open `ratelimit.budget(args.max_calls, args.max_seconds)` and start the deadline at `clock() + args.max_seconds`.
Per source: `session()` (not logged in: `not_logged_in` with `login_hint`), then `list()` in `asyncio.to_thread` with `timeout_s = time left - SOURCE_MARGIN_S`; a `SourceError` sets `status`, `message` and `hint`, and any other exception sets `error` with `f"{title} failed: {type(exc).__name__}"` (never its text).
The window is `from_` or the later of `since` and `today - LOOKBACK_DAYS`, to `to` or today; `list` gets local midnight of `from` and of the day after `to`, both in UTC; rides outside it by local start day are dropped, and duplicate `source_id`s keep the first.
Ledger filter and the single `get_activities_by_date` lookup (bypassing the cache, local dates minus and plus one day, skipped when nothing needs it) per spec Run steps 2 and 3; an `ApiError` from the lookup raises `PaceError` for `auth_required` and otherwise sets `stopped` to its code and moves every candidate to `remaining`.
A pending upload not found after `PENDING_GRACE` becomes `failed` (attempts plus one) and is not uploaded in this run.
Without `dry_run`, save the ledger after the matching and record `last_run` (`{at, status, uploaded}`) with `update_settings` in a `finally`.

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m pytest tests/test_sync_run.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add pace/sync/run.py tests/test_sync_run.py
git commit -m "feat(sync): run core: window, ledger, Garmin lookup and matching"
```

---

### Task 4: Uploads, renames and the budget

Spec Run steps 4 to 6 and Renames.

**Files:**
- Modify: `pace/sync/run.py`
- Test: `tests/test_sync_run.py`

**Interfaces:**
- Consumes: Task 3 (`run_sync` and its test scaffolding), `state.tmp_dir()` for temp files, `pace.api.safe_call` methods `upload_activity(path)` and `set_activity_name(activity_id, title)`.
- Produces:
  ```python
  INVALIDATE = ("get_activities_by_date:", "activities:", "get_last_activity")
  REFUSALS = ("rejected", "not_found", "endpoint_unavailable", "bad_args")
  class BadFile(Exception): ...
  def prepare_file(f: SourceFile) -> bytes            # gunzip on b"\x1f\x8b"; FIT needs b".FIT" at [8:12]; ext must be in EXTS
  RESOLVE_WAITS_S = (5.0, 10.0)
  MAX_FILE_BYTES = 50 * 2**20
  def parse_upload(resp: Any) -> tuple[str, int | None, str | None]
      # ("uploaded", id, None) | ("pending", None, None) | ("duplicate", id or None, None) | ("refused", None, message)
  ```
  `parse_upload` reads `resp.json()["detailedImportResult"]` of a 2xx answer (garth raises on 4xx, so a 409 reaches the run as `ApiError("rejected", ..., 409)`): an `internalId` in `successes` is `uploaded`; a `failures` entry whose messages hold "Duplicate" is `duplicate` (its `internalId` when present); any other failure is `refused` with its messages joined; no success and no failure, or a body that is not JSON, is `pending`, which is Garmin's usual answer.

- [ ] **Step 1: Write the failing tests**

Scaffolding added to `tests/test_sync_run.py`: `Resp(status_code, body)` whose `json()` returns `body` or raises it when it is an exception; the `Fake` Garmin answers `upload_activity` with `Resp(201, {"detailedImportResult": {"successes": [{"internalId": 1000000001}], "failures": []}})` and `set_activity_name` with `{}` by default; an `invalidated` fixture patches `pace.sync.run.invalidate` and collects the prefixes; `FakeSource` keeps its rides in a list attribute `rides`.

```python
def test_prepare_file():
    assert prepare_file(SourceFile(gzip.compress(FIT), "fit")) == FIT
    assert prepare_file(SourceFile(b"<gpx/>", "gpx")) == b"<gpx/>"
    for bad in (SourceFile(b"not a fit file", "fit"), SourceFile(FIT, "zip")):
        with pytest.raises(BadFile):
            prepare_file(bad)

def test_parse_upload():
    ok = {"detailedImportResult": {"successes": [{"internalId": 1000000001}], "failures": []}}
    dup = {"detailedImportResult": {"successes": [], "failures": [
        {"internalId": 1000000003, "messages": [{"code": 202, "content": "Duplicate Activity."}]}]}}
    bad = {"detailedImportResult": {"successes": [], "failures": [
        {"messages": [{"code": 400, "content": "File contains no data."}]}]}}
    assert parse_upload(Resp(201, ok)) == ("uploaded", 1000000001, None)
    assert parse_upload(Resp(202, {"detailedImportResult": {"successes": [], "failures": []}})) == ("pending", None, None)
    assert parse_upload(Resp(202, dup)) == ("duplicate", 1000000003, None)
    assert parse_upload(Resp(202, bad)) == ("refused", None, "File contains no data.")
    assert parse_upload(Resp(202, ValueError("no json"))) == ("pending", None, None)

def test_upload_then_rename_at_once(fake, invalidated):
    data = go(src)  # one new ride "r1" titled "MyWhoosh - Zone 2"; upload answers 1000000001
    assert fake.methods() == ["get_activities_by_date", "upload_activity", "set_activity_name"]
    assert fake.calls[2][1] == (1000000001, "MyWhoosh - Zone 2")
    rec = load_ledger()["a"]["r1"]
    assert (rec["status"], rec["garmin_id"], rec["rename"]) == ("uploaded", 1000000001, "done")
    assert data["sources"][0]["uploaded"][0]["rename"] == "done"
    assert [p.name for p in tmp_dir().iterdir()] == [".gitignore"]
    assert set(INVALIDATE) <= set(invalidated)

def test_newest_first_across_sources(fake):
    # "a" has rides on 12-14 and 12-16, "b" on 12-15
    go(a, b)
    assert [Path(c[1][0]).name for c in fake.calls if c[0] == "upload_activity"] == [
        "a-a16.fit", "b-b15.fit", "a-a14.fit"]

def test_temp_name_stays_in_tmp(fake):
    # a ride whose source_id is "../x/y"
    go(src)
    path = Path(next(c[1][0] for c in fake.calls if c[0] == "upload_activity"))
    assert path.parent == tmp_dir() and path.name == "a-___x_y.fit"

def test_duplicate_is_on_garmin(fake):
    fake.answers["upload_activity"] = ApiError("rejected", "Duplicate Activity", 409)
    # the second lookup finds the ride on Garmin as 1000000002
    go(src)
    rec = load_ledger()["a"]["r1"]
    assert (rec["status"], rec["garmin_id"]) == ("on_garmin", 1000000002)
    assert "set_activity_name" not in fake.methods()

def test_pending_upload_resolved_in_the_same_run(fake):
    fake.answers["upload_activity"] = Resp(202, {"detailedImportResult": {"successes": [], "failures": []}})
    # get_activities_by_date: [] for the first lookup and the first resolve, then the row 1000000001
    data = go(src, sleep=recorder)
    assert recorder.delays == [5.0, 10.0]
    assert fake.methods() == ["get_activities_by_date", "upload_activity", "get_activities_by_date",
                              "get_activities_by_date", "set_activity_name"]
    assert data["sources"][0]["uploaded"][0]["garmin_id"] == 1000000001
    assert load_ledger()["a"]["r1"]["rename"] == "done"

def test_pending_upload_left_for_a_later_run(fake):
    fake.answers["upload_activity"] = Resp(202, {"detailedImportResult": {"successes": [], "failures": []}})
    go(src)  # Garmin never lists it in this run
    rec = load_ledger()["a"]["r1"]
    assert (rec["status"], rec["garmin_id"], rec["rename"]) == ("uploaded", None, "pending")
    assert "set_activity_name" not in fake.methods()

def test_refusals_count_then_give_up(fake):
    fake.answers["upload_activity"] = ApiError("rejected", "Garmin rejected the request (400): bad", 400)
    for attempt in (1, 2, 3):
        failed = go(src)["sources"][0]["failed"][0]
        assert (failed["attempts"], failed["new"], failed["gave_up"]) == (attempt, True, attempt == 3)
    src.calls.clear()
    failed = go(src)["sources"][0]["failed"][0]
    assert (failed["new"], failed["gave_up"]) == (False, True)
    assert not any(c[0] == "download" for c in src.calls)
    go(src, from_=date(2026, 12, 1), to=date(2026, 12, 16))  # an explicit range tries again
    assert load_ledger()["a"]["r1"]["attempts"] == 4

def test_bad_file_is_a_refusal(fake):
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")], files={"r1": SourceFile(b"junk", "fit")})
    assert go(src)["sources"][0]["failed"][0]["code"] == "bad_file"
    assert "upload_activity" not in fake.methods()

def test_source_failure_stops_only_that_source(fake):
    # "a" download of its newest ride raises SourceError("error", "MyWhoosh did not answer"); "b" has one ride
    a, b = go(src_a, src_b)["sources"]
    assert a["status"] == "error" and a["message"] == "MyWhoosh did not answer"
    assert len(a["remaining"]) == 2 and a["failed"] == []
    assert len(b["uploaded"]) == 1

@pytest.mark.parametrize("err,stopped", [(ApiError("rate_limited", "429", 429), "rate_limited"),
                                         (ApiError("network", "Connection issue: x"), "network"),
                                         (ApiError("deferred", "Not sent: time budget spent"), "budget")])
def test_garmin_trouble_stops_the_run(fake, err, stopped):
    fake.answers["upload_activity"] = err
    data = go(src)  # two new rides
    assert data["stopped"] == stopped and len(data["sources"][0]["remaining"]) == 2
    assert all(r["status"] != "failed" for r in load_ledger().get("a", {}).values())

def test_one_server_error_skips_the_ride_two_stop_the_run(fake):
    # three new rides r3 (newest), r2, r1; upload answers: 503 for r3, id for r2, then 503 for r1
    data = go(src)
    assert data["stopped"] is None and [r["source_id"] for r in data["sources"][0]["remaining"]] == ["r3", "r1"]
    # next run, every upload answers 503: r3 is skipped, then r1 fails too and stops the run
    data = go(src)
    assert data["stopped"] == "network" and "r1" in [r["source_id"] for r in data["sources"][0]["remaining"]]

def test_internal_upload_error_is_counted(fake):
    fake.answers["upload_activity"] = ApiError("internal", "Unexpected error: bad format")
    data = go(src)  # two new rides: both are tried and counted
    assert data["stopped"] is None and [f["attempts"] for f in data["sources"][0]["failed"]] == [1, 1]

def test_source_failure_near_the_deadline_is_the_budget(fake):
    t = [0.0]
    # the download of the only ride sets t to 235.0 and raises SourceError("error", "MyWhoosh did not answer")
    data = go(src, clock=lambda: t[0])
    assert data["stopped"] == "budget" and data["sources"][0]["status"] == "ok"

def test_too_little_time_starts_no_ride(fake):
    t = [0.0]
    src = FakeSource("a", [ride("r1", "2026-12-15T16:00:00")], on_list=lambda: t.__setitem__(0, 225.0))
    data = go(src, clock=lambda: t[0])  # 15 s of 240 left once the list is back
    assert data["stopped"] == "budget" and not any(c[0] == "download" for c in src.calls)
    assert len(data["sources"][0]["remaining"]) == 1

def test_source_gets_the_time_left(fake):
    go(src, max_seconds=60)
    assert all(c[1][-1] <= 50 for c in src.calls)  # timeout_s is the last argument of list and download

def test_rename_outcomes(fake):
    fake.answers["set_activity_name"] = ApiError("rejected", "bad title", 400)
    go(src)  # one new ride r1
    assert load_ledger()["a"]["r1"]["rename"] == "refused"
    # a new ride r2 whose rename is deferred: pending, and the run stops
    src.rides.append(ride("r2", "2026-12-16T07:00:00"))
    fake.answers["set_activity_name"] = ApiError("deferred", "Not sent: time budget spent")
    assert go(src)["stopped"] == "budget" and load_ledger()["a"]["r2"]["rename"] == "pending"
    # the next run has nothing to look up or upload: it only sends the pending rename
    fake.answers["set_activity_name"] = {}
    fake.calls.clear()
    data = go(src)
    assert fake.methods() == ["set_activity_name"]
    assert load_ledger()["a"]["r2"]["rename"] == "done" and data["sources"][0]["renamed"][0]["source_id"] == "r2"
    assert load_ledger()["a"]["r1"]["rename"] == "refused"   # never retried

def test_found_pending_upload_is_renamed_in_the_same_run(fake):
    # ledger: "p1" uploaded, garmin_id None, at NOW - 2 h; the lookup finds it as 1000000001
    go(src)
    assert fake.methods() == ["get_activities_by_date", "set_activity_name"]
    assert load_ledger()["a"]["p1"]["rename"] == "done"

def test_rename_server_error_keeps_going(fake):
    fake.answers["set_activity_name"] = ApiError("network", "Server error (503)", 503)
    data = go(src)  # two new rides
    assert data["stopped"] is None and len(data["sources"][0]["uploaded"]) == 2
    assert {r["rename"] for r in load_ledger()["a"].values()} == {"pending"}

def test_auth_required_mid_run_keeps_earlier_rides(fake, invalidated):
    # r2 (newer) uploads as 1000000001, then r1's upload answers ApiError("auth_required", "401", 401)
    with pytest.raises(PaceError) as err:
        go(src)
    assert err.value.code == "auth_required" and load_ledger()["a"]["r2"]["status"] == "uploaded"
    assert set(INVALIDATE) <= set(invalidated) and load_settings()["a"]["last_run"] is not None

def test_tmp_is_emptied_before_a_run(fake):
    tmp_dir().mkdir(parents=True, exist_ok=True)
    (tmp_dir() / "a-old.fit").write_bytes(FIT)
    go(src)
    assert [p.name for p in tmp_dir().iterdir()] == [".gitignore"]

def test_last_run_recorded(fake):
    go(src)
    assert load_settings()["a"]["last_run"] == {"at": NOW.isoformat(), "status": "ok", "uploaded": 1}
```

- [ ] **Step 2: Run them to see them fail**

Run: `.venv/bin/python -m pytest tests/test_sync_run.py -q`
Expected: the Task 4 tests FAIL (`ImportError` on `prepare_file`), the Task 3 tests still PASS.

- [ ] **Step 3: Implement the upload loop and the renames**

Step 4 of the spec first: every `pending` rename in the ledger of the sources in this run, one `set_activity_name` each, reported in `renamed`.
Then every candidate of every source, newest first, while at least `RIDE_MIN_S` are left: `download` in a thread with `timeout_s = time left - SOURCE_MARGIN_S`, `prepare_file`, write `tmp_dir() / f"{source}-{safe_id}.{ext}"`, `safe_call("upload_activity", str(path))`, delete the file in `finally`, rename at once on `uploaded`, save the ledger.
Outcomes follow the spec's Run steps 5 and Renames, with plan decision 8 for the codes; a source failure moves that source's untried rides to `remaining` and keeps going with the others; a Garmin failure or a spent budget moves every untried ride to `remaining` and ends the loop with `stopped` (`"budget"` for `deferred` or too little time).
A rename answered `rate_limited` or `network` without an HTTP status also ends the loop, since the budget is stopped; a rename answered by a 5xx or `internal` stays `pending` and the loop goes on.
After the loop, when this run left pending uploads and the budget is not stopped: for each delay in `RESOLVE_WAITS_S`, while at least `RIDE_MIN_S` would be left after it, `await sleep(delay)`, look them up once with `get_activities_by_date` (their local dates minus and plus one day), record the ids found and rename those rides at once; stop when none is left pending.
In a `finally`, when anything was uploaded or renamed: `invalidate(INVALIDATE + tuple(f"get_activity:{id}" for each renamed id))`.

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m pytest tests/test_sync_run.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add pace/sync/run.py tests/test_sync_run.py
git commit -m "feat(sync): upload newest first within the run budget, rename at once"
```

---

### Task 5: The MyWhoosh source

**Files:**
- Create: `pace/sync/mywhoosh.py`
- Test: `tests/test_sync_mywhoosh.py`

**Interfaces:**
- Consumes: Task 1 (`Source` types, `LoginStore`, `SourceError`, `login_hint`).
- Produces:
  ```python
  LOGIN_URL = "https://services.mywhoosh.com/http-service/api/login"
  LIST_URL = "https://service14.mywhoosh.com/v2/rider/profile/activities"
  DOWNLOAD_URL = "https://service14.mywhoosh.com/v2/rider/profile/download-activity-file"
  API_TIMEOUT_S = 30.0
  FILE_TIMEOUT_S = 60.0
  FRESH = timedelta(hours=1)
  RENEW = timedelta(days=2)
  PAGE_LIMIT = 20
  MAX_PAGES = 100
  LOGIN_TRIES = 3
  MAX_FILE_BYTES = 50 * 2**20

  class MyWhooshSource:   # implements Source
      name = "mywhoosh"
      title = "MyWhoosh"
      def __init__(self, http: Any = None, ask: Callable[[str], str] = input,
                   ask_secret: Callable[[str], str] = getpass, say: Callable[[str], None] = print,
                   now: Callable[[], datetime] = lambda: datetime.now(UTC),
                   clock: Callable[[], float] = time.monotonic) -> None
  def parse_duration(text: Any) -> float | None     # "HH:MM:SS.mmm" -> seconds
  def jwt_exp(token: str) -> datetime | None        # the unverified `exp` claim
  ```
  `http` defaults to a `requests.Session` with `User-Agent: pace`; login dir files per spec, MyWhoosh source: `device.json` (`device_id`, a uuid4 made once), `session.json` (`access_token`, `whoosh_id`, `expires_at`), `credentials.json` (`email`, `password`, only with `--remember`).

- [ ] **Step 1: Write the failing tests**

`FakeHTTP` answers queued per URL (`Resp(status, body)` or an exception), records `(method, url, json, headers, timeout)`; tokens are unsigned JWTs built in the test with an `exp` claim; `NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)`.

```python
def test_login_saves_device_session_and_password():
    http = FakeHTTP({LOGIN_URL: [ok_login(exp=NOW + timedelta(days=15))]})
    said = []
    src = MyWhooshSource(http, ask=lambda _: "rider@example.com", ask_secret=lambda _: "pw-123", say=said.append, now=lambda: NOW)
    store = LoginStore("mywhoosh")
    src.login(store, remember=True)
    body = http.sent[0].json
    assert (body["Platform"], body["Action"], body["DeviceId"]) == ("Android", 1001, store.read("device.json")["device_id"])
    assert http.sent[0].headers["User-Agent"] == "pace"
    assert store.read("session.json")["expires_at"] == (NOW + timedelta(days=15)).isoformat()
    assert store.read("credentials.json") == {"email": "rider@example.com", "password": "pw-123"}
    assert not any("pw-123" in s or TOKEN in s for s in said)
    http.queue(LOGIN_URL, ok_login())
    src.login(store, remember=False)
    assert store.read("credentials.json") is None

def test_device_trust_waits_and_retries_with_the_same_device():
    http = FakeHTTP({LOGIN_URL: [trust(), ok_login()]})
    asked = []
    src.login(store, remember=False)   # ask records its prompts in `asked`
    assert any("Enter" in p for p in asked)
    assert http.sent[0].json["DeviceId"] == http.sent[1].json["DeviceId"]
    http.queue(LOGIN_URL, trust(), trust(), trust())
    with pytest.raises(SourceError) as err:
        src.login(store, remember=False)
    assert err.value.status == "auth_required"

def test_login_in_use_and_wrong_password():
    http.queue(LOGIN_URL, in_use())
    with pytest.raises(SourceError) as err:
        src.login(store, remember=False)
    assert err.value.status == "in_use" and "after the ride" in err.value.message
    http.queue(LOGIN_URL, refused("Invalid credentials"), ok_login())
    src.login(store, remember=False)   # asks for the password again, then succeeds
    http.queue(LOGIN_URL, refused("x"), refused("x"), refused("x"))
    with pytest.raises(SourceError):
        src.login(store, remember=False)

def test_session_info():
    assert src.session(store) == SessionInfo(False, False, None)
    # after a remembered login
    assert src.session(store) == SessionInfo(True, True, NOW + timedelta(days=15))

@pytest.mark.parametrize("left,remembered,login_answer,expect", [
    (timedelta(days=10), True, None, "old"),
    (timedelta(days=1), True, "ok", "new"),
    (timedelta(days=1), True, "in_use", "old"),
    (timedelta(days=1), False, None, "old"),
    (timedelta(minutes=30), True, "ok", "new"),
    (timedelta(minutes=30), True, "in_use", SourceError("in_use", "")),
    (timedelta(minutes=30), True, "trust", SourceError("auth_required", "")),
    (-timedelta(days=1), False, None, SourceError("auth_required", "")),
])
def test_token_reuse_renewal_and_expiry(left, remembered, login_answer, expect):
    # session.json holds OLD expiring at NOW + left; the list call's Bearer token shows which one was used;
    # an auth_required without a remembered password carries hint == login_hint("mywhoosh")
    ...

def test_not_logged_in():
    with pytest.raises(SourceError) as err:
        src.list(store, NOW - timedelta(days=30), NOW, 100)
    assert err.value.status == "not_logged_in" and err.value.hint == login_hint("mywhoosh")

def test_list_pages_parses_and_skips():
    # page 1: currentPage 1, totalPages 3, six rows inside the window, one without activityFileId;
    # page 2: rows older than the window start; page 3 never asked
    listing = src.list(store, NOW - timedelta(days=30), NOW, 100)
    assert len(http.sent_to(LIST_URL)) == 2
    assert http.sent_to(LIST_URL)[0].json == {"page": 1, "limit": 20, "sortDate": "DESC"}
    assert http.sent_to(LIST_URL)[0].headers["Authorization"] == f"Bearer {TOKEN}"
    first = listing.activities[0]
    assert (first.source_id, first.ref, first.duration_s) == ("101", "file-101", 3600.0)
    assert first.start == datetime(2026, 12, 15, 16, 52, 56, tzinfo=UTC) and first.title == "MyWhoosh - Zone 2"
    assert listing.skipped == 1

def test_401_logs_in_again_once():
    # remembered: 401, login ok, 200 -> works; 401, login ok, 401 -> auth_required
    # not remembered: 401 -> auth_required with the login hint, and no login call
    ...

def test_download():
    f = src.download(store, ride, 100)
    post, get = http.sent[-2], http.sent[-1]
    assert post.json == {"key": WHOOSH_ID, "fileId": "file-101"}
    assert "Authorization" not in get.headers and get.timeout == 60
    assert f == SourceFile(FIT, "fit")
    # {"data": None} -> SourceError("error") saying the file is not ready; GET 403 -> SourceError("error")

def test_errors_never_carry_urls_or_secrets():
    secret_url = "https://bucket.s3.amazonaws.com/f.fit?X-Amz-Signature=SECRET"
    # the presigned GET raises requests.ConnectionError(f"Max retries exceeded with url: {secret_url}")
    with pytest.raises(SourceError) as err:
        src.download(store, ride, 100)
    assert "SECRET" not in err.value.message and "http" not in err.value.message
    # a login POST that raises requests.Timeout mentioning the password: the message holds neither it nor the token

def test_timeouts_are_capped_by_the_time_left():
    src.list(store, start, end, 5)
    assert http.sent_to(LIST_URL)[0].timeout == 5
    src.list(store, start, end, 100)
    assert http.sent_to(LIST_URL)[-1].timeout == 30

def test_timeout_is_a_deadline_for_the_whole_call():
    # clock advances 8 s per request; download(timeout_s=12): the POST gets 12, the GET at most 4
    src.download(store, ride, 12)
    post, get = http.sent[-2], http.sent[-1]
    assert post.timeout == 12 and get.timeout <= 4
    # with the clock past the deadline before the GET: SourceError("error") and no GET sent

def test_file_limits():
    # an http:// presigned URL, and a body over MAX_FILE_BYTES read in chunks: SourceError("error"), no data kept
    ...

def test_logout_keeps_the_device():
    # after a remembered login
    assert sorted(src.logout(store)) == ["credentials.json", "session.json"]
    assert store.read("device.json") is not None and src.logout(store) == []
```

The `...` bodies above are for the implementer to complete from the comment beside them.

- [ ] **Step 2: Run them to see them fail**

Run: `.venv/bin/python -m pytest tests/test_sync_mywhoosh.py -q`
Expected: FAIL, `ModuleNotFoundError`.

- [ ] **Step 3: Implement `MyWhooshSource`**

Login answers: `Success` with `LoginType 1` saves the session; `LoginType 6` says MyWhoosh emailed a device approval, waits for Enter and tries again; `LoginType 4` raises `in_use` ("MyWhoosh reports the account in use, a ride in progress: log in again after the ride."); any other refusal says MyWhoosh's `Message` and asks for the password again; `LOGIN_TRIES` tries in all, then `auth_required`.
Token before `list` and `download`, per spec MyWhoosh source: valid more than `RENEW` (or no `expires_at`): used; between `FRESH` and `RENEW`: renewed when remembered, and any failed renewal keeps the old token; `FRESH` or less: a remembered password logs in again (`LoginType 4` gives `in_use`, anything else `auth_required`), without one it is `auth_required` with `login_hint("mywhoosh")`.
A 401 on `list` or `download` logs in again once when remembered and retries; otherwise `auth_required` with the hint.
Transport failures raise `SourceError("error", "MyWhoosh did not answer (<ExceptionClassName>).")` and HTTP failures `"MyWhoosh answered HTTP <status>."`; no message includes exception text, a URL, a token or the password.
Each call takes `deadline = clock() + timeout_s` on entry and gives every request `min(its timeout, deadline - clock())`, raising `SourceError("error", "MyWhoosh did not answer in time.")` when nothing is left; the file GET uses `stream=True` and reads chunks until `MAX_FILE_BYTES` or the deadline, and refuses a non-`https` URL.
`logout` deletes `session.json` and `credentials.json` and keeps `device.json`.
Paging stops at an empty page, at `currentPage >= totalPages`, when a page's oldest ride starts before `start`, or after `MAX_PAGES`; a row without `id`, `activityFileId`, a parseable `startDatetime` or a parseable `rideDuration` is skipped and counted; the title is `title`, else `routeName`.

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m pytest tests/test_sync_mywhoosh.py tests/test_sync_state.py -q`
Expected: PASS, and `registry.available()` now holds `mywhoosh`.

- [ ] **Step 5: Commit**

```bash
git add pace/sync/mywhoosh.py tests/test_sync_mywhoosh.py
git commit -m "feat(sync): MyWhoosh source over its private API"
```

---

### Task 6: The `pace sync` commands and the schema

**Files:**
- Create: `pace/commands/sync.py`
- Modify: `pace/cli.py` (register the `sync` group), `pace/commands/schema.py`
- Test: `tests/test_sync_cmd.py`, `tests/test_schema.py`

**Interfaces:**
- Consumes: Tasks 1, 3, 4, 5.
- Produces: `app = typer.Typer(...)` in `pace/commands/sync.py` with `sources`, `login`, `logout`, `enable`, `disable`, `run`; schema entries `sync sources`, `sync enable`, `sync disable`, `sync logout` (`local_write` for the last three) and `sync run` (`"write": True`, flags `--source --from --to --max-calls --max-seconds --dry-run`), group `sync`, and a top-level schema block `sync`: `{"dir": "$PACE_HOME/sync", "statuses": STATUSES, "max_attempts": 3, "since_days_default": 14, "lookback_days": 30, "max_calls": 30, "max_seconds": 240, "entry_point": "pace.sources", "builtin": ["mywhoosh"]}`.

- [ ] **Step 1: Write the failing tests**

`tests/test_sync_cmd.py` patches `pace.sync.registry.available` (as imported by the command module) to `{"fake": FakeSource("fake", [])}`.

```python
def test_enable_disable_sources_logout():
    doc = invoke("sync", "enable", "fake", "--since", "2026-12-01")
    assert doc["data"] == {"source": "fake", "enabled": True, "since": "2026-12-01", "logged_in": True, "hint": None}
    assert invoke("sync", "enable", "fake")["data"]["since"] == "2026-12-01"   # kept
    assert invoke("sync", "disable", "fake")["data"] == {"source": "fake", "enabled": False}
    row = invoke("sync", "sources")["data"][0]
    assert {"name", "title", "builtin", "enabled", "since", "logged_in", "remembered", "expires_at",
            "last_run", "gave_up"} <= set(row)
    LoginStore("fake").write("device.json", {"device_id": "d"})
    LoginStore("fake").write("session.json", {})
    assert invoke("sync", "logout", "fake")["data"]["removed"] == ["session.json"]
    assert LoginStore("fake").read("device.json") == {"device_id": "d"}

def test_unknown_source_is_bad_args():
    res = runner.invoke(app, ["sync", "enable", "nope"])
    assert res.exit_code == 2 and json.loads(res.stdout)["error"]["code"] == "bad_args"

def test_run_passes_its_arguments(monkeypatch):
    seen = {}
    async def fake_run(args, sources, *, now, clock=None):
        seen["args"] = args
        return {"stopped": None, "sources": []}
    monkeypatch.setattr("pace.commands.sync.run_sync", fake_run)
    invoke("sync", "run", "--from", "2026-12-10", "--to", "2026-12-01", "--max-seconds", "60", "--dry-run")
    a = seen["args"]
    assert (a.from_, a.to, a.max_seconds, a.max_calls, a.dry_run) == (date(2026, 12, 1), date(2026, 12, 10), 60, 30, True)

def test_login_is_plain_text_and_not_in_schema():
    res = runner.invoke(app, ["sync", "login", "nope"])
    assert res.exit_code == 2 and not res.stdout.startswith("{")
    names = {c["name"] for c in build_schema("sync")["commands"]}
    assert names == {"sync sources", "sync enable", "sync disable", "sync logout", "sync run"}
```

In `tests/test_schema.py`: `EXEMPT` gains `"sync login"`, and the expected write set in `test_writes_and_dsl_in_schema` gains `"sync run"`.

- [ ] **Step 2: Run them to see them fail**

Run: `.venv/bin/python -m pytest tests/test_sync_cmd.py tests/test_schema.py -q`
Expected: FAIL (no `sync` command).

- [ ] **Step 3: Implement the commands and the schema entries**

Dates go through `pace.dates.parse_date`; inverted `--from`/`--to` are swapped (schema note); `--max-calls` and `--max-seconds` take `min=1`.
`run` runs `run_sync` inside `pace.auth.noninteractive()` with `now=datetime.now().astimezone()` and `registry.available()`.
`logout` calls `source.logout(LoginStore(name))` and reports `removed`.
`login` prints the athlete folder line as `pace auth login` does, calls `source.login(LoginStore(name), remember)` and prints a `SourceError` message (and hint) to stderr with exit 1; an unknown source prints the known names to stderr with exit 2.
Schema texts: `sync run` help names the per-source entry keys, `stopped`, the budget, `--dry-run` (reads only, `planned`), and that enabling a source is the yes for its uploads; `WRITES["dry_run"]`, `["idempotency"]` (the ledger skips rides already sent or matched) and `["confirm"]` (exception: `pace sync run`, because enabling a source was the yes) each gain one clause; the `known` group set in `schema()` gains `sync`.

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m pytest -q`
Expected: PASS except `tests/test_skill.py` (`sync` not yet in `reference.md` and the Writes section), which Task 7 fixes.

- [ ] **Step 5: Commit**

```bash
git add pace/commands/sync.py pace/cli.py pace/commands/schema.py tests/test_sync_cmd.py tests/test_schema.py
git commit -m "feat(sync): pace sync commands and schema"
```

---

### Task 7: Coach skill, /dash and docs

**Files:**
- Modify: `pace/skills/pace/SKILL.md`, `pace/skills/pace/reference.md`, `pace/skills/dash/SKILL.md`, `README.md`, `docs/PLUGINS.md`, `tests/test_skill.py`

**Interfaces:**
- Consumes: the schema of Task 6.
- Produces: skill text the drift tests check; no code.

- [ ] **Step 1: Write the failing tests in `tests/test_skill.py`**

- `ALLOWED` gains `"sync login": {"--remember"}`.
- `DASH_TOOLS` gains `"Bash(pace sync run *)"` right after `"Bash(pace requests apply *)"`.
- `test_session_start_spans` also requires `pace sync run --max-seconds 60` in `## Session start`.
- New tests:

```python
def test_sync_in_the_coach_skill():
    lines = SKILL.read_text().splitlines()
    assert _line_with(lines, "pace sync run --max-seconds 60")
    assert _line_with(lines, "`not_logged_in`", "hint", "session goes on")
    assert _line_with(lines, "`remaining`", "next sync")
    assert _line_with(lines, "`gave_up`", "pace sync run --source")
    writes = " ".join(_section(SKILL.read_text(), "## Writes").split())
    assert "`pace sync run`" in writes and "enabling" in writes and "never run it" in writes

def test_every_sync_login_instruction_names_the_folder_or_hint():
    for f in sorted((ROOT / "pace" / "skills").rglob("*.md")):
        for ln in f.read_text().splitlines():
            if "sync login" in ln and "run" in ln:
                assert "<folder>" in ln or "hint" in ln, (f.name, ln)

def test_dash_syncs_first():
    lines = _body_lines(DASH.read_text())
    sync = _line_with(lines, "pace sync run")
    assert "5-minute timeout" in sync and lines.index(sync) < lines.index(_line_with(lines, "pace export"))
    flat = " ".join(" ".join(lines).split())
    for phrase in ("left for the next run", "could not be synced, ask the coach", "login needed"):
        assert phrase in flat, phrase
```

- [ ] **Step 2: Run them to see them fail**

Run: `.venv/bin/python -m pytest tests/test_skill.py -q`
Expected: FAIL on the new tests, the frontmatter test and the reference test.

- [ ] **Step 3: Write the skill and doc text**

`pace/skills/pace/SKILL.md` (at most 250 lines in all):
- Session start: the first batch becomes three calls, `pace auth status`, `pace diary show` and `pace sync run --max-seconds 60`.
- One short paragraph after the login rule, per spec Coach skill: a line per `uploaded` ride ("Synced from MyWhoosh: Zone 2 Endurance #1, 15/12", the source title and the ride title); a source in `auth_required` or `not_logged_in` gets one line asking the user to run its `hint` in their own terminal, and the session goes on; `error` one line with its `message`; `in_use` and "busy" nothing; rides in `remaining` one line saying the next sync sends them (naming `stopped` when it is a Garmin error code); each `failed` ride with `gave_up` one line with its `message` and an offer to retry with `pace sync run --source SOURCE --from DATE --to DATE`.
- Writes: `pace sync run` runs without asking, because enabling a source was the user's yes for its uploads (an accepted retry offer is the yes for that range); `pace sync enable`, `pace sync disable` and `pace sync logout` only on the user's request, saying what was done (enable when not logged in: ask the user to run the `hint`); `pace sync login` is the user's own step (`cd <folder> && pace sync login SOURCE --remember`), never run it; `pace sync sources` shows them.
Keep `SKILL.md` to about 10 new lines (16 are free): the detail of each status goes in a short "Sync" section of `reference.md`, which the paragraph points to.

`pace/skills/pace/reference.md`: one command-map row per schema sync command, (L) on enable, disable and logout, (G) on run, plus one line naming `pace sync login SOURCE --remember` as the user's own step.

`pace/skills/dash/SKILL.md` (at most 70 lines in all): `allowed-tools` gains `Bash(pace sync run *)`; step 1 gains `pace sync run` with a 5-minute timeout, in parallel with the other two; "Conflicts and errors" gains: `auth_required` from the sync gets the same Garmin login reply, a source with `auth_required` or `not_logged_in` gets "<Title> login needed: run `<hint>`", `internal` with "busy" and a source `in_use` say nothing, a source `error` is named once; the Reply gains "synced N rides from <Title>" when any were uploaded, "M left for the next run" when `remaining` is not empty (with `stopped` when it is not `budget`), and "N <Title> rides could not be synced, ask the coach" for `failed` rides with `gave_up` and `new`.

`README.md`: a "Sync from other apps" section before "## Claude Code skills": what it does; the three commands (`cd ~/training`, `pace sync login mywhoosh --remember`, `pace sync enable mywhoosh`); that the login is the user's own step and the device approval email; what `--remember` stores (the password in `.pace/sync/mywhoosh/`, readable only by the user) and that without it the login is repeated when the 15-day token expires; that rides already on Garmin are recognized; that the coach and `/dash` run it, `pace sync run --dry-run` previews, and `pace sync disable mywhoosh` stops it.

`docs/PLUGINS.md`: a "Sync sources" section: the `[project.entry-points."pace.sources"]` example, the `Source` interface of Task 1 with `timeout_s`, `Listing` and `SourceError` statuses, `LoginStore`, and the rules (synchronous methods, no output except in `login`, never a secret in a message, built-ins win a name clash, a failing plugin is skipped and logged).

Run README and PLUGINS text through the `humanizer:humanizer` skill before committing.

- [ ] **Step 4: Run the whole suite**

Run: `.venv/bin/python -m pytest -q`
Expected: PASS (baseline plus the new tests).

- [ ] **Step 5: Commit**

```bash
git add pace/skills README.md docs/PLUGINS.md tests/test_skill.py
git commit -m "docs(sync): coach and /dash run sync; README and plugin docs"
```

---

### Task 8: Live check with the athlete

Needs the user; the agent never runs `pace sync login` and never uploads before the user's yes.

**Files:**
- Modify: `pace/sync/run.py` and `tests/test_sync_run.py` only if Garmin's real upload answer differs from `parse_upload`'s cases (then add a test with a synthetic copy of the answer).

- [ ] **Step 1: Check the repo for real ids**

Run: `git diff master --stat && git diff master | grep -nE '[0-9]{9,}' | grep -vE '10000000[0-9]{2}|12345678'`
Expected: no output.

- [ ] **Step 2: The user logs in**

Ask the user to run in their own terminal: `cd ~/training && /home/matteo/projects/trainscout/.venv/bin/pace sync login mywhoosh --remember`, approving the device email MyWhoosh sends for the new device id.

- [ ] **Step 3: Enable and dry run**

Run from `~/training` with the branch's `pace` (`/home/matteo/projects/trainscout/.venv/bin/pace`): `pace sync enable mywhoosh --since 2026-12-01`, then `pace sync run --dry-run`.
Expected: the manual imports of 2026-12-09 to 2026-12-14 in `matched`, the 2026-12-15 ride (and any later one) in `planned`.
Show the user the result and wait for their yes.

- [ ] **Step 4: The real run**

Run: `pace sync run`, then `pace activity show <garmin_id>` for the uploaded ride, then `pace sync run` again.
Expected: the ride `uploaded`, with a `garmin_id` and `rename: "done"` when Garmin listed it within the resolve waits (otherwise the second run finds and renames it); its Garmin name is the MyWhoosh title; the second run uploads nothing and the ledger holds the ride.
If the upload answer had another shape, fix `parse_upload` with a synthetic test copy and commit.
Write what was seen (answer shape, timing) in the plan's execution notes, with synthetic ids only.

## Execution notes

- Tasks 1 to 7 ran subagent-driven with a task review each; a final whole-branch review led to one fix wave (give-ups raised by date, unreadable listings as `error`, a refused renewal asking for a login at once, one undownloadable ride skipped instead of blocking its source) and its re-review.
- Live check on 2026-12-17 with the athlete's accounts (branch build, athlete folder):
  - The dry run matched the five manual imports (2026-12-09 to 2026-12-14) to their Garmin virtual rides by time, planned the 2026-12-15 and 2026-12-17 rides, skipped nothing, and took 2.4 s.
  - The real run uploaded both rides, found their Garmin ids and renamed them to the MyWhoosh titles in the same run (14.6 s); Garmin lists them as virtual rides at the right local start times.
  - A second run uploaded nothing; the temp folder was empty afterwards.
  - The raw upload answer was not logged, so whether Garmin answered with an id or as pending (then resolved by the same-run lookup) is not recorded; both paths end the same.
