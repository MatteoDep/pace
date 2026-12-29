"""Checks the dashboard page of `pace serve` in a real browser. Run by hand, pytest does not collect it:

    uvx --no-config --with playwright python tests/page_check.py --python .venv/bin/python [--shots DIR]

Each check has its own server, a subprocess of --python on a free port with an empty temporary PACE_HOME and a
fake worker, so nothing reaches Garmin. The bundle is made up: synthetic ids, invented names. Needs Google Chrome,
or the Chromium of the installed Playwright. With --shots it also saves screenshots.
"""

import argparse
import asyncio
import json
import math
import os
import random
import re
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SHOES = {f"{n:032x}": name for n, name in ((1, "Road One"), (2, "Trail Two"), (3, "Old Three"))}
SHOE_A, SHOE_B, _ = SHOES
RUN, RIDE = 1001, 1002
#: Runs script if it ever reaches the page as markup.
EVIL = '<img src=x onerror="window.__xss=1">'
WAIT_S = 12
CHECK_S = 45  # for one check


# --- the server side, in the interpreter of --python ----------------------------------------

def serve(port: int) -> None:
    """Serve on `port`; each line on stdin is a JSON command, answered by a line on stdout."""
    import socket
    import threading

    from pace.serve import http, pending

    class FakeWorker:
        doc: dict[str, Any] = {"running": None, "last_refresh": None, "errors": []}
        refreshes: list[int | None] = []

        def ask_press(self) -> None:
            pass

        def ask_refresh(self, if_older_than_s: int | None = None) -> bool:
            self.refreshes.append(if_older_than_s)
            return if_older_than_s is None

        def status(self) -> dict[str, Any]:
            return self.doc

    faults: dict[str, Any] = {"next": [], "race": None, "broken": None}
    posts: list[list[str]] = []

    class Handler(http.Handler):
        """Goes wrong on request: `busy` answers 503 without saving, `drop` saves and cuts the connection, `slow`
        takes 2 s; "broken" is a path that answers 500, and "race" makes up to 0.3 s of delay and one failure in three at random."""

        cut = False

        def _read(self) -> Any:
            return http._text(500, "broken") if self._path() == faults["broken"] else super()._read()

        def _post(self, action: Any, keep: bool) -> Any:
            fault = None
            if self._path() != "/api/refresh":
                fault = faults["next"].pop(0) if faults["next"] else None
                if faults["race"]:
                    time.sleep(faults["race"].random() * 0.3)
                    fault = faults["race"].choice([None, None, None, None, "busy", "drop"])
            if fault == "slow":
                time.sleep(2)
            if fault == "busy":
                self.close_connection = True
                return http._text(503, "busy")

            def noted(worker: Any, doc: Any) -> Any:
                if self._path() != "/api/refresh":
                    posts.append([r["id"] for r in (doc if isinstance(doc, list) else [doc])])
                return action(worker, doc)

            answer = super()._post(noted, keep)
            self.cut = fault == "drop"
            return answer

        def _send(self, answer: Any) -> None:
            if self.cut:
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
            else:
                super()._send(answer)

    if os.environ.get("PAGE_CHECK_WEB"):
        http.WEB_DIR = Path(os.environ["PAGE_CHECK_WEB"])
    worker = FakeWorker()
    server = http.make_server(port, worker, frozenset())
    server.RequestHandlerClass = Handler
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    print(server.server_port, flush=True)
    for line in sys.stdin:
        name, value = json.loads(line)
        out: Any = None
        if name == "status":
            worker.doc = {**worker.doc, **value}
        elif name == "settle":
            out = pending.settle(value, datetime.now(timezone.utc))
        elif name == "pending":
            out = pending.load()
        elif name == "refreshes":
            out = worker.refreshes
        elif name == "faults":
            faults["next"] = value
        elif name == "race":
            faults["race"] = None if value is None else random.Random(value)
        elif name == "broken":
            faults["broken"] = value
        elif name == "posts":
            out = posts
        elif name == "settings":
            out = pending.settings()
        print(json.dumps(out), flush=True)


class Site:
    """One server and its data directory."""

    def __init__(self, python: str, folder: Path) -> None:
        self.python, self.folder, self.port = python, folder, 0
        self.bundle_path = folder / "home" / "dashboard" / "bundle.json"
        self.bundle_path.parent.mkdir(parents=True)
        self.web = folder / "web"  # its own copy, for a check to change
        shutil.copytree(ROOT / "pace" / "serve" / "web", self.web)
        self.proc: asyncio.subprocess.Process | None = None

    async def start(self) -> None:
        env = {**os.environ, "PACE_HOME": str(self.folder / "home"), "HOME": str(self.folder), "PYTHONPATH": str(ROOT),
               "PAGE_CHECK_WEB": str(self.web)}
        with (self.folder / "server.log").open("ab") as log:
            self.proc = await asyncio.create_subprocess_exec(
                self.python, str(Path(__file__).resolve()), "--serve", str(self.port), cwd=self.folder, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=log)
        line = await self._line()
        self.port = int(line)

    async def stop(self) -> None:
        if self.proc is not None and self.proc.returncode is None:
            self.proc.kill()
            await self.proc.wait()

    async def _line(self) -> bytes:
        line = await self.proc.stdout.readline()
        if not line:
            raise RuntimeError("the server stopped: " + (self.folder / "server.log").read_text()[-2000:])
        return line

    async def tell(self, name: str, value: Any = None) -> Any:
        self.proc.stdin.write(json.dumps([name, value]).encode() + b"\n")
        await self.proc.stdin.drain()
        return json.loads(await self._line())

    def write(self, bundle: dict[str, Any] | str) -> None:
        """Replace the bundle as `pace export` does: a new file, renamed."""
        new = self.bundle_path.with_suffix(".new")
        new.write_text(bundle if isinstance(bundle, str) else json.dumps(bundle), encoding="utf-8")
        new.replace(self.bundle_path)

    async def settle(self, status: str, reason: str | None = None) -> None:
        """Finish every waiting request, as a `pace requests apply` run does."""
        waiting = (await self.tell("pending"))["waiting"]
        await self.tell("settle", [{"id": r["id"], "status": status, "reason": reason} for r in waiting])


# --- the made-up bundle ---------------------------------------------------------------------

def stamp(hours: float = 0) -> str:
    return (datetime.now().astimezone() + timedelta(hours=hours)).isoformat(timespec="seconds")


def iso(days: int) -> str:
    return (date.today() + timedelta(days=days)).isoformat()


def _load_rows() -> list[dict[str, Any]]:
    monday, rows = -date.today().weekday(), []
    for sport, k in (("running", 1.0), ("all", 1.6)):
        for w in range(-12, 5):
            km = k * (38 + 9 * math.sin(w))
            done = km if w < 0 else km * 0.4 if w == 0 else 0
            row = {"table": "week", "week": f"w{w}", "start": iso(monday + 7 * w), "sport": sport}
            for name, value in (("actual", done), ("projected", km), ("remaining", km - done)):
                row |= {f"{name}_km": value, f"{name}_elev_m": value * 9, f"{name}_hours": value / 10}
            rows.append(row)
        for d in range(monday - 84, monday + 35):
            km = k * (38 + 9 * math.sin(d / 7))
            rows.append({"table": "day", "date": iso(d), "sport": sport, "projected": d > 0, "rolling7_km": km,
                         "rolling7_elev_m": km * 9, "rolling7_hours": km / 10})
    rows.append({"table": "next", "date": iso(1), "title": "Tempo in the park", "intensity": "moderate",
                 "duration_s": 3000, "distance_m": 9000})
    return rows


def _plan_rows() -> list[dict[str, Any]]:
    rows = []
    for d in range(-7, 35):
        sessions = [] if d % 3 == 0 else [{
            "id": f"s{d}", "title": "Easy run" if d % 3 == 1 else "Hill repeats", "sport": "running",
            "intensity": "easy" if d % 3 == 1 else "hard", "status": "done" if d < 0 else "planned",
            "target": {"duration_s": 2700, "distance_m": 8000},
            "actual": {"duration_s": 2760, "distance_m": 8100} if d < 0 else None}]
        ride = [{"activity_id": 2000 + d, "sport": "cycling", "type": "cycling", "duration_s": 3600, "distance_m": 25000}]
        rows.append({"date": iso(d), "sessions": sessions, "unplanned": ride if d < 0 and d % 3 == 0 else []})
    return rows


def _activity(i: int, name: str, kind: str, distance: float, seconds: float) -> dict[str, Any]:
    return {"id": i, "name": name, "type": kind, "start": f"{iso(RUN - i)} 07:15:00", "duration_s": seconds,
            "distance_m": distance, "avg_hr": 141, "elev_gain_m": 120, "avg_speed_mps": distance / seconds}


