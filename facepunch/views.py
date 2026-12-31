"""Browse archived Facepunch campaigns without executing the original page."""

from __future__ import annotations

import json
from io import BytesIO
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from django.db.models import Prefetch
from django.http import FileResponse
from django.http import Http404
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.shortcuts import render
from django.views.decorators.http import require_safe

from core.pagination import paginate
from facepunch.archive import fill_missing_summaries
from facepunch.archive import filtered_snapshots
from facepunch.archive import load_capture
from facepunch.archive import snapshot_payload
from facepunch.archive import summaries
from facepunch.display import visible_text
from facepunch.models import FacepunchAsset
from facepunch.models import FacepunchSnapshot
from facepunch.storage import preview_kind
from kick.models import KickDropCampaign
from twitch.models import DropCampaign

if TYPE_CHECKING:
    from typing import IO
    from typing import Any

    from django.http import HttpRequest
    from django.http import HttpResponse


@require_safe
def archive_list(request: HttpRequest) -> HttpResponse:
    """Return a paginated history, optionally for a specific campaign or reward."""
    filters = {
        name: request.GET.get(name)
        for name in ("platform", "campaign", "benefit", "reward")
    }
    if filters["platform"] not in {"kick", "twitch"}:
        filters["platform"] = None
    snapshots = filtered_snapshots(**filters)
    filtered = filters["campaign"] or filters["benefit"] or filters["reward"]
    if filtered:
        pagination = paginate(
            request,
            summaries(snapshots).prefetch_related(
                "kick_campaigns",
                "twitch_campaigns",
            ),
            per_page=50,
        )
        fill_missing_summaries(pagination.page)
        for snapshot in pagination.page:
            campaigns = (
                snapshot.kick_campaigns.all()
                if snapshot.platform == "kick"
                else snapshot.twitch_campaigns.all()
            )
            matches = [
                campaign
                for campaign in campaigns
                if not filters["campaign"]
                or (
                    campaign.kick_id
                    if snapshot.platform == "kick"
                    else campaign.twitch_id
                )
                == filters["campaign"]
            ]
            snapshot.linked_campaign_name = matches[0].name if len(matches) == 1 else ""
    else:
        rows = list(
            summaries(snapshots).prefetch_related(
                Prefetch(
                    "kick_campaigns",
                    queryset=KickDropCampaign.objects.only("pk", "kick_id", "name"),
                ),
                Prefetch(
                    "twitch_campaigns",
                    queryset=DropCampaign.objects.only("pk", "twitch_id", "name"),
                ),
            ),
        )
        fill_missing_summaries(rows)
        groups = {}
        for snapshot in rows:
            campaigns = (
                [
                    ("kick", campaign.kick_id, campaign.name)
                    for campaign in snapshot.kick_campaigns.all()
                ]
                if snapshot.platform == "kick"
                else [
                    ("twitch", campaign.twitch_id, campaign.name)
                    for campaign in snapshot.twitch_campaigns.all()
                ]
            )
            for platform, campaign_id, name in campaigns or [
                (snapshot.platform, f"unlinked:{snapshot.pk}", ""),
            ]:
                key = (platform, campaign_id)
                if key not in groups:
                    groups[key] = {
                        "snapshot": snapshot,
                        "count": 0,
                        "campaign_id": key[1] if campaigns else "",
                        "campaign_name": name,
                    }
                groups[key]["count"] += 1
        pagination = paginate(request, list(groups.values()), per_page=50)
    query = urlencode({key: value for key, value in filters.items() if value})
    return render(
        request,
        "facepunch/list.html",
        {
            "pagination": pagination,
            "page_obj": pagination.page,
            "platform": filters["platform"],
            "filtered": filtered,
            "grouped": not filtered,
            "api_query": f"?{query}" if query else "",
            "page_title": "Facepunch campaign archive",
        },
    )


@require_safe
def archive_detail(request: HttpRequest, pk: int) -> HttpResponse:
    """Return campaign metrics, reward previews and links to the original files."""
    snapshot, assets, campaign = load_capture(FacepunchSnapshot.objects.filter(pk=pk))
    linked = list(
        snapshot.kick_campaigns.all()
        if snapshot.platform == "kick"
        else snapshot.twitch_campaigns.all(),
    )
    if not campaign["title"] and len(linked) == 1:
        campaign["title"] = linked[0].name
    return render(
        request,
        "facepunch/detail.html",
        {
            "snapshot": snapshot,
            "assets": assets,
            "text_fragments": visible_text(snapshot.content),
            "campaign": campaign,
            "page_title": campaign["title"]
            or f"{snapshot.platform.title()} Facepunch capture",
        },
    )


def _attachment(file: IO[Any], filename: str) -> FileResponse:
    response = FileResponse(
        file,
        filename=filename,
        as_attachment=True,
        content_type="application/octet-stream",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response


@require_safe
def archive_html(request: HttpRequest, pk: int) -> FileResponse:
    """Return the raw HTML as an attachment, never as an inline document."""
    snapshot = get_object_or_404(
        FacepunchSnapshot.objects.only("html", "platform", "captured_at"),
        pk=pk,
    )
    filename = f"facepunch-{snapshot.platform}-{snapshot.captured_at:%Y%m%d%H%M%S}.html"
    return _attachment(BytesIO(snapshot.html), filename)


@require_safe
def archive_data(request: HttpRequest, pk: int) -> FileResponse:
    """Return the captured counters, reward metadata and file manifest together."""
    snapshot, assets, campaign = load_capture(FacepunchSnapshot.objects.filter(pk=pk))
    data = snapshot_payload(request, snapshot, assets, campaign)
    filename = f"facepunch-{snapshot.platform}-{snapshot.captured_at:%Y%m%d%H%M%S}.json"
    return _attachment(
        BytesIO(json.dumps(data, ensure_ascii=False, indent=2).encode()),
        filename,
    )


@require_safe
def archive_asset(
    request: HttpRequest,
    pk: int,
    asset_id: int,
) -> FileResponse | HttpResponseRedirect:
    """Return a source attachment or redirect older media links to the media server.

    Raises:
        Http404: For unavailable or missing files.
    """
    asset = get_object_or_404(FacepunchAsset, snapshot_id=pk, pk=asset_id)
    if not asset.file or asset.error:
        raise Http404
    if preview_kind(asset):
        return HttpResponseRedirect(asset.file.url)
    try:
        file = asset.file.open("rb")
    except FileNotFoundError as exc:
        raise Http404 from exc
    return _attachment(file, asset.download_name)
