"""Link preserved Overwatch reward groups to Twitch campaigns and benefits."""

from __future__ import annotations

from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import time
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Q

from overwatch.display import normalized_tokens
from overwatch.display import watch_minutes
from twitch.models import DropBenefit
from twitch.models import DropCampaign

if TYPE_CHECKING:
    from collections.abc import Iterable
    from collections.abc import Iterator

    from django.db.models import Manager
    from django.db.models import QuerySet

    from overwatch.models import OverwatchSnapshot


def _overwatch_game_q() -> Q:
    return (
        Q(game__name__iexact="Overwatch")
        | Q(game__display_name__iexact="Overwatch")
        | Q(game__slug__iexact="overwatch")
        | Q(game__slug__iexact="overwatch-2")
    )


def _is_subsequence(short: list[str], long: list[str]) -> bool:
    if len(short) > len(long):
        return False
    iterator = iter(long)
    return all(token in iterator for token in short)


def reward_matches_benefit(
    reward: dict,
    benefit: DropBenefit,
    required_minutes: int | None = None,
) -> bool:
    """Return whether a guide reward safely identifies a Twitch benefit."""
    guide = normalized_tokens(reward.get("name", ""))
    twitch = normalized_tokens(benefit.name)
    if not guide or not twitch:
        return False
    names_match = (
        guide == twitch
        or _is_subsequence(guide, twitch)
        or _is_subsequence(twitch, guide)
    )
    if not names_match:
        return False
    guide_minutes = watch_minutes(reward.get("watch_time", ""))
    return not (
        guide_minutes is not None
        and required_minutes is not None
        and guide_minutes != required_minutes
    )


def _campaign_benefits(campaign: DropCampaign) -> list[tuple[DropBenefit, int | None]]:
    seen: set[int] = set()
    rows: list[tuple[DropBenefit, int | None]] = []
    for drop in campaign.time_based_drops.all():
        for benefit in drop.benefits.all():
            if benefit.pk in seen:
                continue
            seen.add(benefit.pk)
            rows.append((benefit, drop.required_minutes_watched))
    return rows


def _group_dates(group: dict) -> tuple[date, date] | None:
    try:
        starts_on = date.fromisoformat(group.get("starts_on", ""))
        ends_on = date.fromisoformat(group.get("ends_on", ""))
    except ValueError:
        return None
    return starts_on, ends_on


def _groups_for_campaign(
    content: dict,
    campaign: DropCampaign,
    *,
    manual: bool,
) -> list[dict]:
    groups = content.get("groups", [])
    if manual and (campaign.start_at is None or campaign.end_at is None):
        return list(groups)
    if campaign.start_at is None or campaign.end_at is None:
        return []
    campaign_start = campaign.start_at.astimezone(UTC).date()
    campaign_end = campaign.end_at.astimezone(UTC).date()
    overlapping = []
    for group in groups:
        bounds = _group_dates(group)
        if bounds is None:
            continue
        starts_on, ends_on = bounds
        if campaign_start <= ends_on and campaign_end >= starts_on:
            overlapping.append(group)
    if manual and not overlapping:
        return list(groups)
    return overlapping


def _twitch_candidates(
    content: dict,
    campaign_id: str,
) -> Iterator[DropCampaign]:
    campaigns = DropCampaign.objects.prefetch_related(
        "time_based_drops__benefits",
    )
    if campaign_id:
        yield from campaigns.filter(twitch_id=campaign_id)
        return
    campaigns = campaigns.filter(_overwatch_game_q())
    bounds = [
        bound
        for group in content.get("groups", [])
        if (bound := _group_dates(group)) is not None
    ]
    if not bounds:
        return
    starts_on = min(bound[0] for bound in bounds)
    ends_on = max(bound[1] for bound in bounds)
    yield from campaigns.filter(
        start_at__lte=datetime.combine(ends_on, time.max, tzinfo=UTC),
        end_at__gte=datetime.combine(starts_on, time.min, tzinfo=UTC),
    )


def unlinked_with_candidates(
    snapshots: QuerySet[OverwatchSnapshot],
) -> QuerySet[OverwatchSnapshot]:
    """Return captures without a linked campaign for a later reconciliation."""
    return snapshots.filter(twitch_campaigns=None)


def recent_captures(
    snapshots: Manager[OverwatchSnapshot],
    rewards: Iterable[object] = (),
) -> list[OverwatchSnapshot]:
    """Return the latest capture and one older result to indicate more history."""
    del rewards
    return list(snapshots.only("pk", "captured_at")[:2])


@transaction.atomic
def match_campaigns(snapshot: OverwatchSnapshot, campaign_id: str = "") -> int:
    """Link reward groups by campaign dates, watch time and reward names.

    Returns:
        Number of campaigns linked or explicitly selected.
    """
    content = snapshot.content or {}
    assets_by_url = {asset.url: asset for asset in snapshot.assets.all()}
    matched = 0
    for campaign in _twitch_candidates(content, campaign_id):
        benefits = _campaign_benefits(campaign)
        groups = _groups_for_campaign(content, campaign, manual=bool(campaign_id))
        matches: list[tuple[DropBenefit, dict]] = []
        for group in groups:
            for reward in group.get("rewards", []):
                for benefit, minutes in benefits:
                    if reward_matches_benefit(reward, benefit, minutes):
                        matches.append((benefit, reward))
        if not matches and not campaign_id:
            continue
        snapshot.twitch_campaigns.add(campaign)
        if matches:
            matched_benefits = list(
                {benefit.pk: benefit for benefit, _ in matches}.values(),
            )
            snapshot.twitch_benefits.add(*matched_benefits)
            for benefit, reward in matches:
                if asset := assets_by_url.get(reward.get("image_url", "")):
                    asset.twitch_benefits.add(benefit)
        matched += 1
    return matched
