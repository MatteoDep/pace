"""pace.serve.pending: no press lost, applied twice or shown as applied when it was not."""

import json
import threading
from datetime import date, datetime, timedelta, timezone

import pytest

from pace import diary, store
from pace import pagerequests as pr
from pace.envelope import PaceError
from pace.serve import pending

TODAY = date(2026, 12, 29)
NOW = datetime(2026, 12, 29, 9, 30, tzinfo=timezone(timedelta(hours=1)))
REQ = {"id": "r1", "version": 1, "at": "2026-12-29T08:00:00.000Z", "op": "effort.set",
       "params": {"activity_id": 12345678901, "rpe": 6}}
ROW = {k: REQ[k] for k in ("id", "at", "op", "params")}
WAITS = {"id": "r1", "status": "waiting", "reason": None}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr("pace.config.PACE_HOME", tmp_path)
    return tmp_path


def _req(rid, **over):
    return {**REQ, "id": rid, **over}


def _result(rid, status, reason=None):
    return {"id": rid, "version": None, "op": "effort.set", "status": status, "code": None, "reason": reason, "did": []}


def _ids(rows):
    return [r["id"] for r in rows]


def test_add_survives_a_restart(home):
    assert pending.add([REQ], TODAY) == [WAITS]
    assert pending.path() == home / "dashboard" / "requests-pending.json"
    assert pending.load() == {"waiting": [ROW], "outcomes": [], "settings_ids": []}
    assert pending.path().stat().st_mode & 0o777 == 0o600


def test_repeated_id_while_waiting_is_kept_once(home):
    pending.add([REQ], TODAY)
    assert pending.add([REQ, REQ, _req("r2"), _req("r2")], TODAY) == [WAITS, WAITS, {**WAITS, "id": "r2"}, {**WAITS, "id": "r2"}]
    assert _ids(pending.load()["waiting"]) == ["r1", "r2"]


def test_repeat_after_applied_returns_the_outcome(home):
    pending.add([REQ], TODAY)
    assert pending.settle([_result("r1", "applied")], NOW) == 1
    assert pending.add([REQ], TODAY) == [{"id": "r1", "status": "applied", "reason": None}]
    assert pending.load()["waiting"] == []
    assert pending.load()["outcomes"] == [{**ROW, "status": "applied", "reason": None, "time": "2026-12-29T08:30:00+00:00"}]


def test_repeat_after_refused_returns_the_reason(home):
    pending.add([REQ], TODAY)
    assert pending.settle([_result("r1", "refused", "no such activity")], NOW) == 0
    assert pending.add([REQ], TODAY) == [{"id": "r1", "status": "refused", "reason": "no such activity"}]
    assert pending.load()["waiting"] == []


@pytest.mark.parametrize("status", ["failed", "planned"])
def test_failed_stays_waiting(home, status):
    pending.add([REQ], TODAY)
    before = pending.path().read_bytes()
    assert pending.settle([_result("r1", status, "no answer"), _result("other", "applied"), _result(None, "refused")], NOW) == 0
    assert pending.path().read_bytes() == before


def test_request_added_during_a_run_is_not_lost(home):
    pending.add([REQ], TODAY)
    pending.add([_req("r2")], TODAY)
    assert pending.settle([_result("r1", "applied")], NOW) == 1
    assert _ids(pending.load()["waiting"]) == ["r2"] and _ids(pending.load()["outcomes"]) == ["r1"]


def test_concurrent_adds_and_settles_lose_nothing(home):
    pending.add([_req(f"old{i}") for i in range(20)], TODAY)
    jobs = [threading.Thread(target=pending.add, args=([_req(f"new{i}")], TODAY)) for i in range(20)]
    jobs += [threading.Thread(target=pending.settle, args=([_result(f"old{i}", "applied")], NOW)) for i in range(20)]
    for j in jobs:
        j.start()
    for j in jobs:
        j.join()
    doc = pending.load()
    assert sorted(_ids(doc["waiting"])) == sorted(f"new{i}" for i in range(20))
    assert sorted(_ids(doc["outcomes"])) == sorted(f"old{i}" for i in range(20))


