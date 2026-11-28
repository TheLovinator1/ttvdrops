from __future__ import annotations

import itertools
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import datetime
    from collections.abc import Iterable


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
