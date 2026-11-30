from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest

from core.campaign_timing import campaign_timing_stats
from core.campaign_timing import format_minutes
from core.campaign_timing import format_minutes_range


def test_format_minutes_uses_hours_once_there_is_an_hour() -> None:
    """Minute counts should be compact without a trailing watch suffix."""
    assert format_minutes(45) == "45m"
    assert format_minutes(60) == "1h"
    assert format_minutes(90) == "1h 30m"
    assert format_minutes(360) == "6h"


def test_format_minutes_range_handles_equal_and_different_values() -> None:
    """A range uses hours and has no 'watch' suffix."""
    assert format_minutes_range(360, 360) == "6h"
    assert format_minutes_range(60, 360) == "1h-6h"
    assert format_minutes_range(90, 360) == "1h 30m-6h"


def test_campaign_timing_stats_handles_empty_history() -> None:
    """Empty campaign history returns no dates or average."""
    assert campaign_timing_stats([]) == (None, None)


def test_campaign_timing_stats_returns_last_end_and_average_gap() -> None:
    """Average gaps are measured between separate campaign periods."""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    campaigns = [
        (start, start + timedelta(days=2)),
        (start + timedelta(days=10), start + timedelta(days=12)),
        (start + timedelta(days=30), start + timedelta(days=32)),
    ]

    last_end, average_gap = campaign_timing_stats(campaigns)

    assert last_end == start + timedelta(days=32)
    assert average_gap == pytest.approx(13.0)


def test_campaign_timing_stats_ignores_concurrent_campaigns() -> None:
    """Campaigns running at the same time count as one active period."""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    campaigns = [
        (start, start + timedelta(days=2)),
        (start + timedelta(minutes=10), start + timedelta(days=2)),
        (start + timedelta(minutes=20), start + timedelta(days=2)),
        (start + timedelta(days=30), start + timedelta(days=32)),
    ]

    last_end, average_gap = campaign_timing_stats(campaigns)

    assert last_end == start + timedelta(days=32)
    assert average_gap == pytest.approx(28.0)


def test_campaign_timing_stats_merges_overlapping_campaigns() -> None:
    """A rolling event with overlapping campaigns is one period."""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    campaigns = [
        (start, start + timedelta(days=10)),
        (start + timedelta(days=3), start + timedelta(days=20)),
        (start + timedelta(days=20), start + timedelta(days=25)),
        (start + timedelta(days=40), start + timedelta(days=45)),
    ]

    last_end, average_gap = campaign_timing_stats(campaigns)

    assert last_end == start + timedelta(days=45)
    assert average_gap == pytest.approx(15.0)


def test_campaign_timing_stats_ignores_campaigns_without_dates() -> None:
    """Campaigns missing a start or end cannot form a period."""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    campaigns = [
        (start, None),
        (None, start + timedelta(days=2)),
        (start + timedelta(days=10), start + timedelta(days=12)),
    ]

    last_end, average_gap = campaign_timing_stats(campaigns)

    assert last_end == start + timedelta(days=12)
    assert average_gap is None


def test_campaign_timing_stats_needs_two_periods_for_average() -> None:
    """A single campaign has no interval to average."""
    start = datetime(2026, 1, 1, tzinfo=UTC)

    last_end, average_gap = campaign_timing_stats([
        (start, start + timedelta(days=2)),
    ])

    assert last_end == start + timedelta(days=2)
    assert average_gap is None
