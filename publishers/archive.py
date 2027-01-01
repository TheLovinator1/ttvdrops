"""Read stored captures without loading large raw documents or calling publishers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db.models import Count
from django.db.models import Prefetch
from django.db.models.functions import Length
from django.shortcuts import get_object_or_404
from django.urls import reverse

from publishers.models import Asset
from publishers.models import Snapshot

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from django.http import HttpRequest


def snapshots(
    *,
    publisher: str = "",
    twitch: str = "",
    kick: str = "",
    chzzk: int | None = None,
) -> QuerySet[Snapshot]:
    """Filter the archive by publisher and platform IDs using the saved links.

    Returns:
        The matching archived records and their public metadata.
    """
    rows = Snapshot.objects.defer("raw_json", "html", "content")
    if publisher:
        rows = rows.filter(publisher=publisher)
    if twitch:
        rows = rows.filter(twitch_campaigns__twitch_id=twitch)
    if kick:
        rows = rows.filter(kick_campaigns__kick_id=kick)
    if chzzk is not None:
        rows = rows.filter(chzzk_campaigns__campaign_no=chzzk)
    return rows.annotate(file_count=Count("assets", distinct=True))


def detail(pk: int) -> Snapshot:
    """Load one revision with all its campaign links and reward artwork.

    Returns:
        The matching archived records and their public metadata.
    """
    assets = Asset.objects.prefetch_related(
        "twitch_benefits",
        "kick_rewards",
        "chzzk_rewards__campaign",
    )
    return get_object_or_404(
        Snapshot.objects
        .defer("raw_json", "html")
        .annotate(json_length=Length("raw_json"), html_length=Length("html"))
        .prefetch_related(
            "twitch_campaigns",
            "kick_campaigns",
            "chzzk_campaigns",
            Prefetch("assets", queryset=assets),
        ),
        pk=pk,
    )


def campaigns(snapshot: Snapshot) -> list[dict]:
    """Return public identifiers and links for the three platform models."""
    result = []
    for platform, field, label in (
        ("twitch", "twitch_id", "name"),
        ("kick", "kick_id", "name"),
        ("chzzk", "campaign_no", "title"),
    ):
        for campaign in getattr(snapshot, f"{platform}_campaigns").all():
            identifier = getattr(campaign, field)
            result.append({
                "platform": platform,
                "id": str(identifier),
                "title": getattr(campaign, label),
                "url": reverse(f"{platform}:campaign_detail", args=[identifier]),
            })
    return result


def summary(request: HttpRequest, snapshot: Snapshot) -> dict:
    """Return metadata and links shared by index entries and full captures."""
    return {
        "id": snapshot.pk,
        "publisher": snapshot.publisher,
        "article_id": snapshot.article_id,
        "locale": snapshot.locale,
        "source_url": snapshot.source_url,
        "title": snapshot.title,
        "captured_at": snapshot.captured_at.isoformat(),
        "published_at": snapshot.published_at.isoformat()
        if snapshot.published_at
        else None,
        "revised_at": snapshot.revised_at.isoformat() if snapshot.revised_at else None,
        "web_url": request.build_absolute_uri(
            reverse("publishers:detail", args=[snapshot.pk]),
        ),
        "api_url": request.build_absolute_uri(
            reverse("api-v1:publishers-api-v1_get_snapshot", args=[snapshot.pk]),
        ),
    }


def payload(request: HttpRequest, snapshot: Snapshot) -> dict:
    """Serialize a single revision, including original media and failure states.

    Returns:
        The matching archived records and their public metadata.
    """
    assets = []
    for asset in snapshot.assets.all():
        url = asset.download_url
        assets.append({
            "id": asset.pk,
            "url": asset.url,
            "role": asset.role,
            "caption": asset.caption,
            "download": request.build_absolute_uri(url) if url else None,
            "content_type": asset.content_type,
            "sha256": asset.sha256,
            "size": asset.size,
            "width": asset.width,
            "height": asset.height,
            "final_url": asset.final_url,
            "download_source": asset.download_source,
            "downloaded_at": asset.downloaded_at.isoformat()
            if asset.downloaded_at
            else None,
            "error": asset.error,
            "twitch_benefits": [item.twitch_id for item in asset.twitch_benefits.all()],
            "kick_rewards": [item.kick_id for item in asset.kick_rewards.all()],
            "chzzk_rewards": [
                {"campaign": item.campaign.campaign_no, "reward": item.reward_no}
                for item in asset.chzzk_rewards.all()
            ],
        })
    return {
        **summary(request, snapshot),
        "aliases": snapshot.aliases,
        "final_url": snapshot.final_url,
        "body_url": snapshot.body_url,
        "archive_url": snapshot.archive_url,
        "source_json": request.build_absolute_uri(
            reverse("publishers:source", args=[snapshot.pk]),
        )
        if snapshot.json_length
        else None,
        "html": request.build_absolute_uri(
            reverse("publishers:html", args=[snapshot.pk]),
        )
        if snapshot.html_length
        else None,
        "content": snapshot.content,
        "assets": assets,
        "campaigns": [
            {**item, "url": request.build_absolute_uri(item["url"])}
            for item in campaigns(snapshot)
        ],
    }
