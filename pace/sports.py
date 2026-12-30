"""Sport families: Garmin activity type keys grouped into the sports a plan session can have."""

SESSION_SPORTS = ("running", "cycling", "swimming", "walking", "hiking", "strength", "mobility", "other")
PUSHABLE = ("running", "cycling", "swimming", "walking", "hiking")
UNTRACKED = ("strength", "mobility", "other")  # past unmatched -> "unconfirmed", not "missed"

_FAMILIES = {
    "running": ("running", "treadmill_running", "trail_running", "track_running", "indoor_running",
                "virtual_run", "street_running", "ultra_run"),
    "cycling": ("cycling", "indoor_cycling", "road_biking", "mountain_biking", "gravel_cycling", "virtual_ride"),
    "swimming": ("lap_swimming", "open_water_swimming"),
    "walking": ("walking",),
    "hiking": ("hiking",),
    "strength": ("strength_training",),
    "mobility": ("yoga", "pilates", "breathwork"),
}
_BY_KEY = {key: fam for fam, keys in _FAMILIES.items() for key in keys}


def family(type_key: "str | dict | None") -> str:
    """Garmin type key, or an `activityType` dict holding `typeKey`, -> one of SESSION_SPORTS (`other` if unknown)."""
    if isinstance(type_key, dict):
        type_key = type_key.get("typeKey")
    if not isinstance(type_key, str):
        return "other"
    if type_key.startswith("e_bike_"):
        return "cycling"
    return _BY_KEY.get(type_key, "other")


def activity_seconds(values: dict, type_key: "str | dict | None") -> float:
    """How long an activity counts: moving time when above 0, else total time (`duration`); 0 when both are missing.

    A virtual ride counts its total time: Garmin's moving time can be minutes for an hour's ride (seen with MyWhoosh),
    apparently because it only covers the laps in the uploaded file.
    """
    if isinstance(type_key, dict):
        type_key = type_key.get("typeKey")
    moving, total = values.get("movingDuration") or 0, values.get("duration") or 0
    if type_key == "virtual_ride":
        return total or moving
    return moving if moving > 0 else total