def test_newest_outcomes_are_kept(home):
    reqs = [_req(f"r{i}") for i in range(60)]
    pending.add(reqs, TODAY)
    assert pending.settle([_result(r["id"], "applied") for r in reqs], NOW) == 60
    assert _ids(pending.load()["outcomes"]) == [f"r{i}" for i in range(10, 60)]


def test_bad_request_is_refused_and_good_one_kept(home):
    bad = _req("bad", params={"activity_id": 12345678901, "rpe": 11})
    first = pending.add([bad, REQ], TODAY)
    assert first[0]["status"] == "refused" and "rpe" in first[0]["reason"] and first[1] == WAITS
    [out] = pending.load()["outcomes"]
    assert out["id"] == "bad" and out["params"] == bad["params"] and datetime.fromisoformat(out["time"]).tzinfo
    assert _ids(pending.load()["waiting"]) == ["r1"]
    assert pending.add([bad], TODAY) == first[:1]


@pytest.mark.parametrize("item", [None, 1, "x", [], {}, {**REQ, "id": None}, {**REQ, "id": ["r1"]}, {**REQ, "id": "a b"},
                                  {**REQ, "id": "r1\n"}])
def test_item_without_a_valid_id_is_refused_and_not_recorded(home, item):
    res = pending.add([item, REQ], TODAY)
    assert (res[0]["id"], res[0]["status"]) == (None, "refused") and res[0]["reason"] and res[1] == WAITS
    assert pending.load() == {"waiting": [ROW], "outcomes": [], "settings_ids": []}


@pytest.mark.parametrize("over", [
    {"op": ["effort.set"]}, {"op": "\ud800"}, {"params": None}, {"params": [1]}, {"params": {"\ud800": 1}},
    {"params": {"activity_id": float("nan")}}, {"params": {"x" * 5000: "y" * 5000}}, {"params": {"a": float("inf")}},
    {"params": {str(i): i for i in range(500)}},
])
def test_hostile_values_are_refused_and_leave_a_plain_file(home, over):
    res = pending.add([_req("bad", at={"x": 1}, **over), REQ], TODAY)
    assert [r["status"] for r in res] == ["refused", "waiting"] and len(res[0]["reason"]) <= 300

    def no_constant(name):
        raise AssertionError(f"{name} is not JSON for a browser")

    json.loads(pending.path().read_text(), parse_constant=no_constant)
    [out] = pending.load()["outcomes"]
    assert out["at"] is None and len(json.dumps(out)) < 2000


@pytest.mark.parametrize("at", [5, None, "x", "2026-12-29T08:00:00", "2026-12-29T08:00:00." + "1" * 5000 + "Z"])
def test_unusable_press_time_does_not_refuse(home, at):
    assert pending.add([_req("r1", at=at)], TODAY) == [WAITS]
    assert pending.load()["waiting"][0]["at"] is None


def test_what_waits_passes_the_check_of_requests_apply(home):
    reqs = [REQ, _req("w", op="weight.add", params={"kg": 70, "date": "2026-12-29"}),
            _req("s", op="shoe.set", params={"activity_id": 1, "gear_uuid": " " + "AB" * 16})]
    pending.add(reqs, TODAY)
    assert [pr.check(r, TODAY) for r in pending.load()["waiting"]] == [pr.check(r, TODAY) for r in reqs]


def test_full_saves_nothing_and_still_answers_known_ids(home):
    pending.add([_req(f"r{i}") for i in range(199)], TODAY)
    before = pending.path().read_bytes()
    with pytest.raises(PaceError, match="full") as err:
        pending.add([_req("a"), _req("b"), _req("bad", op="x")], TODAY)
    assert err.value.code == "internal" and pending.path().read_bytes() == before
    assert pending.add([_req("a")], TODAY)[0]["status"] == "waiting"
    assert pending.add([REQ, _req("bad", op="x")], TODAY)[0] == WAITS


OUT = {**ROW, "status": "applied", "reason": None, "time": "2026-12-29T08:30:00+00:00"}


def _doc(**over):
    return json.dumps({"waiting": [], "outcomes": [], "settings_ids": [], **over})


