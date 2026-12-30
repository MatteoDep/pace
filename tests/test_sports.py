"""Garmin activity type keys -> session sport families."""

import pytest

from pace.sports import PUSHABLE, SESSION_SPORTS, UNTRACKED, activity_seconds, family


@pytest.mark.parametrize("key,expected", [
    ("running", "running"), ("treadmill_running", "running"), ("trail_running", "running"),
    ("cycling", "cycling"), ("indoor_cycling", "cycling"), ("e_bike_mountain", "cycling"),
    ("e_bike_fitness", "cycling"), ("lap_swimming", "swimming"), ("walking", "walking"),
    ("hiking", "hiking"), ("strength_training", "strength"), ("yoga", "mobility"),
    ("skate_skiing_ws", "other"), ("cross_country_skiing_ws", "other"), ("indoor_cardio", "other"),
    ("surfing_v2", "other"), (None, "other"), ("unknown_thing", "other"),
])
def test_family(key, expected) -> None:
    assert family(key) == expected


def test_groups_are_consistent() -> None:
    assert set(PUSHABLE) | set(UNTRACKED) == set(SESSION_SPORTS)
    assert not set(PUSHABLE) & set(UNTRACKED)


def test_family_accepts_type_dict() -> None:
    assert family({"typeKey": "trail_running", "typeId": 6}) == "running"
    assert family({"typeKey": "indoor_cycling"}) == "cycling"
    assert family({}) == "other" and family({"typeKey": None}) == "other"


@pytest.mark.parametrize(("type_", "values", "seconds"), [
    ("virtual_ride", {"duration": 3000.0, "movingDuration": 900.0}, 3000.0),
    ({"typeKey": "virtual_ride"}, {"duration": 3000.0, "movingDuration": 900.0}, 3000.0),
    ("virtual_ride", {"duration": None, "movingDuration": 900.0}, 900.0),
    ("cycling", {"duration": 3000.0, "movingDuration": 900.0}, 900.0),
    ("virtual_run", {"duration": 3000.0, "movingDuration": 900.0}, 900.0),
    ("indoor_cycling", {"duration": 3000.0, "movingDuration": 0.0}, 3000.0),
    (None, {"duration": 3000.0, "movingDuration": 900.0}, 900.0),
    ("virtual_ride", {}, 0),
])
def test_activity_seconds(type_, values, seconds) -> None:
    assert activity_seconds(values, type_) == seconds
