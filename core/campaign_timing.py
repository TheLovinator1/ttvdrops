from __future__ import annotations

import itertools
from datetime import timedelta
from typing import TYPE_CHECKING

from django.utils import timezone

if TYPE_CHECKING:
    import datetime
    from collections.abc import Iterable

ENDING_SOON_FRACTION = 0.2
ENDING_SOON_FALLBACK = timedelta(hours=24)


def is_ending_soon(
    start_at: datetime.datetime | None,
    end_at: datetime.datetime | None,
    now: datetime.datetime | None = None,
) -> bool:
    """Return True when a campaign is in the final part of its run.

    The warning window scales with the campaign duration: the last 20% of the
    campaign is considered ending soon. When no usable start date is available,
    a fixed 24-hour fallback is used.

    Args:
        start_at: Datetime when the campaign started.
        end_at: Datetime when the campaign ends.
        now: Optional timestamp used instead of the current time.

    Returns:
        True when the campaign has not ended and is inside its warning window.
    """
    if end_at is None:
        return False
    current = now or timezone.now()
    if current >= end_at:
        return False
    if start_at is not None and current < start_at:
        return False
    if start_at is None or end_at <= start_at:
        return end_at - current <= ENDING_SOON_FALLBACK
    return end_at - current <= (end_at - start_at) * ENDING_SOON_FRACTION


def campaign_time_left_badge(
    start_at: datetime.datetime | None,
    end_at: datetime.datetime | None,
    now: datetime.datetime | None = None,
) -> tuple[str, str]:
    """Return a compact time-left label and optional status class.

    Args:
        start_at: Datetime when the campaign started.
        end_at: Datetime when the campaign ends.
        now: Optional timestamp used instead of the current time.

    Returns:
        A tuple of ``(label, class_name)`` such as ``("5d left", "")``,
        ``("4h left", "status-ending-soon")``, or ``("Ended", "status-expired")``.
    """
    if end_at is None:
        return "", ""
    current = now or timezone.now()
    if start_at is not None and current < start_at:
        delta = start_at - current
        if delta.days:
            return f"Starts in {delta.days}d", ""
        if delta.seconds >= 3600:
            return f"Starts in {delta.seconds // 3600}h", ""
        return f"Starts in {max(delta.seconds // 60, 1)}m", ""
    if current > end_at:
        return "Ended", "status-expired"
    delta = end_at - current
    badge_class = (
        "status-ending-soon" if is_ending_soon(start_at, end_at, current) else ""
    )
    if delta.days:
        return f"{delta.days}d left", badge_class
    if delta.seconds >= 3600:
        return f"{delta.seconds // 3600}h left", badge_class
    return f"{max(delta.seconds // 60, 1)}m left", badge_class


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
