"""Tests for Twitch utility helpers."""

from __future__ import annotations

import datetime
from unittest.mock import MagicMock

from core.campaign_timing import is_ending_soon
from twitch.utils import merge_display_names
from twitch.utils import prefer_display_name
from twitch.utils import save_file_field


def test_merge_display_names_keeps_localized_and_latin_names() -> None:
    """Localized display names and their login should both be retained."""
    assert merge_display_names(None, "象先輩", "zousenpai") == [
        "象先輩",
        "zousenpai",
    ]


def test_merge_display_names_upgrades_lowercase_spelling() -> None:
    """A later capitalized spelling should replace an all-lowercase entry."""
    assert merge_display_names(["ztockerstein"], "Ztockerstein") == [
        "Ztockerstein",
    ]


def test_merge_display_names_does_not_duplicate_case_variants() -> None:
    """Case-only variants should collapse to one entry."""
    assert merge_display_names(
        ["Ztockerstein"],
        "ztockerstein",
    ) == ["Ztockerstein"]


def test_prefer_display_name_keeps_non_latin_name() -> None:
    """A login fallback must not replace an uncased display name."""
    assert prefer_display_name("象先輩", "zousenpai", "zousenpai") == "象先輩"


def test_prefer_display_name_accepts_real_change() -> None:
    """A different, non-login display name should still update."""
    assert prefer_display_name("象先輩", "先輩", "zousenpai") == "先輩"


def test_is_ending_soon_uses_relative_window_for_long_campaigns() -> None:
    """A 48-hour campaign should not be ending soon with 24 hours left."""
    now = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    start = now - datetime.timedelta(hours=24)
    end = now + datetime.timedelta(hours=24)

    assert is_ending_soon(start, end, now) is False
    assert (
        is_ending_soon(
            now - datetime.timedelta(hours=40),
            now + datetime.timedelta(hours=8),
            now,
        )
        is True
    )


def test_is_ending_soon_scales_down_for_short_campaigns() -> None:
    """A 10-hour campaign becomes orange in its final 2 hours."""
    now = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    start = now - datetime.timedelta(hours=7)

    assert is_ending_soon(start, now + datetime.timedelta(hours=3), now) is False
    assert is_ending_soon(start, now + datetime.timedelta(hours=1), now) is True


def test_is_ending_soon_falls_back_to_24_hours_without_start() -> None:
    """Without a start timestamp, use the fixed 24-hour fallback window."""
    now = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)

    assert is_ending_soon(None, now + datetime.timedelta(hours=12), now) is True
    assert is_ending_soon(None, now + datetime.timedelta(hours=30), now) is False


def test_save_file_field_only_updates_the_file_field() -> None:
    """Saving a file must not persist unrelated stale model fields."""
    file_field = MagicMock()
    file_field.field.name = "box_art_file"

    save_file_field(file_field, "box-art.jpg", MagicMock())

    file_field.save.assert_called_once()
    assert file_field.save.call_args.kwargs["save"] is False
    file_field.instance.save.assert_called_once_with(
        update_fields=["box_art_file"],
    )