@pytest.mark.parametrize("content", [
    "", "{torn", "[]", "{}", "[" * 200000, _doc(waiting={}), _doc(waiting=[1]), _doc(waiting=[{**ROW, "id": "a b"}]),
    _doc(waiting=[{"id": "r1"}]), _doc(waiting=[{**ROW, "params": 1}]), _doc(waiting=[{**ROW, "op": "x"}]),
    _doc(waiting=[ROW, ROW]), _doc(outcomes=[ROW]), _doc(outcomes=[{**OUT, "status": "failed"}]),
    _doc(outcomes=[{**OUT, "time": None}]), _doc(outcomes=[{**OUT, "reason": 1}]), _doc(settings_ids=[1]),
    _doc(settings_ids=None),
])
def test_damaged_file_is_never_overwritten(home, content):
    pending.path().parent.mkdir()
    pending.path().write_text(content)
    for call in (pending.load, lambda: pending.add([REQ], TODAY), lambda: pending.settle([_result("r1", "applied")], NOW),
                 lambda: pending.apply_settings({"id": "s1", "gear": True})):
        with pytest.raises(PaceError) as err:
            call()
        assert err.value.code == "internal"
        assert pending.path().read_text() == content
    assert pending.settings() == {"weight_days": 7, "gear": False, "units": "metric"}


# --- settings ---------------------------------------------------------------------------------

def test_settings_are_saved_as_the_diary_would(home):
    assert pending.settings() == {"weight_days": 7, "gear": False, "units": "metric"}
    after = pending.apply_settings({"id": "s1", "at": REQ["at"], "weight_days": 0, "gear": True, "units": "imperial"})
    assert after == pending.settings() == {"weight_days": 0, "gear": True, "units": "imperial"}
    profile = diary.load()["profile"]
    assert profile["checkin"] == {"weight_days": 0, "gear": True} and profile["units"] == "imperial"
    assert pending.apply_settings({"id": "s2", "gear": False}) == {"weight_days": 0, "gear": False, "units": "imperial"}


def test_settings_change_repeated_later_is_ignored(home):
    pending.apply_settings({"id": "s1", "weight_days": 3})
    with diary.transaction() as data:
        diary.set_profile(data, "checkin.weight_days", "14")
    assert pending.apply_settings({"id": "s1", "weight_days": 3})["weight_days"] == 14
    assert pending.settings()["weight_days"] == 14


def test_last_settings_ids_are_kept(home):
    for i in range(52):
        pending.apply_settings({"id": f"s{i}", "gear": True})
    assert pending.load()["settings_ids"] == [f"s{i}" for i in range(2, 52)]


@pytest.mark.parametrize("bad", [
    {"weight_days": True}, {"weight_days": 91}, {"weight_days": -1}, {"weight_days": 7.0}, {"weight_days": "7"},
    {"gear": "true"}, {"gear": 1}, {"gear": None}, {"units": "x"}, {"units": ""}, {"units": 1}, {"goal": "x"}, {},
    {"id": None, "gear": True}, {"id": "a b", "gear": True}, {"gear": True, "weight_days": 91},
    {"gear": True, "goal": "x"},
])
def test_bad_settings_change_nothing(home, bad):
    pending.apply_settings({"id": "s1", "weight_days": 3})
    before = diary.diary_path().read_bytes(), pending.path().read_bytes()
    with pytest.raises(PaceError) as err:
        pending.apply_settings({"id": "s2", **bad})
    assert err.value.code == "bad_args"
    assert (diary.diary_path().read_bytes(), pending.path().read_bytes()) == before


@pytest.mark.parametrize("change", [None, [], "x"])
def test_settings_change_must_be_an_object(home, change):
    with pytest.raises(PaceError) as err:
        pending.apply_settings(change)
    assert err.value.code == "bad_args"


def test_settings_change_not_saved_can_be_sent_again(home, monkeypatch):
    """The id is recorded last: a diary that could not be written must not make the retry look done."""
    real = store.save_json

    def broken(path, data, sort_keys=True):
        if path == diary.diary_path():
            raise OSError("disk full")
        real(path, data, sort_keys)

    monkeypatch.setattr(store, "save_json", broken)
    with pytest.raises(OSError):
        pending.apply_settings({"id": "s1", "gear": True})
    monkeypatch.setattr(store, "save_json", real)
    assert pending.load()["settings_ids"] == []
    assert pending.apply_settings({"id": "s1", "gear": True})["gear"] is True
