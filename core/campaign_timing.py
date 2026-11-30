from __future__ import annotations

import itertools
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import datetime
    from collections.abc import Iterable


def format_minutes(minutes: int) -> str:
    """Format a raw minute count as a compact human duration.

    Args:
        minutes: Number of minutes.

    Returns:
        A string like ``45m``, ``6h`` or ``1h 30m``.
    """
    hours, remaining_minutes = divmod(int(minutes), 60)
    if hours:
        return f"{hours}h {remaining_minutes}m" if remaining_minutes else f"{hours}h"
    return f"{minutes}m"


def format_minutes_range(minimum: int, maximum: int) -> str:
    """Format a minimum/maximum minute range without a trailing suffix.

    Args:
        minimum: Shortest required watch time in minutes.
        maximum: Longest required watch time in minutes.

    Returns:
        A string like ``1h``, ``1h-6h`` or ``1h 30m-6h``.
    """
    if minimum == maximum:
        return format_minutes(minimum)
    return f"{format_minutes(minimum)}-{format_minutes(maximum)}"


def campaign_timing_stats(
    campaigns: Iterable[tuple[datetime.datetime | None, datetime.datetime | None]],
) -> tuple[datetime.datetime | None, float | None]:
    """Return the last campaign end and the average gap between campaign periods.

    Overlapping campaigns are merged into a single active period first, because
    one event usually launches several campaigns that run at the same time (one
    per reward). The average gap is the idle time between the end of one period
    and the start of the next, so it answers "how long do we usually wait
    between campaign periods?".

    Campaigns without a start or end date cannot be merged and are ignored for
    the average, but still count towards the last end date.

    Returns:
        A tuple of (last campaign end, average idle days between periods).
    """
    ends: list[datetime.datetime] = []
    periods: list[tuple[datetime.datetime, datetime.datetime]] = []

    for start, end in campaigns:
        if end is not None:
            ends.append(end)
        if start is not None and end is not None and end >= start:
            periods.append((start, end))

    last_end: datetime.datetime | None = max(ends) if ends else None

    merged: list[list[datetime.datetime]] = []
    for start, end in sorted(periods):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])

    if len(merged) < 2:
        return last_end, None

    total_gap_seconds: float = sum(
        (later_start - earlier_end).total_seconds()
        for (_, earlier_end), (later_start, _) in itertools.pairwise(merged)
    )
    average_gap_days: float = total_gap_seconds / (len(merged) - 1) / 86400

    return last_end, average_gap_days
