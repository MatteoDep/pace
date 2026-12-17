from datetime import UTC, datetime

from pace.sync.match import find_match
from pace.sync.source import SourceActivity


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
    rows = [
        {"activityId": 1000000001, "startTimeGMT": None, "duration": 3600},
        {"activityId": 1000000002, "startTimeGMT": "garbage", "duration": 3600},
        {"activityId": 1000000003, "startTimeGMT": "2026-12-15 16:52:56"},
        {"activityId": 1000000004, "startTimeGMT": "2026-12-15 16:52:56", "duration": "x"},
    ]
    assert find_match(ride(), rows) is None


def test_short_recording_inside_a_ride_does_not_hide_it():
    assert find_match(ride(), [row(1000000001, "2026-12-15 17:10:00", 300)]) is None


def test_zero_duration_ride_uses_a_minute():
    assert find_match(ride(dur=0), [row(1000000001, "2026-12-15 16:53:00", 60)])
    assert find_match(ride(dur=0), [row(1000000001, "2026-12-15 16:53:20", 3600)]) is None


def test_absurd_durations_are_skipped():
    rows = [row(1000000001, "2026-12-15 16:52:56", d) for d in (1e30, -5, float("inf"))]
    assert find_match(ride(), rows) is None
