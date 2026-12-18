"""Helpers for aligning imported history events with source-file timestamps."""

from __future__ import annotations

import re
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from twitch.models import Channel
from twitch.models import DropBenefit
from twitch.models import DropBenefitEdge
from twitch.models import DropCampaign
from twitch.models import DropCampaignAllowedChannel
from twitch.models import Game
from twitch.models import GameOwner
from twitch.models import Organization
from twitch.models import Reward
from twitch.models import RewardCampaign
from twitch.models import TimeBasedDrop

if TYPE_CHECKING:
    from typing import Any

    from django.db.models import Model
    from pghistory.models import Context

TRACKED_MODELS: tuple[type[Model], ...] = (
    Organization,
    Game,
    Channel,
    DropCampaign,
    TimeBasedDrop,
    DropBenefit,
    DropBenefitEdge,
    RewardCampaign,
    Reward,
    DropCampaignAllowedChannel,
    GameOwner,
)


def parse_filename_timestamp(file_path: Path) -> datetime | None:
    """Parse the timestamp embedded in a response filename.

    Args:
        file_path: Path to the JSON response file.

    Returns:
        A UTC datetime, or None when the filename has no timestamp.
    """
    timestamp_pattern: re.Pattern[str] = re.compile(
        r"(?P<date>\d{8})T(?P<time>\d{6})(?:_(?P<fraction>\d+))?",
    )
    match = timestamp_pattern.search(file_path.stem)
    if match is None:
        return None

    fraction: str = (match.group("fraction") or "0")[:6].ljust(6, "0")
    raw_timestamp: str = f"{match.group('date')}{match.group('time')}.{fraction}"
    try:
        parsed: datetime = datetime.strptime(  # ruff:ignore[call-datetime-strptime-without-zone]
            raw_timestamp,
            "%Y%m%d%H%M%S.%f",
        )
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC)


def parse_context_timestamp(metadata: dict[str, Any]) -> datetime | None:
    """Read a source timestamp from context metadata or its source filename.

    Args:
        metadata: ``pghistory`` context metadata.

    Returns:
        The parsed timestamp, or None when the context has no usable timestamp.
    """
    raw_timestamp: str = str(metadata.get("source_timestamp") or "")
    if raw_timestamp:
        try:
            parsed: datetime = datetime.fromisoformat(
                raw_timestamp,
            )
        except ValueError:
            pass
        else:
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)

    source_file: str = str(metadata.get("source_file") or "")
    if source_file:
        return parse_filename_timestamp(Path(source_file))
    return None


def backdate_context_events(context: Context, timestamp: datetime) -> int:
    """Set pgh_created_at on every event attached to a history context.

    Args:
        context: The history context for one source file.
        timestamp: Timestamp parsed from the source filename.

    Returns:
        Number of event rows updated.
    """
    updated: int = 0
    for model in TRACKED_MODELS:
        event_model = getattr(model, "pgh_event_model", None)
        if event_model is None:
            continue
        updated += event_model.objects.filter(pgh_context_id=context.id).update(
            pgh_created_at=timestamp,
        )
    return updated
