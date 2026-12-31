"""Shared queries and export data for the archive pages and the v1 API."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from django.db.models import F
from django.db.models import Prefetch
from django.db.models import Q
from django.http import Http404
from django.urls import reverse

from facepunch.display import campaign_display
from facepunch.display import campaign_summary
from facepunch.display import normalized_name
from facepunch.links import twitch_item_id
from facepunch.models import FacepunchAsset
from facepunch.models import FacepunchSnapshot

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.db.models import QuerySet
    from django.http import HttpRequest


def filtered_snapshots(
    *,
    platform: str | None = None,
    campaign: str | None = None,
    benefit: str | None = None,
    reward: str | None = None,
) -> QuerySet[FacepunchSnapshot]:
    """Return matching captures in stable order, newest first."""
    rows = FacepunchSnapshot.objects.order_by("-captured_at", "-pk")
    if platform:
        rows = rows.filter(platform=platform)
    if campaign:
        rows = rows.filter(
            Q(platform="kick", kick_campaigns__kick_id=campaign)
            | Q(platform="twitch", twitch_campaigns__twitch_id=campaign),
        )
    if benefit:
        rows = rows.filter(platform="twitch", twitch_benefits__twitch_id=benefit)
    if reward:
        rows = rows.filter(platform="kick", kick_rewards__kick_id=reward)
    return rows


def summaries(rows: QuerySet[FacepunchSnapshot]) -> QuerySet[FacepunchSnapshot]:
    """Return only the metadata needed to list captures."""
    return rows.only("pk", "platform", "captured_at").annotate(
        summary=F("content__summary"),
    )


def fill_missing_summaries(rows: Iterable[FacepunchSnapshot]) -> None:
    """Read the original document in one batch for legacy captures on this page."""
    legacy = {row.pk: row for row in rows if not row.summary}
    if legacy:
        for pk, tree in FacepunchSnapshot.objects.filter(pk__in=legacy).values_list(
            "pk",
            "content",
        ):
            legacy[pk].summary = campaign_summary(tree)


def _reward_links(snapshot: FacepunchSnapshot) -> dict[str, tuple[str, str]]:
    links = {}
    for reward in snapshot.kick_rewards.all():
        anchor = f"reward-{reward.kick_id}"
        link = reverse(
            "kick:campaign_detail",
            args=[reward.campaign.kick_id],
            fragment=anchor,
        )
        links[normalized_name(reward.name)] = (link, anchor)
    for benefit in snapshot.twitch_benefits.all():
        link = reverse("twitch:benefit_detail", args=[benefit.twitch_id])
        anchor = f"benefit-{benefit.twitch_id}"
        links[normalized_name(benefit.name)] = (link, anchor)
        if item_id := twitch_item_id(benefit.twitch_id):
            links[f"item:{item_id}"] = (link, anchor)
    return links


def load_capture(
    rows: QuerySet[FacepunchSnapshot],
) -> tuple[FacepunchSnapshot, list[FacepunchAsset], dict]:
    """Return the first matching capture with rewards and downloadable files.

    Raises:
        Http404: If no capture matches the request.
    """
    snapshot = (
        rows
        .defer("html")
        .prefetch_related(
            Prefetch("assets", queryset=FacepunchAsset.objects.order_by("pk")),
            "kick_campaigns",
            "twitch_campaigns",
            "kick_rewards__campaign",
            "twitch_benefits",
        )
        .first()
    )
    if snapshot is None:
        msg = "Facepunch snapshot not found"
        raise Http404(msg)
    assets = list(snapshot.assets.all())
    campaign = campaign_display(snapshot, assets)
    links = _reward_links(snapshot)
    for group in campaign["groups"]:
        for reward in group["rewards"]:
            match = links.get(f"item:{reward['item_id']}") or links.get(
                normalized_name(reward["name"]),
            )
            reward["link"], reward["anchor"] = match or (None, None)
    return snapshot, assets, campaign


def _number(value: str) -> int | None:
    digits = re.sub(r"[,\s.]", "", value)
    return int(digits) if digits.isdecimal() and len(digits) <= 20 else None


def campaign_ids(snapshot: FacepunchSnapshot) -> list[str]:
    """Return platform IDs of campaigns linked to this capture."""
    ids = [campaign.kick_id for campaign in snapshot.kick_campaigns.all()]
    ids.extend(campaign.twitch_id for campaign in snapshot.twitch_campaigns.all())
    return sorted(ids)


def numeric_metrics(metrics: list[dict[str, str]]) -> list[dict]:
    """Return JSON numbers for the archive's formatted counters."""
    return [
        {"label": metric["label"], "value": _number(metric["value"])}
        for metric in metrics
    ]


def snapshot_payload(
    request: HttpRequest,
    snapshot: FacepunchSnapshot,
    assets: list[FacepunchAsset],
    campaign: dict,
) -> dict:
    """Return the same capture data for the API and downloadable JSON."""
    pk = snapshot.pk
    downloads = {
        asset.pk: request.build_absolute_uri(url)
        if (url := asset.download_url)
        else None
        for asset in assets
    }
    if hero := campaign["hero_image"]:
        campaign["hero_image"] = hero.url
    campaign["metrics"] = numeric_metrics(campaign["metrics"])
    for group in campaign["groups"]:
        for reward in group["rewards"]:
            reward["claimed"] = _number(reward["claimed"])
            if reward.get("link"):
                reward["link"] = request.build_absolute_uri(reward["link"])
            for kind in ("image", "video"):
                asset = reward[kind]
                reward[kind] = asset.url if asset else None
                reward[f"{kind}_download"] = downloads[asset.pk] if asset else None
    return {
        "id": pk,
        "web_url": request.build_absolute_uri(reverse("facepunch:detail", args=[pk])),
        "platform": snapshot.platform,
        "captured_at": snapshot.captured_at.isoformat(),
        "source_url": snapshot.source_url,
        "archive_url": snapshot.archive_url or None,
        "html": request.build_absolute_uri(reverse("facepunch:html", args=[pk])),
        "campaign_ids": campaign_ids(snapshot),
        "campaign": campaign,
        "drop_stats": snapshot.content.get("drop_stats"),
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
