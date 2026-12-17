"""Same-ride rule: is a Garmin activity row the same ride as a source ride."""

from datetime import UTC, datetime, timedelta

from pace.sync.source import SourceActivity

MIN_SPAN_S = 60.0  # shorter spans count as this long
MAX_SPAN_S = 7 * 86400.0  # longer (or negative, or not finite) durations are garbled
OVERLAP = 0.5  # share of the longer span that must overlap


def garmin_span(row: dict) -> tuple[datetime, float] | None:
    """Start (aware UTC) and duration in seconds of a Garmin row, or None when either is missing or garbled."""
    try:
        start = datetime.strptime(row["startTimeGMT"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
        duration = float(row["duration"])
    except (KeyError, TypeError, ValueError):
        return None
    if not 0 <= duration <= MAX_SPAN_S:  # also rejects NaN
        return None
    return start, max(duration, MIN_SPAN_S)


def find_match(ride: SourceActivity, rows: list[dict]) -> dict | None:
    """The row with the largest overlap that is at least OVERLAP of the longer span, or None."""
    r_dur = max(ride.duration_s, MIN_SPAN_S)
    r_end = ride.start + timedelta(seconds=r_dur)
    best: dict | None = None
    best_overlap = 0.0
    for row in rows:
        span = garmin_span(row)
        if span is None:
            continue
        start, dur = span
        end = start + timedelta(seconds=dur)
        overlap = (min(r_end, end) - max(ride.start, start)).total_seconds()
        if overlap >= OVERLAP * max(r_dur, dur) and overlap > best_overlap:
            best, best_overlap = row, overlap
    return best
