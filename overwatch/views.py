"""Browse archived Overwatch rewards guides without executing the original page."""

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

from core.base_url import build_absolute_uri
from core.pagination import paginate
from core.seo import truncate_description
from core.seo import truncate_title
from overwatch.archive import fill_missing_summaries
from overwatch.archive import filtered_snapshots
from overwatch.archive import load_capture
from overwatch.archive import snapshot_payload
from overwatch.archive import summaries
from overwatch.models import OverwatchAsset
from overwatch.models import OverwatchSnapshot
from overwatch.storage import preview_kind
from twitch.models import DropCampaign

if TYPE_CHECKING:
    from typing import IO
    from typing import Any

    from django.http import HttpRequest
    from django.http import HttpResponse


@require_safe
def archive_list(request: HttpRequest) -> HttpResponse:
    """Return a paginated capture history, optionally filtered by campaign or reward."""
    filters = {name: request.GET.get(name) for name in ("campaign", "benefit")}
    snapshots = filtered_snapshots(**filters)
    filtered = bool(filters["campaign"] or filters["benefit"])
    pagination = paginate(
        request,
        summaries(snapshots).prefetch_related(
            Prefetch(
                "twitch_campaigns",
                queryset=DropCampaign.objects.only("pk", "twitch_id", "name"),
            ),
        ),
        per_page=50,
    )
    fill_missing_summaries(pagination.page)
    for snapshot in pagination.page:
        campaigns = list(snapshot.twitch_campaigns.all())
        matches = [
            campaign
            for campaign in campaigns
            if not filters["campaign"] or campaign.twitch_id == filters["campaign"]
        ]
        snapshot.linked_campaign_name = matches[0].name if len(matches) == 1 else ""
    query = urlencode({key: value for key, value in filters.items() if value})
    return render(
        request,
        "overwatch/list.html",
        {
            "pagination": pagination,
            "page_obj": pagination.page,
            "filters": filters,
            "filtered": filtered,
            "api_query": f"?{query}" if query else "",
            "robots_directive": "noindex, nofollow",
            "page_title": "Overwatch rewards archive",
        },
    )


@require_safe
def archive_detail(request: HttpRequest, pk: int) -> HttpResponse:
    """Return reward groups, FAQ and links to original files."""
    snapshot, assets, campaign = load_capture(
        OverwatchSnapshot.objects.filter(pk=pk),
    )
    linked = list(snapshot.twitch_campaigns.all())
    if not campaign["title"] and len(linked) == 1:
        campaign["title"] = linked[0].name
    title = campaign["title"] or "Overwatch rewards capture"
    description = truncate_description(
        f"Explore {title}: archived Overwatch esports rewards, artwork, "
        "watch requirements and frequently asked questions.",
    )
    hero = campaign.get("hero_image")
    return render(
        request,
        "overwatch/detail.html",
        {
            "snapshot": snapshot,
            "assets": assets,
            "campaign": campaign,
            "robots_directive": "noindex, nofollow",
            "page_title": truncate_title(title),
            "page_description": description,
            "page_url": build_absolute_uri(request.path),
            "page_image": build_absolute_uri(hero.file.url)
            if hero and hero.file
            else None,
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
        OverwatchSnapshot.objects.only("html", "captured_at"),
        pk=pk,
    )
    filename = f"overwatch-{snapshot.captured_at:%Y%m%d%H%M%S}.html"
    return _attachment(BytesIO(snapshot.html), filename)


@require_safe
def archive_data(request: HttpRequest, pk: int) -> FileResponse:
    """Return the captured guide content and file manifest together."""
    snapshot, assets, campaign = load_capture(
        OverwatchSnapshot.objects.filter(pk=pk),
    )
    data = snapshot_payload(request, snapshot, assets, campaign)
    filename = f"overwatch-{snapshot.captured_at:%Y%m%d%H%M%S}.json"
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
    """Return a source attachment or redirect media links to the media server.

    Raises:
        Http404: If the asset is missing, failed to download, or is unavailable.
    """
    asset = get_object_or_404(OverwatchAsset, snapshot_id=pk, pk=asset_id)
    if not asset.file or asset.error:
        raise Http404
    if preview_kind(asset):
        return HttpResponseRedirect(asset.file.url)
    try:
        file = asset.file.open("rb")
    except FileNotFoundError as exc:
        raise Http404 from exc
    return _attachment(file, asset.download_name)
