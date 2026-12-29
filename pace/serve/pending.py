"""What the dashboard page sent: requests waiting for `pace requests apply`, recent outcomes, settings changes.

One file, `$PACE_HOME/dashboard/requests-pending.json`, saved before the page gets its answer. The page
sends again whatever got no answer, so every id is remembered: one that waits is not added twice, one that
is done gets its outcome. An id pushed out of the outcomes and sent again waits again, and the applied log
of `pace requests apply` answers "already applied".

Every change happens under the file's lock. `apply_settings` takes the diary's lock inside it; nothing may
take the two in the other order.
"""

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from pace import config, diary, store
from pace.envelope import PaceError
from pace.pagerequests import ID_PATTERN, OPS, check, cut_reason, press_time, valid_id

MAX_WAITING = 200
MAX_OUTCOMES = 50
MAX_SETTINGS_IDS = 50
#: Longest params (as JSON) kept with a refused request: valid ones are far shorter.
MAX_PARAMS_CHARS = 500
#: Longest press time kept.
MAX_AT_CHARS = 40
EMPTY: dict[str, Any] = {"waiting": [], "outcomes": [], "settings_ids": []}
#: Setting -> its diary profile key, its type and that type's JSON name.
SETTINGS: dict[str, tuple[str, type, str]] = {"weight_days": ("checkin.weight_days", int, "integer"),
                                              "gear": ("checkin.gear", bool, "boolean"),
                                              "units": ("units", str, "string")}
DEFAULT_SETTINGS: dict[str, Any] = {"weight_days": diary.WEIGHT_DAYS_DEFAULT, "gear": diary.GEAR_DEFAULT,
                                    "units": diary.UNIT_SYSTEMS[0]}


def path() -> Path:
    return config.PACE_HOME / "dashboard" / "requests-pending.json"


# --- the file -------------------------------------------------------------------------------

def _text(value: Any) -> bool:
    return value is None or isinstance(value, str)


def _waiting_ok(r: Any) -> bool:
    return (isinstance(r, dict) and valid_id(r.get("id")) and _text(r.get("at")) and r.get("op") in OPS
            and isinstance(r.get("params"), dict))


def _outcome_ok(r: Any) -> bool:
    return (isinstance(r, dict) and valid_id(r.get("id")) and _text(r.get("at"))
            and (r.get("op") is None or r["op"] in OPS) and isinstance(r.get("params"), dict)
            and r.get("status") in ("applied", "refused") and _text(r.get("reason")) and isinstance(r.get("time"), str))


def _list_of(rows: Any, ok: Any) -> bool:
    return isinstance(rows, list) and all(ok(r) for r in rows)


def load() -> dict[str, Any]:
    """The file's content, empty lists when there is none; a damaged file is PaceError(internal)."""
    data = store.load_json(path(), EMPTY, "dashboard requests")
    if (not _list_of(data.get("waiting"), _waiting_ok) or not _list_of(data.get("outcomes"), _outcome_ok)
            or not _list_of(data.get("settings_ids"), valid_id)
            or len({r["id"] for r in data["waiting"]}) != len(data["waiting"])):
        raise PaceError("internal", "dashboard requests have an unexpected shape",
                        hint=f"Inspect or move {path()}; pace never overwrites it.")
    return data


def _record(data: dict[str, Any], row: dict[str, Any], status: str, reason: str | None, now: datetime) -> None:
    """Add an outcome; the oldest beyond MAX_OUTCOMES go."""
    time = now.astimezone(timezone.utc).isoformat(timespec="seconds")
    data["outcomes"].append({**row, "status": status, "reason": reason, "time": time})
    del data["outcomes"][:-MAX_OUTCOMES]


# --- requests -------------------------------------------------------------------------------

def _kept_at(req: dict[str, Any]) -> str | None:
    """The press time as sent, when `requests apply` can order by it."""
    return req["at"] if press_time(req) is not None and req["at"].isascii() and len(req["at"]) <= MAX_AT_CHARS else None


def _kept_params(value: Any) -> dict[str, Any]:
    """The params of a refused request, or {} when the file or a browser could not hold them (NaN, a lone
    surrogate, too long)."""
    if not isinstance(value, dict):
        return {}
    try:
        text = json.dumps(value, allow_nan=False, ensure_ascii=False)
        text.encode()
    except (ValueError, RecursionError):
        return {}
    return value if len(text) <= MAX_PARAMS_CHARS else {}