def make_bundle(rpe: int = 4, shoe: str = SHOE_A, **meta: dict[str, Any]) -> dict[str, Any]:
    """A bundle generated now; `meta` changes the meta of a dataset: activity_effort={"stale": True}."""
    rows = {
        "load": _load_rows(),
        "rhr": [{"date": iso(d), "rhr": 47 + (d * 7) % 5} for d in range(-60, 1)],
        "weight": [{"date": iso(d), "weight_g": 70000 + 400 * math.sin(d)} for d in range(-60, 1, 7)],
        "race_predictions": [{"date": iso(d), "t5k_s": 1320 - d, "t10k_s": 2760 - 2 * d, "half_s": 6100 - 3 * d,
                              "marathon_s": 12900 - 5 * d} for d in range(-60, 1)],
        "fitness_age": [{"date": iso(d), "fitness_age": 31.4 - d / 50, "achievable": 29.0, "age": 40}
                        for d in range(-56, 1, 7)],
        "activities": [_activity(RUN, "Morning loop", "running", 10240, 3120),
                       _activity(RIDE, "Lake ride", "cycling", 42000, 5400),
                       _activity(1003, "Forest trail", "trail_running", 14500, 5700),
                       _activity(1004, "Evening walk", "walking", 5200, 3500)],
        "shoes": [{"uuid": u, "name": n, "type": "Shoes", "status": "retired" if n == "Old Three" else "active"}
                  for u, n in SHOES.items()],
        "shoe_activities": [{"activity_id": RUN, "start": iso(0), "parent.uuid": shoe},
                            {"activity_id": 1003, "start": iso(-2), "parent.uuid": SHOE_B}],
        "activity_effort": [{"parent.id": RUN, "rpe": rpe, "feel": "normal"},
                            {"parent.id": 1003, "rpe": 7, "feel": "strong"}],
        "plan": _plan_rows(),
        "plan_blocks": [{"id": "b1", "name": "Base block", "phase": "base", "start": iso(-30), "end": iso(40)}],
    }
    sections = {name: {"rows": r, "meta": {"generated": stamp(), "stale": False, "error": None, "errors": [],
                                           **meta.get(name, {})}} for name, r in rows.items()}
    return {"meta": [{"label": "Generated", "value": stamp()}], "datasets": sections}


# --- the checks -----------------------------------------------------------------------------

class Check:
    """What a check gets: its site, `open` for pages that are watched, and `ok` to note a failure."""

    def __init__(self, name: str, browser: Any, site: Site, shots: Path | None) -> None:
        self.name, self.browser, self.site, self.shots = name, browser, site, shots
        self.failures: list[str] = []
        self.expect_errors = False  # a server that is down, or an error answer, is an error in the console too
        self.contexts: list[Any] = []

    def ok(self, good: Any, message: str) -> None:
        if not good:
            self.failures.append(message)

    def _console(self, message: Any) -> None:
        expected = ("Failed to load resource" in message.text and self.expect_errors
                    or message.text == "Service Worker registration blocked by Playwright")
        self.ok(message.type not in ("error", "warning") or expected, f"console {message.type}: {message.text}")

    async def open(self, scheme: str = "light", width: int = 390, routes: dict[str, Callable] | None = None,
                   scripts: tuple[str, ...] = ()) -> Any:
        ctx = await self.browser.new_context(color_scheme=scheme, viewport={"width": width, "height": 844},
                                             has_touch=width < 600, is_mobile=width < 600, device_scale_factor=2,
                                             # a worker would send around the routes; the page works without one too
                                             service_workers="block" if routes else "allow")
        self.contexts.append(ctx)
        ctx.set_default_timeout(WAIT_S * 1000)
        await ctx.add_init_script("window.__csp = []; addEventListener('securitypolicyviolation', "
                                  "(e) => window.__csp.push(e.violatedDirective + ' ' + e.blockedURI));")
        page = await ctx.new_page()
        origin = f"http://127.0.0.1:{self.site.port}/"
        page.on("pageerror", lambda err: self.failures.append(f"page error: {err}"))
        page.on("console", self._console)
        page.on("request", lambda r: self.ok(r.url.startswith(origin), f"request to another host: {r.url}"))
        for path, handler in (routes or {}).items():
            await page.route("**" + path, handler)
        for script in scripts:
            await page.add_init_script(script)
        await page.goto(origin)
        return page

    async def again(self, page: Any) -> Any:
        """The page in a new tab of the same phone, the old one closed."""
        new = await page.context.new_page()
        new.on("pageerror", lambda err: self.failures.append(f"page error: {err}"))
        new.on("console", self._console)
        if not page.is_closed():
            await page.close()
        await new.goto(f"http://127.0.0.1:{self.site.port}/")
        return new

    async def installed(self, page: Any) -> None:
        """Wait until the worker controls the page and the last data is stored."""
        await self.until(page, "navigator.serviceWorker.controller", "the worker controls the page")
        end = time.monotonic() + WAIT_S
        while not await page.evaluate("Promise.all(['/api/state', '/api/bundle'].map((p) => caches.match(p))).then((r) => r.every(Boolean))"):
            if time.monotonic() > end:
                self.failures.append("never happened: the last data is stored")
                return
            await asyncio.sleep(0.05)

    async def close(self) -> None:
        for ctx in self.contexts:
            for page in ctx.pages:
                if page.url == "about:blank":
                    continue
                csp, xss = await page.evaluate("[window.__csp ?? [], window.__xss ?? null]")
                self.ok(not csp and xss is None, f"policy violations {csp}, script from data: {xss}")
            await ctx.close()

    async def until(self, page: Any, js: str, what: str) -> bool:
        """Wait until the JS expression holds; `what` is the failure's text."""
        end = time.monotonic() + WAIT_S
        while True:  # not wait_for_function: the page's policy forbids its eval
            try:
                if await page.evaluate(f"!!({js})"):
                    return True
            except Exception as err:  # noqa: BLE001 -- the page reloads itself for a new version
                if "context was destroyed" not in str(err):
                    raise
            if time.monotonic() > end:
                self.failures.append(f"never happened: {what}")
                return False
            await asyncio.sleep(0.05)

    async def has(self, page: Any, selector: str, text: str) -> bool:
        js = f"(document.querySelector({json.dumps(selector)})?.innerText || '').includes({json.dumps(text)})"
        return await self.until(page, js, f"{selector} shows {text!r}")

    async def lacks(self, page: Any, selector: str, text: str) -> bool:
        js = f"!(document.querySelector({json.dumps(selector)})?.innerText || '').includes({json.dumps(text)})"
        return await self.until(page, js, f"{selector} no longer shows {text!r}")


CARD = f"#act-{RUN}"
LOADED = f"document.querySelector('{CARD}') && document.querySelector('[data-draw=chart] svg')"
SIDEWAYS = "document.documentElement.scrollWidth > document.documentElement.clientWidth"
#: Makes the page ask for the state at once, as when it comes back to the front.
FRONT = "document.dispatchEvent(new Event('visibilitychange'))"


async def press(page: Any, name: str, value: str) -> None:
    await page.select_option(f"{CARD} [data-c={name}]", value)
    await page.click(f"{CARD} [data-c=send]")


def look(scheme: str, width: int) -> Callable:
    async def check(c: Check) -> None:
        c.site.write(make_bundle())
        page = await c.open(scheme, width)
        if not await c.until(page, LOADED, "the page is drawn"):
            return
        empty = await page.evaluate("""[...document.querySelectorAll('[data-draw]')].filter((e) => e.getClientRects().length
            && !e.querySelector('svg') && ['', '-'].includes(e.textContent.trim())).map((e) => e.dataset.draw)""")
        c.ok(not empty, f"empty drawings: {empty}")
        c.ok(await page.locator("[data-draw]").count() >= 18, "drawings are missing from the page")
        c.ok(not await page.evaluate(SIDEWAYS), "the page scrolls sideways")
        broken = await page.evaluate("""[...document.querySelectorAll('svg *')].filter((e) => [...e.attributes].some((a) =>
            /NaN|undefined/.test(a.value))).length + document.querySelectorAll('.tl-fail').length""")
        c.ok(not broken, "a drawing failed or has NaN in it")
        dark = await page.evaluate("getComputedStyle(document.body).backgroundColor") == "rgb(25, 25, 25)"
        c.ok(dark is (scheme == "dark"), "the page does not follow the color scheme")
        undefined = await page.evaluate("""[...document.styleSheets].flatMap((s) => [...s.cssRules])
            .flatMap((r) => r.cssText.match(/var\\(--[\\w-]+/g) || []).map((v) => v.slice(4))
            .filter((v) => !getComputedStyle(document.querySelector('.tl')).getPropertyValue(v))""")
        c.ok(not undefined, f"undefined variables: {set(undefined)}")
        if c.shots:
            await page.screenshot(path=c.shots / f"new-{scheme}-{width}.png", full_page=True)
        before = await page.inner_text("[data-draw=week-actual]")
        await page.click("[data-metric=hours]")
        after = await page.inner_text("[data-draw=week-actual]")
        c.ok(before.endswith("km") and after.endswith("h"), f"the metric button: {before} -> {after}")
        await page.reload()
        await c.until(page, LOADED, "drawn after a reload")
        c.ok(await page.get_attribute("[data-metric=hours]", "aria-pressed") == "true", "the chosen metric is kept")
        await page.click("#profile-button")
        c.ok(await page.is_visible("#settings-form") and not await page.evaluate(SIDEWAYS), "the settings panel")
        await page.hover("[data-draw=chart] svg")
        c.ok("Last 7 days" in await page.inner_text("[data-draw=chart] .tl-tip"), "the chart's tooltip")
    return check


