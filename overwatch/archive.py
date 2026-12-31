"""Shared queries and export data for the Overwatch archive and API."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db.models import F
from django.db.models import Prefetch
from django.http import Http404
from django.urls import reverse

from overwatch.display import campaign_display
from overwatch.display import summary as display_summary
from overwatch.models import OverwatchAsset
from overwatch.models import OverwatchSnapshot

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.db.models import QuerySet
    from django.http import HttpRequest


def filtered_snapshots(
    *,
    campaign: str | None = None,
    benefit: str | None = None,
) -> QuerySet[OverwatchSnapshot]:
    """Return matching captures in stable order, newest first."""
    rows = OverwatchSnapshot.objects.order_by("-captured_at", "-pk")
    if campaign:
        rows = rows.filter(twitch_campaigns__twitch_id=campaign)
    if benefit:
        rows = rows.filter(twitch_benefits__twitch_id=benefit)
    return rows.distinct()


def summaries(rows: QuerySet[OverwatchSnapshot]) -> QuerySet[OverwatchSnapshot]:
    """Return only metadata needed to list captures."""
    return rows.only("pk", "captured_at", "source_url").annotate(
        summary=F("content__summary"),
    )


def fill_missing_summaries(rows: Iterable[OverwatchSnapshot]) -> None:
    """Read the original document in one batch for legacy captures."""
    legacy = {row.pk: row for row in rows if not getattr(row, "summary", None)}
    if legacy:
        for pk, content in OverwatchSnapshot.objects.filter(
            pk__in=legacy,
        ).values_list("pk", "content"):
            legacy[pk].summary = display_summary(content or {})


def load_capture(
    rows: QuerySet[OverwatchSnapshot],
) -> tuple[OverwatchSnapshot, list[OverwatchAsset], dict]:
    """Return the first matching capture with rewards and downloadable files.

    Raises:
        Http404: If no capture matches the query.
    """
    snapshot = (
        rows
        .defer("html")
        .prefetch_related(
            Prefetch(
                "assets",
                queryset=OverwatchAsset.objects.prefetch_related(
                    "twitch_benefits",
                ).order_by("pk"),
            ),
            "twitch_campaigns",
            "twitch_benefits",
        )
        .first()
    )
    if snapshot is None:
        msg = "Overwatch snapshot not found"
        raise Http404(msg)
    assets = list(snapshot.assets.all())
    campaign = campaign_display(snapshot, assets)
    for group in campaign["groups"]:
        for reward in group["rewards"]:
            asset = reward["image"] or reward["video"]
            benefit_links = []
            if asset is not None:
                for benefit in benefits_for_asset(asset):
                    link = reverse("twitch:benefit_detail", args=[benefit.twitch_id])
                    benefit_links.append((link, f"benefit-{benefit.twitch_id}"))
            if benefit_links:
                reward["link"], reward["anchor"] = benefit_links[0]
    return snapshot, assets, campaign


def benefits_for_asset(asset: OverwatchAsset) -> list:
    """Return benefits linked to an asset, avoiding a query when prefetched."""
    cache = getattr(asset, "_prefetched_objects_cache", {})
    if "twitch_benefits" in cache:
        return list(cache["twitch_benefits"])
    return list(asset.twitch_benefits.all())


def campaign_ids(snapshot: OverwatchSnapshot) -> list[str]:
    """Return Twitch IDs of campaigns linked to this capture."""
    return sorted(campaign.twitch_id for campaign in snapshot.twitch_campaigns.all())


def _downloads(
    request: HttpRequest,
    assets: list[OverwatchAsset],
) -> dict[int, str | None]:
    return {
        asset.pk: request.build_absolute_uri(url)
        if (url := asset.download_url)
        else None
        for asset in assets
    }


def snapshot_payload(
    request: HttpRequest,
    snapshot: OverwatchSnapshot,
    assets: list[OverwatchAsset],
    campaign: dict,
) -> dict:
    """Return the same capture data for the API and downloadable JSON."""
    downloads = _downloads(request, assets)
    if hero := campaign["hero_image"]:
        campaign["hero_image"] = hero.url
    for group in campaign["groups"]:
        for reward in group["rewards"]:
            if reward.get("link"):
                reward["link"] = request.build_absolute_uri(reward["link"])
            for kind in ("image", "video"):
                asset = reward[kind]
                reward[kind] = asset.url if asset else None
                reward[f"{kind}_download"] = downloads[asset.pk] if asset else None
    return {
        "id": snapshot.pk,
        "web_url": request.build_absolute_uri(
            reverse("overwatch:detail", args=[snapshot.pk]),
        ),
        "captured_at": snapshot.captured_at.isoformat(),
        "source_url": snapshot.source_url,
        "archive_url": snapshot.archive_url or None,
        "html": request.build_absolute_uri(
            reverse("overwatch:html", args=[snapshot.pk]),
        ),
        "campaign_ids": campaign_ids(snapshot),
        "campaign": campaign,
        "files": [
            {
                "id": asset.pk,
                "url": asset.url,
                "content_type": asset.content_type,
                "download_source": asset.download_source,
                "download": downloads[asset.pk],
            }
            for asset in assets
        ],
    }
