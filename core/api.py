"""Cross-platform API endpoints."""

from __future__ import annotations

import datetime  # ruff: ignore[typing-only-standard-library-import]
import hashlib
from typing import TYPE_CHECKING
from typing import Literal

from django.http import Http404
from django.http import HttpResponse
from django.urls import reverse
from django.utils.cache import get_conditional_response
from django.utils.http import http_date
from django.utils.http import quote_etag
from ninja import Schema
from pydantic import field_serializer

from chzzk.models import ChzzkCampaign
from core.base_url import build_absolute_uri
from kick.models import KickDropCampaign
from twitch.models import DropCampaign
from twitch.models import RewardCampaign

if TYPE_CHECKING:
    from django.http import HttpRequest

LatestDropPlatform = Literal["all", "twitch", "kick", "chzzk"]


class LatestDropSchema(Schema):
    """The most recently added drop or reward campaign across platforms."""

    platform: Literal["twitch", "kick", "chzzk"]
    kind: Literal["drop_campaign", "reward_campaign"]
    id: str
    name: str
    added_at: datetime.datetime
    starts_at: datetime.datetime | None = None
    ends_at: datetime.datetime | None = None
    game: str | None = None
    organization: str | None = None
    image_url: str = ""
    url: str = ""

    @field_serializer("added_at", "starts_at", "ends_at")
    def serialize_timestamps(
        self,
        value: datetime.datetime | None,
    ) -> str | None:
        """Keep full timestamp precision in the public API response.

        Returns:
            ISO 8601 timestamp string or None when no timestamp is set.
        """
        if value is None:
            return None
        return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _twitch_drop_candidate() -> LatestDropSchema | None:
    campaign = (
        DropCampaign.objects
        .select_related("game", "owner")
        .order_by("-added_at", "-pk")
        .first()
    )
    if campaign is None:
        return None
    return LatestDropSchema(
        platform="twitch",
        kind="drop_campaign",
        id=campaign.twitch_id,
        name=campaign.name,
        added_at=campaign.added_at,
        starts_at=campaign.start_at,
        ends_at=campaign.end_at,
        game=campaign.game.get_game_name if campaign.game else None,
        organization=campaign.owner.name if campaign.owner else None,
        image_url=campaign.listing_image_url,
        url=build_absolute_uri(
            reverse("twitch:campaign_detail", args=[campaign.twitch_id]),
        ),
    )


def _twitch_reward_candidate() -> LatestDropSchema | None:
    campaign = (
        RewardCampaign.objects
        .select_related("game")
        .order_by("-added_at", "-pk")
        .first()
    )
    if campaign is None:
        return None
    return LatestDropSchema(
        platform="twitch",
        kind="reward_campaign",
        id=campaign.twitch_id,
        name=campaign.name,
        added_at=campaign.added_at,
        starts_at=campaign.starts_at,
        ends_at=campaign.ends_at,
        game=campaign.game.get_game_name if campaign.game else None,
        organization=campaign.brand or None,
        image_url=campaign.image_best_url,
        url=build_absolute_uri(
            reverse("twitch:reward_campaign_detail", args=[campaign.twitch_id]),
        ),
    )


def _kick_candidate() -> LatestDropSchema | None:
    campaign = (
        KickDropCampaign.objects
        .select_related("category", "organization")
        .prefetch_related("rewards")
        .order_by("-added_at", "-pk")
        .first()
    )
    if campaign is None:
        return None
    return LatestDropSchema(
        platform="kick",
        kind="drop_campaign",
        id=campaign.kick_id,
        name=campaign.name,
        added_at=campaign.added_at,
        starts_at=campaign.starts_at,
        ends_at=campaign.ends_at,
        game=campaign.category.name if campaign.category else None,
        organization=campaign.organization.name if campaign.organization else None,
        image_url=campaign.image_url,
        url=build_absolute_uri(
            reverse("kick:campaign_detail", args=[campaign.kick_id]),
        ),
    )


def _chzzk_candidate() -> LatestDropSchema | None:
    campaign = (
        ChzzkCampaign.objects
        .exclude(state="TESTING")
        .order_by("-scraped_at", "-pk")
        .first()
    )
    if campaign is None:
        return None
    return LatestDropSchema(
        platform="chzzk",
        kind="drop_campaign",
        id=str(campaign.campaign_no),
        name=campaign.title,
        added_at=campaign.scraped_at,
        starts_at=campaign.start_date,
        ends_at=campaign.end_date,
        game=campaign.category_value or campaign.category_id or None,
        image_url=campaign.image_best_url,
        url=build_absolute_uri(
            reverse("chzzk:campaign_detail", args=[campaign.campaign_no]),
        ),
    )


def _etag_for(candidate: LatestDropSchema) -> str:
    """Build a strong ETag for a serialized latest-drop response.

    Returns:
        A quoted strong ETag value.
    """
    digest = hashlib.sha256(candidate.model_dump_json().encode()).hexdigest()
    return quote_etag(digest)


def latest_drop(
    request: HttpRequest,
    response: HttpResponse,
    platform: LatestDropPlatform = "all",
) -> LatestDropSchema | HttpResponse:
    """Return the most recently added campaign across all platforms.

    Twitch reward campaigns and Chzzk campaigns are included. Chzzk does not
    track a separate creation timestamp, so its last scrape time is used.

    The response includes ``ETag`` and ``Last-Modified`` headers. Conditional
    ``GET`` and ``HEAD`` requests with ``If-None-Match`` or
    ``If-Modified-Since`` return ``304 Not Modified`` without a body.

    Args:
        request: The incoming HTTP request.
        response: Temporal response used to attach headers on normal responses.
        platform: Optional platform filter, or ``all`` for every platform.

    Returns:
        The latest campaign and when it was added, or an empty ``HEAD`` /
        conditional response.

    Raises:
        Http404: If no matching campaigns have been added yet.
    """
    candidates: list[LatestDropSchema] = []
    if platform in {"all", "twitch"}:
        candidates.extend(
            candidate
            for candidate in (
                _twitch_drop_candidate(),
                _twitch_reward_candidate(),
            )
            if candidate is not None
        )
    if platform in {"all", "kick"}:
        kick_candidate = _kick_candidate()
        if kick_candidate is not None:
            candidates.append(kick_candidate)
    if platform in {"all", "chzzk"}:
        chzzk_candidate = _chzzk_candidate()
        if chzzk_candidate is not None:
            candidates.append(chzzk_candidate)

    if not candidates:
        msg = "No campaigns found"
        raise Http404(msg)

    latest = max(candidates, key=lambda candidate: candidate.added_at)
    etag = _etag_for(latest)
    last_modified = int(latest.added_at.timestamp())
    response.headers["ETag"] = etag
    response.headers["Last-Modified"] = http_date(last_modified)
    response.headers["Cache-Control"] = "public, max-age=60"

    conditional = get_conditional_response(
        request,
        etag=etag,
        last_modified=last_modified,
        response=response,
    )
    if conditional is not response:
        return conditional

    if request.method == "HEAD":
        return response

    return latest