async def check_press(c: Check) -> None:
    """An applied press stays on the card until the section that shows it is newer."""
    c.site.write(make_bundle(rpe=4))
    page = await c.open()
    await c.until(page, LOADED, "the page is drawn")
    rpe = f"document.querySelector('{CARD} [data-c=rpe]').value"
    c.ok(await page.evaluate(rpe) == "4", "the card shows the RPE of the bundle")
    await press(page, "rpe", "8")
    await c.has(page, CARD, "Waiting on the computer: RPE 8")
    waiting = (await c.site.tell("pending"))["waiting"]
    c.ok([(r["op"], r["params"]) for r in waiting] == [("effort.set", {"activity_id": RUN, "rpe": 8})], f"saved: {waiting}")
    c.ok(waiting and datetime.fromisoformat(waiting[0]["at"]).tzinfo is not None, "the press time has a timezone")
    await c.site.settle("applied")
    await c.has(page, CARD, "Saved to Garmin, page updating: RPE 8")
    c.ok(await page.evaluate(rpe) == "8", "the applied RPE looks undone with the old bundle")
    await asyncio.sleep(1.1)  # outcome times are whole seconds
    for what, meta in (("stale", {"stale": True}), ("failed", {"errors": [{"parent": {"id": RUN}, "code": "network"}]})):
        bundle = make_bundle(rpe=4, activity_effort=meta)
        bundle["datasets"]["load"]["meta"]["generated"] = made = stamp(-1 if what == "stale" else -2)
        c.site.write(bundle)
        await page.evaluate(FRONT)
        await c.until(page, f"dash.state().sections.load.generated === {json.dumps(made)}", f"the {what} bundle is loaded")
        shown = await page.evaluate(rpe) == "8" and "page updating" in await page.inner_text(CARD)
        c.ok(shown, f"a {what} section undoes the press")
    c.site.write(make_bundle(rpe=8))
    await page.evaluate(FRONT)
    await c.lacks(page, CARD, "page updating")
    c.ok(await page.evaluate(rpe) == "8", "the new bundle's RPE")
    await page.select_option(f"{CARD} [data-c=shoe]", SHOE_B)
    await press(page, "feel", "strong")
    await c.has(page, CARD, "Waiting on the computer: shoe Trail Two; feel strong")


async def check_open_list(c: Check) -> None:
    """New data does not replace a card the athlete is using, and keeps what is chosen."""
    c.site.write(make_bundle())
    page = await c.open()
    await c.until(page, LOADED, "the page is drawn")
    await page.evaluate(f"document.querySelector('{CARD}').mark = 1; document.querySelector('{CARD} [data-c=rpe]').focus()")
    await page.select_option(f"{CARD} [data-c=rpe]", "9")
    other = make_bundle()
    other["datasets"]["rhr"]["rows"][-1]["rhr"] = 61
    await c.site.tell("status", {"running": "export"})
    c.site.write(other)
    await page.evaluate(FRONT)
    await c.has(page, "[data-draw=rhr-now]", "61 bpm")
    await c.has(page, "#refresh-button", "Refreshing...")
    kept = await page.evaluate(f"document.querySelector('{CARD}').mark === 1 && document.activeElement.dataset.c === 'rpe' "
                               "&& document.activeElement.value === '9'")
    c.ok(kept, "the card was drawn again under the athlete's finger")
    c.site.write(make_bundle(shoe=SHOE_B))
    await page.evaluate(FRONT)
    await c.until(page, f"document.querySelector('{CARD} [data-c=shoe]').value === '{SHOE_B}'", "the new shoe is on the card")
    c.ok(await page.input_value(f"{CARD} [data-c=rpe]") == "9", "the chosen RPE is lost with new data")
    preview = await page.inner_text(f"{CARD} [data-c=preview]")
    c.ok(preview == "RPE 9", f"what will be sent besides the choice: {preview}")
    asked = await c.site.tell("refreshes")
    c.ok(asked and set(asked) == {900}, f"refreshes asked for: {asked}")
    await c.site.tell("status", {"running": None})
    await page.click("#refresh-button")  # waits until it is enabled
    await c.has(page, "#refresh-button", "Refreshing...")
    c.ok((await c.site.tell("refreshes"))[-1] is None, "the refresh button asks for a refresh at any age")


async def check_refused(c: Check) -> None:
    c.site.write(make_bundle())
    page = await c.open()
    await c.until(page, LOADED, "the page is drawn")
    await press(page, "rpe", "9")
    await c.has(page, CARD, "Waiting on the computer")
    await c.site.settle("refused", f"Garmin said no {EVIL}")
    await c.has(page, CARD, f"Not saved: RPE 9 (Garmin said no {EVIL})")
    c.ok(await page.input_value(f"{CARD} [data-c=rpe]") == "4", "a refused RPE goes back to Garmin's")
    await press(page, "feel", "weak")
    await c.has(page, CARD, "Waiting on the computer: feel weak")
    c.ok("Not saved: RPE 9" in await page.inner_text(CARD), "another choice hides the refused one")
    await press(page, "rpe", "6")
    await c.has(page, CARD, "RPE 6")
    await c.lacks(page, CARD, "Not saved")
    await page.fill("#weigh-value", "70.5")
    await page.click("#weigh-form button")
    await c.has(page, "#weigh-in", "Waiting on the computer: 70.5 kg")
    await c.site.settle("refused", "not possible")
    await c.has(page, "#weigh-in", "Not saved: 70.5 kg")


async def check_layout(c: Check) -> None:
    bundle = make_bundle()
    title = f"Mine {EVIL}"
    bundle["layout"] = [
        "activities",
        {"title": title, "dataset": "race_predictions", "view": "line", "x": "date", "y": ["t5k_s", "t10k_s"]},
        "no_such_part", "week",
        {"title": "By sport", "dataset": "activities", "view": "bar", "x": "type", "y": ["distance_m"]},
        {"title": "Weights", "dataset": "weight", "view": "table", "columns": ["date", "weight_g"]},
        {"title": "Gone", "dataset": "nope", "view": "table", "columns": ["a"]}]
    c.site.write(bundle)
    page = await c.open()
    await c.until(page, "document.querySelector('[data-draw=view-1] svg path')", "the line view is drawn")
    titles = await page.evaluate("""[...document.querySelectorAll('#parts > *')].filter((e) => !e.hidden)
        .map((e) => e.dataset.part || e.querySelector('h2').textContent)""")
    c.ok(titles == ["activities", title, "week", "By sport", "Weights"], f"parts on the page: {titles}")
    c.ok(await page.locator("[data-draw=view-4] svg rect[rx]").count() == 4, "the bar view has a bar for each activity")
    c.ok(await page.locator("[data-draw=view-5] tbody tr").count() == 9, "the table view has the rows")
    c.ok(not await page.evaluate(SIDEWAYS), "the page scrolls sideways")
    c.ok(await page.is_visible("#controls"), "the metric buttons stay")
    ticks = await page.evaluate("[...document.querySelectorAll('[data-draw=view-1] .tick text')].map((t) => t.textContent)")
    c.ok(any(t[:1].isdigit() and t[-3:].isalpha() for t in ticks), f"dates on x: {ticks}")
    if c.shots:
        await page.screenshot(path=c.shots / "layout-light-390.png", full_page=True)
    c.site.write(make_bundle())
    await page.evaluate(FRONT)
    await c.until(page, "document.querySelector('#plan').getClientRects().length && document.querySelector('[data-draw=rhr-chart] svg')",
                  "all parts are back without a layout")
    c.ok(await page.locator("[data-draw^=view-]").count() == 0, "the added views are gone")


async def check_errors(c: Check) -> None:
    c.site.write(make_bundle(rhr={"stale": True, "generated": stamp(-30)}))
    command = "cd /tmp/athlete && pace auth login"
    await c.site.tell("status", {"errors": [
        {"step": "export", "code": "auth_required", "message": f"The Garmin login has expired. {EVIL}",
         "hint": f"Ask the user to run `{command}` in their own terminal."},
        {"step": "sync", "code": "error", "message": "Another problem", "hint": None},
        *({"step": step, "code": "auth_required", "message": "No valid tokens.", "hint": hint}
          for step, hint in (("apply", "`first`"), ("sync", "`first`"), ("export", "`second`")))]})
    page = await c.open()
    await c.has(page, "#messages", "The Garmin login has expired. <img")
    c.ok(await page.locator("#messages code").all_inner_texts() == [command, "first", "second"],
         "the command of each hint, the same message and command once, and none without a hint")
    c.ok((await page.inner_text("#messages")).count("No valid tokens.") == 2, "the text of a repeated message")
    c.ok("Ask the user" not in await page.inner_text("#messages"), "the hint's prose is for the coach")
    await c.has(page, "#rhr-card", "Data from ")
    c.ok(not await page.is_visible("#weight-card [data-stale]"), "a fresh section has no date")


async def check_as_of(c: Check) -> None:
    old = datetime.now().astimezone() - timedelta(days=1)
    c.site.write(make_bundle(weight={"generated": old.isoformat(timespec="seconds")}))
    page = await c.open()
    await c.has(page, "#as-of", f"Data as of {old:%a} {old.day} {old:%b %H:%M}")
    # the same moment written in another zone: times are compared, not their text
    now = datetime.now(timezone(timedelta(hours=-11)))
    c.site.write(make_bundle(weight={"generated": now.isoformat(timespec="seconds")}))
    await page.evaluate(FRONT)
    await c.until(page, "/^Data as of \\d\\d:\\d\\d$/.test(document.querySelector('#as-of').textContent)",
                  "only the time when all is from today")


async def check_away(c: Check) -> None:
    """The computer goes away and comes back while the page stays open."""
    c.expect_errors = True
    c.site.write(make_bundle())
    page = await c.open()
    await c.until(page, LOADED, "the page is drawn")
    await c.site.stop()
    await press(page, "rpe", "8")
    await c.has(page, CARD, "Waiting on this phone: RPE 8")
    await c.has(page, "#messages", "The computer does not answer.")
    c.ok(await page.locator("[data-draw=chart] svg").count() == 1, "the page keeps its data")
    await c.site.start()
    await c.has(page, CARD, "Waiting on the computer: RPE 8")
    await c.until(page, "document.querySelector('#messages').hidden", "the note is gone")
    c.ok(len((await c.site.tell("pending"))["waiting"]) == 1, "the press was saved once")


