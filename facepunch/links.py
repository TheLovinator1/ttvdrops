"""Tie preserved reward names to platform records without changing platform data."""

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Exists
from django.db.models import F
from django.db.models import OuterRef
from django.db.models import Q

from facepunch.display import claimed_count
from facepunch.display import class_text
from facepunch.display import find_class
from facepunch.display import has_class
from facepunch.display import media_urls
from facepunch.display import nodes
from facepunch.display import normalized_name
from facepunch.display import reward_item_id
from facepunch.display import visible_text
from kick.models import KickDropCampaign
from twitch.models import DropBenefit
from twitch.models import DropCampaign

if TYPE_CHECKING:
    from collections.abc import Iterable
    from collections.abc import Mapping
    from datetime import datetime

    from django.db.models import Manager
    from django.db.models import QuerySet

    from facepunch.models import FacepunchAsset
    from facepunch.models import FacepunchSnapshot
    from kick.models import KickReward


def twitch_item_id(twitch_id: str) -> str:
    """Return the Rust item number embedded in Twitch's custom benefit ID."""
    _, marker, item_id = twitch_id.rpartition("_CUSTOM_ID_")
    return item_id if marker and item_id.isdecimal() else ""


def _cards(tree: dict) -> tuple[dict[str, dict], dict[str, dict | None]]:
    items = {}
    names: dict[str, dict | None] = {}
    for card in nodes(tree):
        if not has_class(card, "drop-box"):
            continue
        if item_id := reward_item_id(card):
            items[item_id] = card
        if name := normalized_name(class_text(card, "drop-type")):
            # Ambiguous labels can only be resolved by ID.
            names[name] = card if name not in names else None
    return items, names


def _lookup[T](
    reward: KickReward | DropBenefit,
    items: Mapping[str, T],
    names: Mapping[str, T | None],
) -> T | None:
    if (
        items
        and isinstance(reward, DropBenefit)
        and (item_id := twitch_item_id(reward.twitch_id))
    ):
        return items.get(item_id)
    return names.get(normalized_name(reward.name))


def claim_index(tree: dict) -> dict[str, dict[str, str]]:
    """Return compact counts so campaign pages can skip the full archived document."""
    items, names = _cards(tree)
    stats = tree.get("drop_stats", {})
    return {
        "items": {key: claimed_count(card, stats) for key, card in items.items()},
        "names": {
            key: claimed_count(card, stats) for key, card in names.items() if card
        },
    }


def recent_captures(
    snapshots: Manager[FacepunchSnapshot],
    rewards: Iterable[KickReward | DropBenefit],
) -> list[FacepunchSnapshot]:
    """Return the latest capture and one older result to indicate more history.

    Use the same card matching rules for the video and its archived claim count.
    """
    recent = list(
        snapshots.only("pk", "captured_at").annotate(claims=F("content__claims"))[:2],
    )
    if recent:
        # Older imports still have the original document, without the index.
        counts = recent[0].claims or claim_index(recent[0].content)
        for reward in rewards:
            reward.facepunch_claimed = (
                _lookup(reward, counts["items"], counts["names"]) or ""
            )
    return recent


class _RewardMatcher:
    """Match one card at a time so rewards never share an unrelated video."""

    def __init__(self, snapshot: FacepunchSnapshot) -> None:
        self.snapshot = snapshot
        self.by_id, self.by_name = _cards(snapshot.content)
        if not self.by_name and not self.by_id:
            # Older pages sometimes have only text labels, without drop boxes.
            self.by_name = {
                normalized_name(text): {} for text in visible_text(snapshot.content)
            }

    @cached_property
    def assets(self) -> dict[str, FacepunchAsset]:
        """The manifest, including downloads waiting for a retry."""
        return {
            asset.url: asset
            for asset in self.snapshot.assets.only("url", "snapshot_id")
        }

    def matches(self, reward: KickReward | DropBenefit) -> bool:
        """Return whether the reward matches a card, linking its own video sources."""
        card = _lookup(reward, self.by_id, self.by_name)
        if card is None:
            return False
        body = find_class(card, "drop-box-body") or card
        for url in media_urls(body, "video", self.snapshot.source_url):
            if asset := self.assets.get(url):
                if isinstance(reward, DropBenefit):
                    asset.twitch_benefits.add(reward)
                else:
                    asset.kick_rewards.add(reward)
        return True


def _kick_candidates(
    captured_at: datetime | OuterRef,
    campaign_id: str,
) -> QuerySet[KickDropCampaign]:
    campaigns = KickDropCampaign.objects.prefetch_related("rewards")
    if campaign_id:
        return campaigns.filter(kick_id=campaign_id)
    return campaigns.filter(
        Q(category__name__iexact="Rust") | Q(category__slug__iexact="rust"),
        starts_at__lte=captured_at,
        ends_at__gte=captured_at,
    )


def _twitch_candidates(
    captured_at: datetime | OuterRef,
    campaign_id: str,
) -> QuerySet[DropCampaign]:
    campaigns = DropCampaign.objects.prefetch_related("time_based_drops__benefits")
    if campaign_id:
        return campaigns.filter(twitch_id=campaign_id)
    return campaigns.filter(
        Q(game__name__iexact="Rust")
        | Q(game__display_name__iexact="Rust")
        | Q(game__slug__iexact="rust"),
        start_at__lte=captured_at,
        end_at__gte=captured_at,
    )


def unlinked_with_candidates(
    snapshots: QuerySet[FacepunchSnapshot],
) -> QuerySet[FacepunchSnapshot]:
    """Return only unlinked captures within a known Rust campaign window.

    Most historical pages may predate the platform imports. Let the database
    skip them without loading their document trees on every scheduled recheck.
    """
    at = OuterRef("captured_at")
    return snapshots.filter(
        (Q(platform="kick", kick_campaigns=None) & Exists(_kick_candidates(at, "")))
        | (
            Q(platform="twitch", twitch_campaigns=None)
            & Exists(_twitch_candidates(at, ""))
        ),
    )


@transaction.atomic
def match_campaigns(snapshot: FacepunchSnapshot, campaign_id: str = "") -> int:
    """Link matching Rust rewards or honor an explicit platform campaign ID.

    Returns:
        The number of campaigns matched. Manual links survive later automatic passes.
    """
    matcher = _RewardMatcher(snapshot)
    matched = 0
    if snapshot.platform == "kick":
        for campaign in _kick_candidates(snapshot.captured_at, campaign_id):
            rewards = [r for r in campaign.rewards.all() if matcher.matches(r)]
            if rewards or campaign_id:
                snapshot.kick_campaigns.add(campaign)
                snapshot.kick_rewards.add(*rewards)
                matched += 1
    else:
        for campaign in _twitch_candidates(snapshot.captured_at, campaign_id):
            benefits = [
                benefit
                for drop in campaign.time_based_drops.all()
                for benefit in drop.benefits.all()
                if matcher.matches(benefit)
            ]
            if benefits or campaign_id:
                snapshot.twitch_campaigns.add(campaign)
                snapshot.twitch_benefits.add(*benefits)
                matched += 1
    return matched