def add(reqs: list[Any], today: date) -> list[dict[str, Any]]:
    """Save the presses the page sent; one {id, status, reason} each, status waiting, applied or refused.

    Items are untrusted JSON values. One without a valid id is refused with id null and not recorded.
    When too many would wait, PaceError(internal) and nothing is saved: the phone keeps its presses."""
    answers = []
    with store.locked(path()):
        data = load()
        waiting = {r["id"] for r in data["waiting"]}
        done = {r["id"]: r for r in data["outcomes"]}
        changed = False
        for req in reqs:
            rid = req.get("id") if isinstance(req, dict) and valid_id(req.get("id")) else None
            status, reason = "waiting", None
            if rid in done:
                status, reason = done[rid]["status"], done[rid]["reason"]
            elif rid is None or rid not in waiting:
                try:
                    op, params = check(req, today)
                except PaceError as err:
                    status, reason = "refused", cut_reason(err.message)
                    if rid is not None:
                        row = {"id": rid, "at": _kept_at(req), "op": req["op"] if req.get("op") in OPS else None,
                               "params": _kept_params(req.get("params"))}
                        _record(data, row, status, reason, datetime.now(timezone.utc))
                        done[rid] = data["outcomes"][-1]
                        changed = True
                else:
                    data["waiting"].append({"id": rid, "at": _kept_at(req), "op": op, "params": params})
                    waiting.add(rid)
                    changed = True
            answers.append({"id": rid, "status": status, "reason": reason})
        if len(data["waiting"]) > MAX_WAITING:
            raise PaceError("internal", f"the list of waiting requests is full ({MAX_WAITING})",
                            hint="Send them again once `pace requests apply` has run.")
        if changed:
            store.save_json(path(), data)
    return answers


def settle(results: list[dict[str, Any]], now: datetime) -> int:
    """Move the requests a `pace requests apply` run finished to the outcomes; how many were applied.

    `results` is that run's `data`. A failed request, and one the run did not know, keeps waiting."""
    finished = {r["id"]: r for r in results if r["status"] in ("applied", "refused")}
    with store.locked(path()):
        data = load()
        moved = [r for r in data["waiting"] if r["id"] in finished]
        if not moved:
            return 0
        data["waiting"] = [r for r in data["waiting"] if r["id"] not in finished]
        for row in moved:
            _record(data, row, finished[row["id"]]["status"], finished[row["id"]]["reason"], now)
        store.save_json(path(), data)
    return sum(finished[r["id"]]["status"] == "applied" for r in moved)


# --- settings -------------------------------------------------------------------------------

def settings() -> dict[str, Any]:
    """The coach settings of the diary, defaults where unset."""
    profile = diary.load()["profile"]
    stored = {**profile.get("checkin", {}), "units": profile.get("units", DEFAULT_SETTINGS["units"])}
    return {name: stored.get(name, default) for name, default in DEFAULT_SETTINGS.items()}


def _bad(message: str) -> PaceError:
    return PaceError("bad_args", message)


def _setting_values(change: Any) -> dict[str, str]:
    """Diary key -> the string `diary.set_profile` takes; ranges and names are left to it."""
    if not isinstance(change, dict):
        raise _bad(f"a settings change must be a JSON object, not {type(change).__name__}")
    if not valid_id(change.get("id")):
        raise _bad(f"id must match {ID_PATTERN}")
    fields = {k: v for k, v in change.items() if k not in ("id", "at")}
    if not fields or not fields.keys() <= SETTINGS.keys():
        raise _bad(f"a settings change takes id, at and one or more of {', '.join(SETTINGS)}")
    out = {}
    for name, value in fields.items():
        key, kind, json_name = SETTINGS[name]
        if type(value) is not kind:  # not isinstance: true is an int in Python
            raise _bad(f"{name} must be a JSON {json_name}")
        out[key] = str(value).lower() if kind is bool else str(value)
    return out


def apply_settings(change: Any) -> dict[str, Any]:
    """Write a settings change of the page, {id, at, weight_days?, gear?, units?}, to the diary, all of it or
    nothing; the settings after it. An id seen before changes nothing, so a repeat never undoes a later change.

    The id is saved last: a crash in between repeats the change, never loses it."""
    values = _setting_values(change)
    with store.locked(path()):
        data = load()
        if change["id"] not in data["settings_ids"]:
            with diary.transaction() as doc:
                for key, value in values.items():
                    diary.set_profile(doc, key, value)
            data["settings_ids"] = [*data["settings_ids"], change["id"]][-MAX_SETTINGS_IDS:]
            store.save_json(path(), data)
        return settings()