async def check_sending(c: Check) -> None:
    """At most 50 in a POST; only a result lets a press go."""
    c.expect_errors = True
    c.site.write(make_bundle())
    answers: list[Any] = [400, 403, 404, 413, 503, "drop", "junk", "partial"]
    batches: list[list[str]] = []

    async def requests(route: Any) -> None:
        ids = [r["id"] for r in route.request.post_data_json]
        batches.append(ids)
        answer = answers.pop(0) if answers else None
        if isinstance(answer, int):
            await route.fulfill(status=answer, content_type="text/plain", body="no")
        elif answer == "drop":
            await route.abort()
        elif answer == "junk":
            await route.fulfill(status=200, content_type="text/html", body="<p>log in</p>")
        elif answer == "partial":
            rows = [{"id": ids[0], "status": "refused", "reason": "x"}, {"id": ids[1], "status": "failed"}]
            await route.fulfill(status=200, content_type="application/json", body=json.dumps({"results": rows}))
        else:
            await route.continue_()

    page = await c.open(routes={"/api/requests": requests})
    await c.until(page, LOADED, "the page is drawn")
    phone = "dash.data('requests_pending').data.filter((r) => r.state === 'phone').length"
    await page.evaluate("""dash.send(Array.from({length: 60}, (_, i) => ({op: 'effort.set', params: {activity_id: 5000 + i, rpe: 5}})))
        .then((r) => { window.sent = r; }); 0""")
    failing, soon = len(answers) - 1, "dispatchEvent(new Event('online'))"  # which polls at once
    seen = 0
    for _ in range(200):
        if len(batches) > failing:
            break
        await asyncio.sleep(0.1)
        if len(batches) > seen:
            seen = len(batches)
            await c.until(page, "dash.state().send_notes.request", "the page says why the presses wait")
            if len(batches) <= failing:
                c.ok(await page.evaluate(phone) == 60, f"a press was lost after answer {seen}")
            await page.evaluate(soon)
    await c.until(page, f"{phone} <= 59", "the press with a result left")
    sent = await page.evaluate("window.sent")
    c.ok(sent and len(sent) == 60 and {r["status"] for r in sent} == {"phone"}, "send tells what is still on the phone")
    await page.evaluate(soon)
    await c.until(page, f"{phone} === 0", "all presses left")
    sizes = [len(b) for b in batches]
    c.ok(sizes == [50] * 9 + [9], f"presses in each POST: {sizes}")
    c.ok(len({i for b in batches for i in b}) == 60 and batches[0] == batches[1], "a press keeps its id when it is sent again")
    c.ok(len((await c.site.tell("pending"))["waiting"]) == 59, "the server has the rest")


async def check_settings(c: Check) -> None:
    c.expect_errors = True
    c.site.write(make_bundle())
    answers: list[Any] = [503, None, 400]

    async def settings(route: Any) -> None:
        answer = answers.pop(0) if answers else None
        if answer is None:
            await route.continue_()
        else:
            await route.fulfill(status=answer, content_type="text/plain", body=f"why {answer} {EVIL}")

    page = await c.open(routes={"/api/settings": settings})
    await c.until(page, LOADED, "the page is drawn")
    status = "[data-draw=settings-status]"
    await page.click("#profile-button")
    await page.select_option("#set-units", "imperial")
    await page.click("#settings-form button")
    await c.has(page, "[data-draw=weight-now]", "lb")
    await c.has(page, status, "No changes waiting.")
    await page.fill("#set-weight", "12")
    await page.click("#settings-form button")
    await c.has(page, status, f"Not saved: settings (why 400 {EVIL})")
    c.ok(await page.input_value("#set-weight") == "7", "a refused setting goes back")
    await page.fill("#set-weight", "10")
    await page.click("#settings-form button")
    await c.has(page, status, "Saved.")


async def check_no_data(c: Check) -> None:
    """The first visit, a damaged and an empty bundle, missing datasets and rows of any shape."""
    page = await c.open()
    await c.has(page, "#messages", "the first export is on its way")
    c.ok(not await page.locator("#parts section:visible").count(), "empty parts at the first visit")
    c.ok(await page.is_visible("#profile-button"), "the settings are there at the first visit")
    c.site.write("{")
    await page.evaluate(FRONT)
    await c.has(page, "#messages", "New data not loaded.")
    c.site.write({})
    await page.evaluate(FRONT)
    await c.has(page, "#messages", "The latest export has no data.")

    bundle = make_bundle()
    sets = bundle["datasets"]
    for name in ("weight", "shoe_activities", "plan_blocks", "fitness_age"):
        del sets[name]
    sets["activity_effort"] = {"rows": "x"}
    junk = [None, 7, "x", [], {}, {"date": None}, {"date": "soon", "rhr": "x"}, {"table": "week", "sport": "running", "start": 5}]
    for name in ("load", "rhr", "race_predictions", "shoes", "plan"):
        sets[name]["rows"] = junk + sets[name]["rows"]
    acts = sets["activities"]["rows"]
    sets["activities"]["rows"] = [*junk, {"id": 1005, "name": EVIL, "type": EVIL, "start": 3}, *acts, acts[0]]
    sets["shoes"]["rows"].append({"uuid": "f" * 32, "name": EVIL, "type": "Shoes", "status": "active"})
    odd = {"title": EVIL, "status": '"]x', "intensity": "red;x", "target": 4}
    sets["plan"]["rows"].append({"date": iso(-date.today().weekday()), "sessions": [None, odd], "unplanned": 4})
    c.site.write(bundle)
    await page.evaluate(FRONT)
    if await c.until(page, LOADED + " && document.querySelector('[data-draw=rhr-chart] svg')", "the rest of the page is drawn"):
        c.ok(await page.locator(".tl-act").count() == 5, "one card per activity")
        c.ok(await page.locator(".tl-fail").count() == 0, "a bad row breaks its part")
        c.ok("NaN" not in await page.content(), "NaN on the page")
        c.ok("undefined" not in await page.inner_text("body"), "undefined on the page")
        shown = await page.evaluate("""['weight-card', 'weight-chart', 'fitness-age-card']
            .filter((id) => document.getElementById(id).getClientRects().length)""")
        c.ok(not shown, f"parts without data: {shown}")
        c.ok(EVIL in await page.inner_text("#act-1005") and EVIL in await page.inner_text("#plan"), "names show as text")
        c.ok(not await page.evaluate(SIDEWAYS), "the page scrolls sideways")


async def check_own_ids(c: Check) -> None:
    """A recipe's dataset may have the name of one the page makes itself."""
    bundle, old = make_bundle(), stamp(-30)
    names = ("weeks", "predictions", "requests_pending", "settings_current")
    for name in names:
        bundle["datasets"][name] = {"rows": [{"a": f"mine {name}"}], "meta": {"generated": old, "stale": True, "errors": []}}
    bundle["layout"] = ["week", "predictions", *({"title": n, "dataset": n, "view": "table", "columns": ["a"]} for n in (*names, "days"))]
    c.site.write(bundle)
    page = await c.open()
    await c.until(page, "document.querySelector('[data-draw=view-2] td')", "the first view is drawn")
    cells = await page.evaluate("[...document.querySelectorAll('#parts td')].map((e) => e.textContent)")
    c.ok(cells == [f"mine {n}" for n in names], f"rows of the recipe's datasets: {cells}")
    dates = await page.evaluate("[...document.querySelectorAll('[data-stale=weeks], [data-stale=requests_pending]')].map((e) => e.textContent)")
    c.ok(len(dates) == 2 and all(d.startswith("Data from ") for d in dates), f"their stale notes: {dates}")
    c.ok(not await page.locator("h2:visible", has_text="days").count(), "a view of a dataset the bundle lacks is shown")
    c.ok((await page.inner_text("[data-draw=week-actual]")).endswith("km"), "the page's own datasets still work")
    c.ok("22:00" in await page.inner_text("[data-draw=pred-minis]"), "the page's own predictions still work")


async def check_two_weights(c: Check) -> None:
    """A weigh-in replaces a refused one of the same day only."""
    c.site.write(make_bundle())
    page = await c.open()
    await c.until(page, LOADED, "the page is drawn")

    async def weigh(kg: str, day: str) -> None:
        await page.fill("#weigh-value", kg)
        await page.fill("#weigh-date", day)
        await page.click("#weigh-form button")
        await c.has(page, "#weigh-in", f"Waiting on the computer: {kg} kg")
        c.ok(await page.input_value("#weigh-date") == iso(0), "the date goes back to today")

    await weigh("70.5", iso(-1))
    await c.site.settle("refused", "not possible")
    await c.has(page, "#weigh-in", "Not saved: 70.5 kg")
    await weigh("71.5", iso(0))
    c.ok("Not saved: 70.5 kg" in await page.inner_text("#weigh-in"), "a weigh-in of another day hides the refused one")
    await c.site.settle("applied")
    await weigh("70.6", iso(-1))
    await c.lacks(page, "#weigh-in", "Not saved")


async def check_stuck_settings(c: Check) -> None:
    """Settings that cannot be saved do not hold back presses."""
    c.expect_errors = True
    c.site.write(make_bundle())

    async def busy(route: Any) -> None:
        await route.fulfill(status=503, content_type="text/plain", body="the diary is busy")

    page = await c.open(routes={"/api/settings": busy})
    await c.until(page, LOADED, "the page is drawn")
    await page.click("#profile-button")
    await page.select_option("#set-units", "imperial")
    await page.click("#settings-form button")
    await c.has(page, "#messages", "the diary is busy")
    await press(page, "rpe", "8")
    await c.has(page, CARD, "Waiting on the computer: RPE 8")
    text = await page.inner_text("#messages")
    c.ok(text.startswith("Settings wait on this phone.") and "the diary is busy" in text, f"the note of the settings: {text}")
    await c.has(page, "[data-draw=settings-status]", "Waiting on this phone: units: imperial")


async def check_bundle_fails(c: Check) -> None:
    """The message about data that does not load stays until a bundle loads."""
    c.expect_errors = True
    c.site.write(make_bundle())
    fail = False

    async def bundle(route: Any) -> None:
        await (route.fulfill(status=500, content_type="text/plain", body="broken") if fail else route.continue_())

    page = await c.open(routes={"/api/bundle": bundle})
    await c.until(page, LOADED, "the page is drawn")
    fail = True
    c.site.write(make_bundle(rpe=5))
    await page.evaluate(FRONT)
    await c.has(page, "#messages", "New data not loaded.")
    await page.evaluate("""window.gone = 0; new MutationObserver(() => {
        if (!document.querySelector('#messages').innerText.includes('New data not loaded.')) window.gone += 1;
    }).observe(document.querySelector('#messages'), {childList: true, attributes: true, subtree: true}); 0""")
    for _ in range(4):
        await page.evaluate(FRONT)
        await asyncio.sleep(0.4)
    c.ok(await page.evaluate("window.gone") == 0, "the message comes and goes with each poll")
    await page.route("**/api/requests", lambda route: route.fulfill(status=503, content_type="text/plain", body="busy"))
    await press(page, "feel", "weak")
    await c.has(page, "#messages", "Changes wait on this phone. The computer answered 503: busy. Trying again.")
    c.ok("New data not loaded." in await page.inner_text("#messages"), "another message replaces it")
    await page.unroute("**/api/requests")
    fail = False
    await page.evaluate(FRONT)
    await c.until(page, "document.querySelector('#messages').hidden", "the message goes when the bundle loads")
    c.ok(await page.input_value(f"{CARD} [data-c=rpe]") == "5", "the new data")


async def check_away_in_a_job(c: Check) -> None:
    c.expect_errors = True
    c.site.write(make_bundle())
    await c.site.tell("status", {"running": "export"})
    page = await c.open()
    await c.has(page, "#refresh-button", "Refreshing...")
    await c.site.stop()
    await c.has(page, "#messages", "The computer does not answer.")
    c.ok(await page.is_enabled("#refresh-button") and await page.inner_text("#refresh-button") == "Refresh",
         "the refresh button waits for a job of a computer that is away")


async def check_stale_empty(c: Check) -> None:
    """A section that never loaded has no data and no age."""
    bundle = make_bundle(rhr={"stale": True, "generated": stamp(-30)})
    bundle["datasets"]["rhr"]["rows"] = []
    c.site.write(bundle)
    page = await c.open()
    await c.until(page, LOADED, "the page is drawn")
    note = await page.inner_text("#rhr-card [data-stale]")
    c.ok(note == "No data", f"the note of a stale section without rows: {note}")
    as_of = await page.inner_text("#as-of")
    c.ok(re.fullmatch(r"Data as of \d\d:\d\d", as_of), f"its time counts in the header: {as_of}")


async def check_polling(c: Check) -> None:
    c.site.write(make_bundle())
    page = await c.open()
    await c.until(page, LOADED, "the page is drawn")
    await asyncio.sleep(0.5)
    polls: list[float] = []
    page.on("request", lambda r: polls.append(time.monotonic()) if r.url.endswith("/api/state") else None)
    await asyncio.sleep(4)
    c.ok(not polls, f"{len(polls)} polls in 4 s with nothing to wait for")
    await press(page, "rpe", "8")
    await c.has(page, CARD, "Waiting on the computer")
    await asyncio.sleep(0.5)
    polls.clear()
    await asyncio.sleep(7)
    gaps = [b - a for a, b in zip(polls, polls[1:])]
    c.ok(gaps and all(2.7 < g < 3.6 for g in gaps), f"seconds between polls while a press waits: {gaps}")
    visible = "Object.defineProperty(document, 'visibilityState', {value: '%s', configurable: true}); " + FRONT
    await page.evaluate(visible % "hidden")
    await asyncio.sleep(0.3)
    polls.clear()
    await asyncio.sleep(4)
    c.ok(not polls, f"{len(polls)} polls while the page is hidden")
    await page.evaluate(visible % "visible")
    await asyncio.sleep(0.5)
    c.ok(polls, "no poll when the page comes back")


async def check_applied_others(c: Check) -> None:
    """An applied shoe waits for `shoe_activities`, a weigh-in for `weight`; other sections do not count."""
    c.site.write(make_bundle())
    page = await c.open()
    await c.until(page, LOADED, "the page is drawn")
    await press(page, "shoe", SHOE_B)
    await c.has(page, CARD, "Waiting on the computer: shoe Trail Two")
    await page.fill("#weigh-value", "70.5")
    await page.click("#weigh-form button")
    await c.has(page, "#weigh-in", "Waiting on the computer: 70.5 kg")
    before = stamp()
    await asyncio.sleep(1.1)  # so that `before` is older than the outcomes
    await c.site.settle("applied")
    await c.has(page, CARD, "Saved to Garmin, page updating: shoe Trail Two")
    await c.has(page, "#weigh-in", "Saved to Garmin, page updating: 70.5 kg")
    await asyncio.sleep(1.1)  # outcome times are whole seconds

    async def load(shoe: str, mark: int, **meta: Any) -> None:
        bundle = make_bundle(shoe=shoe, **meta)
        bundle["datasets"]["load"]["meta"]["generated"] = made = stamp(-mark)
        c.site.write(bundle)
        await page.evaluate(FRONT)
        await c.until(page, f"dash.state().sections.load.generated === {json.dumps(made)}", f"bundle {mark} is loaded")

    shown = f"document.querySelector('{CARD} [data-c=shoe]').value"
    old = {"generated": before}
    await load(SHOE_A, 1, shoe_activities=old, weight=old)
    c.ok(await page.evaluate(shown) == SHOE_B and "page updating" in await page.inner_text(CARD), "an older section undoes the shoe")
    c.ok("page updating" in await page.inner_text("#weigh-in"), "an older section drops the weigh-in")
    await load(SHOE_A, 2, shoe_activities={"errors": [{"parent": {"uuid": SHOE_B}, "code": "network"}]})
    c.ok(await page.evaluate(shown) == SHOE_B and "page updating" in await page.inner_text(CARD), "a failed shoe list undoes the shoe")
    c.ok("page updating" not in await page.inner_text("#weigh-in"), "the weigh-in waits after its section is newer")
    await load(SHOE_B, 3)
    c.ok(await page.evaluate(shown) == SHOE_B and "page updating" not in await page.inner_text(CARD), "the shoe waits after its section is newer")


# --- on the phone ---------------------------------------------------------------------------

WAITING = "[...document.querySelectorAll('#waiting .tl-wait')]"


async def saved(c: Check, count: int, what: str) -> list[dict[str, Any]]:
    """Wait until the server holds `count` requests; a moment later there must be no more."""
    end, rows = time.monotonic() + WAIT_S, []
    while time.monotonic() < end and len(rows) < count:
        rows = (await c.site.tell("pending"))["waiting"]
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.3)
    rows = (await c.site.tell("pending"))["waiting"]
    c.ok(len(rows) == count, f"{what}: {len(rows)} saved, not {count}")
    return rows


async def sync_event(ctx: Any, port: int) -> Any:
    """Fires Background Sync as Chrome does with the page closed; returns the empty tab it came from."""
    tab = await ctx.new_page()
    cdp = await ctx.new_cdp_session(tab)
    found: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    def registrations(event: dict[str, Any]) -> None:
        for reg in event["registrations"]:
            if f":{port}/" in reg["scopeURL"] and not reg["isDeleted"] and not found.done():
                found.set_result(reg["registrationId"])

    cdp.on("ServiceWorker.workerRegistrationUpdated", registrations)
    await cdp.send("ServiceWorker.enable")
    await cdp.send("ServiceWorker.dispatchSyncEvent", {
        "origin": f"http://127.0.0.1:{port}", "registrationId": await asyncio.wait_for(found, WAIT_S), "tag": "outbox",
        "lastChance": False})
    return tab


async def check_offline(c: Check) -> None:
    c.expect_errors = True
    c.site.write(make_bundle())
    await c.site.tell("status", {"running": "export", "errors": [
        {"step": "export", "code": "auth_required", "message": "The Garmin login has expired.", "hint": None}]})
    page = await c.open()
    await c.has(page, "#messages", "The Garmin login has expired.")
    await c.installed(page)
    await c.site.stop()
    page = await c.again(page)
    await c.until(page, LOADED, "the page opens with the computer away")
    await c.has(page, "#as-of", "Offline, data as of ")
    c.ok(await page.inner_text("#refresh-button") == "Refresh" and await page.is_enabled("#refresh-button"), "an old job looks current")
    c.ok("login has expired" not in await page.inner_text("#messages"), "an old error looks current")
    await press(page, "rpe", "8")
    await c.has(page, CARD, "Waiting on this phone: RPE 8")
    await page.click("#profile-button")
    await page.select_option("#set-units", "imperial")
    await page.click("#settings-form button")
    await c.has(page, "[data-draw=settings-status]", "Waiting on this phone: units: imperial")
    await c.has(page, "#waiting", "2 changes wait on this phone:")
    listed = await page.inner_text("#waiting")
    c.ok("RPE 8, Morning loop" in listed and "units: imperial" in listed and len(re.findall(r"\d\d:\d\d", listed)) == 2, f"the list: {listed}")
    if c.shots:
        await page.screenshot(path=c.shots / "offline-390.png")
    page = await c.again(page)
    await page.goto(f"http://127.0.0.1:{c.site.port}/index.html?x=1")  # the same page
    await c.has(page, "#waiting", "2 changes wait on this phone:")
    await c.has(page, CARD, "Waiting on this phone: RPE 8")
    await c.site.start()
    await page.evaluate(FRONT)
    await c.has(page, CARD, "Waiting on the computer: RPE 8")
    await c.until(page, "document.querySelector('#waiting').hidden", "nothing waits on the phone")
    await saved(c, 1, "the press made offline")
    c.ok((await c.site.tell("settings"))["units"] == "imperial", "the setting made offline")
    await c.lacks(page, "#as-of", "Offline")


async def check_asleep(c: Check) -> None:
    """A computer that sleeps does not refuse the connection, it says nothing."""
    c.expect_errors = True
    c.site.write(make_bundle())
    page = await c.open()
    await c.until(page, LOADED, "the page is drawn")
    await c.installed(page)
    c.site.proc.send_signal(signal.SIGSTOP)
    began = time.monotonic()
    page = await c.again(page)
    await c.until(page, LOADED, "the page opens")
    c.ok(time.monotonic() - began < 2, "the page waits for the computer before it draws")
    c.ok("asking the computer" in await page.inner_text("#as-of"), "the header before an answer")
    await c.has(page, "#as-of", "Offline, data as of ")
    c.ok(2.5 < time.monotonic() - began < 5, f"offline after {time.monotonic() - began:.1f} s")
    await press(page, "rpe", "8")
    await c.has(page, CARD, "Waiting on this phone: RPE 8")
    await asyncio.sleep(0.5)
    c.site.proc.send_signal(signal.SIGCONT)
    await c.has(page, CARD, "Waiting on the computer: RPE 8")
    await saved(c, 1, "the press made while it slept")


async def check_background(c: Check) -> None:
    """With the page closed, the sync event sends; the page shows it later, even without the computer."""
    c.expect_errors = True
    c.site.write(make_bundle())
    page = await c.open()
    await c.until(page, LOADED, "the page is drawn")
    await c.installed(page)
    await c.site.stop()
    await press(page, "rpe", "8")
    await c.has(page, CARD, "Waiting on this phone: RPE 8")
    tags = await page.evaluate("navigator.serviceWorker.ready.then((r) => r.sync.getTags())")
    c.ok(tags == ["outbox"], f"the background send is asked for: {tags}")
    await page.evaluate("dash.saveSettings({units: 'bad'}); 0")
    await c.until(page, "dash.state().held.length === 2", "both wait")
    await page.close()
    await c.site.start()
    tab = await sync_event(page.context, c.site.port)
    await saved(c, 1, "the press sent in the background")
    await asyncio.sleep(0.5)  # the worker's copy of the state
    await c.site.stop()
    page = await c.again(tab)
    await c.has(page, CARD, "Sent to the computer: RPE 8")
    await page.click("#profile-button")
    await c.has(page, "[data-draw=settings-status]", "Not saved: settings (")
    c.ok(await page.is_hidden("#waiting"), "nothing waits on the phone")


async def check_dropped(c: Check) -> None:
    """The server saves, the answer is lost."""
    c.expect_errors = True
    c.site.write(make_bundle())
    page = await c.open()
    await c.until(page, LOADED, "the page is drawn")
    await c.site.tell("faults", ["drop"])
    await press(page, "rpe", "8")
    await c.has(page, CARD, "Waiting on the computer: RPE 8")
    await c.until(page, "!dash.state().held.length", "the press left the phone")
    ids = [i for post in await c.site.tell("posts") for i in post]
    c.ok(len(ids) >= 2 and len(set(ids)) == 1, f"the press was sent again with its id: {ids}")
    await saved(c, 1, "the press sent twice")


def together(locks: bool) -> Callable:
    async def check(c: Check) -> None:
        """Page and worker send the same press at the same time. With their lock the worker waits and finds nothing
        left; when the page has none, both POSTs arrive and the server keeps one press."""
        c.site.write(make_bundle())
        page = await c.open()
        await c.until(page, LOADED, "the page is drawn")
        await c.installed(page)
        await c.site.tell("faults", ["slow", "slow"])
        if not locks:
            await page.evaluate("Object.defineProperty(navigator, 'locks', {value: undefined}); 0")
        await page.evaluate("dash.send([{op: 'effort.set', params: {activity_id: 1001, rpe: 8}}]); 0")
        await sync_event(page.context, c.site.port)
        await asyncio.sleep(2.5)
        rows = await saved(c, 1, "one press from page and worker")
        posts = await c.site.tell("posts")
        same = [ids for ids in posts if rows and ids == [rows[0]["id"]]]
        c.ok(len(same) == 1 if locks else len(same) >= 2, f"POSTs of the press: {posts}")
        await c.has(page, CARD, "Waiting on the computer: RPE 8")
    return check


async def check_failed_read(c: Check) -> None:
    """The page can write to IndexedDB but not read it: what it just stored is still listed and sent."""
    c.expect_errors = True
    c.site.write(make_bundle())
    page = await c.open(scripts=("""const getAll = IDBObjectStore.prototype.getAll;
        IDBObjectStore.prototype.getAll = function (...args) {
            if (window.noReads) throw new DOMException('no', 'UnknownError');
            return getAll.apply(this, args);
        };""",))
    await c.until(page, LOADED, "the page is drawn")
    status = "[data-draw=settings-status]"
    await page.click("#profile-button")
    for broken, text in (("true", "This page cannot tell what waits on this phone."), ("false", "No changes waiting."),
                         ("true", "This page cannot tell")):
        await page.evaluate(f"window.noReads = {broken}; {FRONT}; 0")
        await c.has(page, status, text)
    await c.site.tell("faults", ["busy"] * 200)
    await page.select_option("#set-units", "imperial")
    await page.click("#settings-form button")
    await c.has(page, status, "Waiting on this phone: units: imperial")
    await press(page, "rpe", "8")
    await c.has(page, CARD, "Waiting on this phone: RPE 8")
    await c.has(page, "#waiting", "2 changes wait on this phone:")
    await asyncio.sleep(1.5)  # a state of the computer comes in
    c.ok("Waiting on this phone" in await page.inner_text(status), "a setting that was never sent looks saved")
    await c.site.tell("faults", [])
    await page.evaluate(FRONT)
    await c.has(page, CARD, "Waiting on the computer: RPE 8")
    await saved(c, 1, "the press")
    await c.until(page, "!dash.state().held.length", "nothing is left")
    c.ok((await c.site.tell("settings"))["units"] == "imperial", "the setting arrived")
    text = await page.inner_text(status)
    c.ok("Waiting" not in text and "No changes" not in text, f"the page claims to know what it cannot read: {text}")


async def check_unsaved(c: Check) -> None:
    """Only input that a reload would lose holds back a new version."""
    c.site.write(make_bundle())
    page = await c.open()
    await c.until(page, LOADED, "the page is drawn")
    await c.installed(page)
    index = c.site.web / "index.html"
    old = index.read_text(encoding="utf-8")
    copies = "caches.keys().then((k) => k.filter((n) => n.startsWith('pace.page.')).join())"

    async def version(name: str) -> None:
        """A new version of the page is installed; whether the page moves to it is up to the caller."""
        before = await page.evaluate(copies)
        index.write_text(old.replace("Training Load</h1>", f"{name}</h1>"), encoding="utf-8")
        await page.evaluate(FRONT)
        end = time.monotonic() + WAIT_S
        while time.monotonic() < end:
            try:
                now = await page.evaluate(copies)
            except Exception:  # noqa: BLE001 -- it is reloading
                now = before
            if now != before and "," not in now:
                return
            await asyncio.sleep(0.05)
        c.ok(False, f"never installed: {name}")

    await page.fill("#weigh-date", iso(-1))
    await page.select_option(f"{CARD} [data-c=rpe]", "")
    await version("Nothing to lose")
    await asyncio.sleep(0.7)
    c.ok("Training Load" in await page.inner_text("h1"), "a chosen date is lost")
    await page.fill("#weigh-value", "70.5")
    await page.click("#weigh-form button")
    await c.has(page, "h1", "Nothing to lose")
    await c.until(page, LOADED, "drawn again")
    await page.select_option(f"{CARD} [data-c=rpe]", "9")
    await version("Same value")
    await asyncio.sleep(0.7)
    c.ok("Nothing to lose" in await page.inner_text("h1"), "a chosen RPE is lost")
    c.site.write(make_bundle(rpe=9))
    await page.evaluate(FRONT)
    await c.has(page, "h1", "Same value")
    await c.until(page, LOADED, "drawn again")
    await page.select_option(f"#act-{RIDE} [data-c=rpe]", "3")
    await version("Card gone")
    await asyncio.sleep(0.7)
    c.ok("Same value" in await page.inner_text("h1"), "a chosen RPE is lost")
    bundle = make_bundle(rpe=9)
    rows = bundle["datasets"]["activities"]["rows"]
    bundle["datasets"]["activities"]["rows"] = [r for r in rows if r["id"] != RIDE]
    c.site.write(bundle)
    await page.evaluate(FRONT)
    await c.has(page, "h1", "Card gone")


async def check_stuck_version(c: Check) -> None:
    """The browser keeps a new version waiting for good: a few nudges, one reload, no loop."""
    c.site.write(make_bundle())
    waiting = """const worker = {postMessage: () => { localStorage.nudges = Number(localStorage.nudges || 0) + 1; }};
        Object.defineProperty(ServiceWorkerRegistration.prototype, 'waiting', {get: () => worker});"""
    hidden = "Object.defineProperty(document, 'visibilityState', {value: 'hidden', configurable: true});"
    no_marks = "Object.defineProperty(window, 'sessionStorage', {get: () => { throw new DOMException('no', 'SecurityError'); }});"
    loads = [0, 0, 0]
    pages = []
    for i, more in enumerate(("", hidden, no_marks)):
        page = await c.open(scripts=(waiting, more))
        pages.append(page)

        def loaded(_: Any, i: int = i) -> None:
            loads[i] += 1

        page.on("load", loaded)
    page = pages[0]
    await c.until(page, LOADED, "the page is drawn")
    await page.fill("#weigh-value", "70.5")
    nudges = "Number(localStorage.nudges || 0)"
    await asyncio.sleep(8)
    counts = [await p.evaluate(nudges) for p in pages]
    c.ok(counts == [5, 0, 5], f"nudges of the page, a hidden one and one without sessionStorage: {counts}")
    c.ok(loads == [0, 0, 0] and await page.input_value("#weigh-value") == "70.5", f"reloads too early: {loads}")
    await page.fill("#weigh-value", "")
    await page.dispatch_event("#weigh-value", "change")
    await asyncio.sleep(8)
    await page.evaluate(FRONT)
    await asyncio.sleep(1.5)
    c.ok(loads == [1, 0, 0], f"reloads: {loads}")
    c.ok(await page.evaluate(nudges) == 5, "the version is nudged again after the reload")


async def check_version_in_send(c: Check) -> None:
    """A new version arrives while the worker sends. Whether the browser lets it take over at once is its own
    business, so this checks only what must always hold."""
    c.expect_errors = True
    c.site.write(make_bundle())
    page = await c.open()
    await c.until(page, LOADED, "the page is drawn")
    await c.installed(page)
    await c.site.stop()
    await press(page, "rpe", "8")
    await c.has(page, CARD, "Waiting on this phone: RPE 8")
    await c.site.start()
    await page.fill("#weigh-value", "70.5")
    loads: list[str] = []
    page.on("load", lambda _: loads.append("load"))
    await c.site.tell("faults", ["slow", "slow"])
    await sync_event(page.context, c.site.port)
    index = c.site.web / "index.html"
    index.write_text(index.read_text(encoding="utf-8").replace("Training Load</h1>", "Version two</h1>"), encoding="utf-8")
    await page.evaluate(FRONT)
    await saved(c, 1, "the press sent while the version changed")
    await asyncio.sleep(8)
    c.ok(not loads and await page.input_value("#weigh-value") == "70.5", "unsaved input is lost")
    await page.fill("#weigh-value", "")
    await page.dispatch_event("#weigh-value", "change")
    await asyncio.sleep(9)  # nothing is asked of the page: with a worker stuck, a load can hang under Playwright
    c.ok(len(loads) <= 2, f"{len(loads)} reloads for one version")
    await saved(c, 1, "the press after the change of version")
    await page.close()


async def check_error_answers(c: Check) -> None:
    """A computer that answers with an error is not offline, and the data is still not current."""
    c.expect_errors = True
    c.site.write(make_bundle())
    status = 200

    async def state(route: Any) -> None:
        if status == 200:
            await route.continue_()
        else:
            await route.fulfill(status=status, content_type="text/plain", body="no entry")

    page = await c.open(routes={"/api/state": state})
    await c.until(page, LOADED, "the page is drawn")
    for status in (403, 502):
        await page.evaluate(FRONT)
        await c.has(page, "#as-of", "No new data, data as of ")
        await c.has(page, "#messages", f"The computer answered {status}: no entry.")
    status = 200
    await page.evaluate(FRONT)
    await c.until(page, "/^Data as of/.test(document.querySelector('#as-of').textContent)", "current again")
    await c.site.stop()
    await page.evaluate(FRONT)
    await c.has(page, "#as-of", "Offline, data as of ")


async def check_new_version(c: Check) -> None:
    """A new page replaces the open one once, not over unsaved input, and leaves what waits alone."""
    c.expect_errors = True
    c.site.write(make_bundle())
    page = await c.open()
    await c.until(page, LOADED, "the page is drawn")
    await c.installed(page)
    loads: list[str] = []
    page.on("load", lambda _: loads.append("load"))
    await c.site.stop()
    await press(page, "rpe", "8")
    await c.has(page, CARD, "Waiting on this phone: RPE 8")
    index = c.site.web / "index.html"
    old = index.read_text(encoding="utf-8")
    index.write_text(old.replace("<h1 class=\"tl-title\">Training Load", "<h1 class=\"tl-title\">Version two"), encoding="utf-8")
    await c.site.start()
    await c.site.tell("faults", ["busy"] * 200)
    await page.fill("#weigh-value", "70.5")
    await page.evaluate(FRONT)
    await c.until(page, "dash.state().send_notes.request", "the press still waits")
    await asyncio.sleep(1.5)
    c.ok(not loads and await page.input_value("#weigh-value") == "70.5", "the new version took unsaved input away")
    await page.fill("#weigh-value", "")
    await page.dispatch_event("#weigh-value", "change")
    await c.has(page, "h1", "Version two")
    await c.has(page, CARD, "Waiting on this phone: RPE 8")
    await asyncio.sleep(1)
    c.ok(len(loads) == 1, f"{len(loads)} reloads for one new version")
    await c.site.tell("broken", "/views.js")  # an install that fails leaves the old version at work
    index.write_text(old.replace("Training Load</h1>", "Version three</h1>"), encoding="utf-8")
    await page.evaluate(FRONT)
    await asyncio.sleep(0.5)
    await page.reload()
    await c.has(page, "h1", "Version two")
    await c.site.tell("broken", None)
    await page.fill("#weigh-value", "70.5")
    await page.evaluate(FRONT)
    await asyncio.sleep(1)
    c.ok("two" in await page.inner_text("h1"), "the new version took unsaved input away")
    await page.evaluate("Object.defineProperty(document, 'visibilityState', {value: 'hidden', configurable: true}); " + FRONT)
    await asyncio.sleep(0.5)
    c.ok("two" in await page.inner_text("h1") and await page.input_value("#weigh-value") == "70.5", "a hidden page loses its input")
    await page.fill("#weigh-value", "")
    await page.dispatch_event("#weigh-value", "change")
    await c.has(page, "h1", "Version three")
    await c.site.tell("faults", [])
    await saved(c, 1, "the press that waited through three versions")
    kept = await page.evaluate("caches.keys()")
    c.ok(len([k for k in kept if k.startswith("pace.page.")]) == 1, f"old caches stay: {kept}")


async def check_discard(c: Check) -> None:
    c.expect_errors = True
    c.site.write(make_bundle())
    page = await c.open()
    await c.until(page, LOADED, "the page is drawn")
    await c.installed(page)
    answers = [False, True, True]
    page.on("dialog", lambda d: asyncio.ensure_future(d.accept() if answers.pop(0) else d.dismiss()))
    await c.site.stop()
    await press(page, "rpe", "8")
    await c.has(page, "#waiting", "RPE 8, Morning loop")
    await press(page, "feel", "weak")
    await c.has(page, "#waiting", "2 changes wait")
    first = "#waiting .tl-wait:nth-of-type(1) button"
    await page.click(first)
    await asyncio.sleep(0.2)
    c.ok(await page.evaluate(f"{WAITING}.length") == 2, "a discard that was not confirmed")
    await page.click(first)
    await c.lacks(page, "#waiting", "RPE 8")
    await c.lacks(page, CARD, "RPE 8")
    page = await c.again(page)
    await c.has(page, "#waiting", "1 change waits on this phone:")
    await c.site.start()
    await page.evaluate(FRONT)
    rows = await saved(c, 1, "after the discard")
    c.ok(rows and rows[0]["params"] == {"activity_id": RUN, "feel": "weak"}, f"the discarded press arrived: {rows}")
    # one that is on its way: the page tells what the computer says
    await c.has(page, CARD, "Waiting on the computer")
    await c.site.tell("faults", ["slow"])
    await page.evaluate("""dash.send([{op: 'effort.set', params: {activity_id: 1001, rpe: 3}}]);
        const look = setInterval(() => {
            const row = dash.state().held[0];
            if (row) { clearInterval(look); setTimeout(() => dash.discard(row.id), 500); }
        }, 20); 0""")
    await c.has(page, "#waiting", "Discarded while it was being sent, the computer may have it: RPE 3")
    await c.has(page, CARD, "RPE 3")
    await c.until(page, "document.querySelector('#waiting').hidden", "the note goes once the computer answered")
    await saved(c, 2, "the press discarded too late")


async def check_no_storage(c: Check) -> None:
    """Without IndexedDB, or with a full disk, a press is sent at once and not reported as kept."""
    c.expect_errors = True
    c.site.write(make_bundle())
    gone = "Object.defineProperty(window, 'indexedDB', {value: undefined});"
    bare = "for (const k of ['caches', 'BroadcastChannel']) Object.defineProperty(window, k, {value: undefined});" \
           "Object.defineProperty(navigator, 'locks', {value: undefined}); Object.defineProperty(navigator, 'serviceWorker', {value: undefined});"
    full = "IDBObjectStore.prototype.add = () => { throw new DOMException('full', 'QuotaExceededError'); };"
    for i, script in enumerate((gone + bare, full)):
        page = await c.open(scripts=(script,))
        await c.until(page, LOADED, "the page is drawn")
        await press(page, "rpe", str(7 + i))
        await c.has(page, CARD, f"Waiting on the computer: RPE {7 + i}")
        c.ok(await page.is_hidden("#messages"), "a press that was sent at once needs no warning")
        await c.site.stop()
        await press(page, "feel", ("weak", "strong")[i])
        await c.has(page, "#messages", "This browser could not store a change: lost if you close the page before the computer has it.")
        await c.has(page, CARD, "Waiting in this open page only: feel")
        c.ok("on this phone" not in await page.inner_text("body"), "a press in memory is reported as kept")
        await c.site.start()
        await page.evaluate(FRONT)
        await c.until(page, "!dash.state().held.length", "the press left the page")
        await saved(c, 2, "presses from memory")
        await c.site.settle("applied")


async def check_old_rows(c: Check) -> None:
    """Rows and copies of another version of the page."""
    c.expect_errors = True
    c.site.write(make_bundle())
    page = await c.open()
    await c.until(page, LOADED, "the page is drawn")
    await c.installed(page)
    await c.site.stop()
    page = await c.again(page)
    await c.has(page, "#as-of", "Offline")
    await page.evaluate("""(async () => {
        const db = await new Promise((ok) => { const r = indexedDB.open('pace'); r.onsuccess = () => ok(r.result); });
        const tx = db.transaction('items', 'readwrite'), add = (row) => tx.objectStore('items').add(row);
        add({kind: 'later', body: {id: 'a', x: 1}});
        add({kind: 'request', body: 7});
        add({kind: 'request', body: {id: 'odd', at: 5, op: 'nap.set', params: null}});
        add({kind: 'request', body: {id: 'odd2', at: 'x', op: 'weight.add', params: {}}});
        add({kind: 'request', body: {id: 'good', at: new Date().toISOString(), op: 'effort.set', params: {activity_id: 1001, rpe: 8}}});
        await new Promise((ok) => { tx.oncomplete = ok; });
        db.close();
        const c = await caches.open('pace.data');
        await c.put('/api/state', new Response(JSON.stringify({settings: 5, waiting: [null, 3, {id: 'good', op: 'effort.set', params: {activity_id: 1001, rpe: 8}}], outcomes: 'x', errors: {}})));
    })()""")
    page = await c.again(page)
    await c.has(page, "#waiting", "5 changes wait on this phone:")
    await c.has(page, CARD, "Waiting on this phone: RPE 8")
    c.ok("Sent to the computer" not in await page.inner_text(CARD), "the old state shows the press a second time")
    await page.evaluate("caches.open('pace.data').then((c) => c.put('/api/bundle', new Response('{')))")
    page = await c.again(page)
    await c.has(page, "#messages", "No data on this phone yet.")
    await c.site.start()
    await page.evaluate(FRONT)
    await c.until(page, LOADED, "drawn from the computer")
    await saved(c, 1, "the usable press")
    await c.has(page, "#waiting", "2 changes wait on this phone:")
    c.ok(await page.locator("#waiting", has_text="a change of another version of this page").count(), "the unfamiliar rows are kept")


async def check_order(c: Check) -> None:
    """A settings change is sent again before a later one."""
    c.expect_errors = True
    c.site.write(make_bundle())
    page = await c.open()
    await c.until(page, LOADED, "the page is drawn")
    await c.site.tell("faults", ["drop", "busy", "busy"])
    await page.evaluate("[5, 6, 7].forEach((n) => dash.saveSettings({weight_days: n})); 0")
    await c.until(page, "!dash.data('settings_pending').data.length", "all settings left")
    c.ok((await c.site.tell("settings"))["weight_days"] == 7, "an older setting came last")
    order = list(dict.fromkeys(i for post in await c.site.tell("posts") for i in post))
    c.ok(len(order) == 3, f"settings sent: {order}")


def race(seed: int) -> Callable:
    async def check(c: Check) -> None:
        """Page and worker send at random moments, one POST in three fails, half of those after it was saved."""
        c.expect_errors = True
        c.site.write(make_bundle())
        page = await c.open()
        await c.until(page, LOADED, "the page is drawn")
        await c.installed(page)
        await c.site.tell("race", seed)
        rnd = random.Random(seed)
        await page.evaluate("""window.bad = []; window.seen = new Set(); let last = 0;
            dash.onData(() => {
                const ids = dash.data('requests_pending').data.map((r) => r.id);
                if (new Set(ids).size !== ids.length) bad.push('twice');
                seen.forEach((id) => { if (!ids.includes(id)) bad.push('lost ' + id); });
                ids.forEach((id) => seen.add(id));
                const days = dash.data('settings_pending').data[0]?.weight_days ?? dash.data('settings_current').data[0]?.weight_days;
                if (days < last) bad.push(`settings back ${last} -> ${days}`);
                last = days;
            }); 0""")
        tabs = []
        for i in range(10):
            await page.evaluate(f"dash.send([{{op: 'effort.set', params: {{activity_id: {6000 + i}, rpe: 5}}}}]); "
                                f"dash.saveSettings({{weight_days: {20 + i}}}); 0")
            if i % 3 == 0:
                tabs.append(await sync_event(page.context, c.site.port))
            await asyncio.sleep(rnd.random() * 0.4)
            await page.evaluate(FRONT)
        for tab in tabs:
            await tab.close()
        await c.until(page, "!dash.state().held.length", "everything left the phone")
        await c.site.tell("race", None)
        rows = await saved(c, 10, "presses of the race")
        c.ok({r["params"]["activity_id"] for r in rows} == {6000 + i for i in range(10)}, "each press once")
        c.ok((await c.site.tell("settings"))["weight_days"] == 29, "the last setting")
        bad = await page.evaluate("bad")
        c.ok(not bad, f"what the page showed: {bad[:4]}")
    return check


CHECKS: dict[str, Callable] = {
    **{f"look {scheme} {width}": look(scheme, width) for scheme in ("light", "dark") for width in (390, 1200)},
    "press": check_press, "open list": check_open_list, "refused": check_refused, "layout": check_layout,
    "errors": check_errors, "as of": check_as_of, "away": check_away, "sending": check_sending,
    "settings": check_settings, "no data": check_no_data, "own ids": check_own_ids, "two weights": check_two_weights,
    "stuck settings": check_stuck_settings, "bundle fails": check_bundle_fails, "gone in a job": check_away_in_a_job,
    "stale empty": check_stale_empty, "polling": check_polling, "applied others": check_applied_others,
    "offline": check_offline, "asleep": check_asleep, "background": check_background, "dropped": check_dropped,
    "together": together(True), "together without locks": together(False), "failed read": check_failed_read, "unsaved": check_unsaved,
    "error answers": check_error_answers, "stuck version": check_stuck_version, "version in a send": check_version_in_send,
    "new version": check_new_version, "discard": check_discard, "no storage": check_no_storage, "old rows": check_old_rows,
    "order": check_order, **{f"race {seed}": race(seed) for seed in (1, 2, 3)},
}


async def run_one(name: str, browser: Any, python: str, folder: Path, shots: Path | None) -> list[str]:
    folder.mkdir()
    site = Site(python, folder)
    c = Check(name, browser, site, shots)
    try:
        await site.start()
        async with asyncio.timeout(CHECK_S):  # a promise of the page may never settle
            await CHECKS[name](c)
            await c.close()
    except Exception as err:  # noqa: BLE001 -- the other checks go on
        c.failures.append(f"{type(err).__name__}: {str(err)[:300]}")
    finally:
        await site.stop()
    return [f"{name}: {f}" for f in c.failures]


async def main(python: str, shots: Path | None, only: str) -> int:
    from playwright.async_api import Error, async_playwright

    names = [n for n in CHECKS if only in n]
    with tempfile.TemporaryDirectory(prefix="page-check-") as tmp:
        async with async_playwright() as pw:
            try:
                browser = await pw.chromium.launch(channel="chrome")
            except Error:
                browser = await pw.chromium.launch()
            try:
                found = await asyncio.gather(*(run_one(n, browser, python, Path(tmp) / str(i), shots)
                                               for i, n in enumerate(names)))
            finally:
                await browser.close()
    failures = [f for fs in found for f in fs]
    print("\n".join(failures) if failures else f"all checks passed ({len(names)})")
    return int(bool(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--python", default=sys.executable, help="interpreter that has pace, for the servers")
    parser.add_argument("--shots", type=Path, help="existing folder for the screenshots")
    parser.add_argument("--only", default="", help="run the checks with this text in their name")
    parser.add_argument("--serve", type=int, metavar="PORT", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve is not None:
        serve(args.serve)
    else:
        # not resolve(): that would leave the virtual environment
        sys.exit(asyncio.run(main(str(Path(args.python).absolute()), args.shots, args.only)))
