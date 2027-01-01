"""Server-rendered publisher archive with inert source downloads."""

from __future__ import annotations

import json
from html import unescape
from io import BytesIO
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from django.db.models import Count
from django.db.models import OuterRef
from django.db.models import Subquery
from django.http import FileResponse
from django.http import Http404
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_safe

from core.base_url import build_absolute_uri
from core.pagination import build_canonical_url
from core.pagination import paginate
from core.seo import truncate_description
from core.seo import truncate_title
from publishers.archive import campaigns
from publishers.archive import detail
from publishers.archive import payload
from publishers.archive import snapshots
from publishers.dashboard import game_cards
from publishers.dashboard import game_snapshot_ids
from publishers.extract.common import timestamp
from publishers.models import Asset
from publishers.models import PublisherStorage
from publishers.models import Snapshot
from publishers.sources import Publisher

if TYPE_CHECKING:
    from typing import IO
    from typing import Any

    from django.http import HttpRequest
    from django.http import HttpResponse


def _jsonld(value: dict) -> str:
    """Return JSON safe to embed in an HTML script element."""
    return (
        json
        .dumps(value, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def _breadcrumbs(items: list[tuple[str, str]]) -> str:
    return _jsonld({
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {
                "@type": "ListItem",
                "position": index,
                "name": name,
                "item": build_absolute_uri(url),
            }
            for index, (name, url) in enumerate(items, 1)
        ],
    })


@require_safe
def archive_list(request: HttpRequest) -> HttpResponse:
    """Browse public revisions by publisher without loading their original documents.

    Returns:
        The rendered archive response.

    Raises:
        Http404: The requested archive record or file is unavailable.
    """
    site = request.GET.get("publisher", "")
    game = request.GET.get("game", "")
    if (
        not site
        and not game
        and not request.GET.get("view")
        and "page" not in request.GET
    ):
        cards = game_cards()
        title = "Game Drops archive dashboard"
        description = "Explore saved Drops guides, original reward artwork and campaign history by game across Twitch, Kick and Chzzk."
        return render(
            request,
            "publishers/dashboard.html",
            {
                "games": cards,
                "robots_directive": "noindex, nofollow",
                "page_title": title,
                "page_description": description,
                "page_url": build_absolute_uri(reverse("publishers:list")),
                "breadcrumb_schema": _breadcrumbs([
                    ("Home", reverse("core:dashboard")),
                    ("Game archives", reverse("publishers:list")),
                ]),
                "schema_data": _jsonld({
                    "@context": "https://schema.org",
                    "@type": "CollectionPage",
                    "name": title,
                    "url": build_absolute_uri(reverse("publishers:list")),
                    "mainEntity": {
                        "@type": "ItemList",
                        "itemListElement": [
                            {
                                "@type": "ListItem",
                                "position": index,
                                "name": card["name"],
                                "url": build_absolute_uri(card["url"]),
                            }
                            for index, card in enumerate(cards, 1)
                        ],
                    },
                }),
            },
        )
    if site and site not in Publisher.values:
        raise Http404
    params = {"view": "captures"}
    if site:
        params["publisher"] = site
    if game:
        params["game"] = game
    query = "?" + urlencode(params)
    preview = Asset.objects.filter(
        snapshot_id=OuterRef("pk"),
        error="",
        content_type__startswith="image/",
        file__startswith="publishers/media/",
    ).order_by("pk")
    rows = (
        snapshots(publisher=site)
        .annotate(preview_file=Subquery(preview.values("file")[:1]))
        .order_by("-captured_at", "-pk")
    )
    if game:
        rows = rows.filter(pk__in=game_snapshot_ids(game))
    pagination = paginate(request, rows)
    for row in pagination.page:
        row.title = unescape(row.title)
        row.preview_url = (
            PublisherStorage().url(row.preview_file) if row.preview_file else ""
        )
    title = (
        f"{Publisher(site).label if site else game} Drops archive"
        if site or game
        else "Publisher Drops archive"
    )
    page_url = build_canonical_url(
        build_absolute_uri(request.path + query),
        {"page": pagination.page.number},
    )
    if pagination.page.number > 1:
        title += f" · Page {pagination.page.number}"
    description = truncate_description(
        f"Browse {Publisher(site).label if site else game or 'publisher'} Drops announcements, original reward artwork, "
        "watch requirements and archived event guides for Twitch, Kick and Chzzk.",
    )
    publisher_rows = Snapshot.objects.all()
    if game:
        publisher_rows = publisher_rows.filter(pk__in=game_snapshot_ids(game))
    counts = dict(publisher_rows.values_list("publisher").annotate(total=Count("pk")))
    choices = [
        (code, f"{label} ({counts[code]})")
        for code, label in Publisher.choices
        if counts.get(code)
    ]
    crumbs = [
        ("Home", reverse("core:dashboard")),
        ("Publisher archive", reverse("publishers:list")),
    ]
    if site or game:
        crumbs.append((Publisher(site).label if site else game, request.path + query))
    return render(
        request,
        "publishers/list.html",
        {
            "selected": site,
            "selected_game": game,
            "publishers": choices,
            "heading": f"{Publisher(site).label} archive"
            if site
            else f"{game} archive"
            if game
            else "Publisher archive",
            "schema_data": _jsonld({
                "@context": "https://schema.org",
                "@type": "CollectionPage",
                "name": title,
                "url": page_url,
                "description": description,
                "mainEntity": {
                    "@type": "ItemList",
                    "itemListElement": [
                        {
                            "@type": "ListItem",
                            "position": pagination.page.start_index() + index,
                            "url": build_absolute_uri(
                                reverse("publishers:detail", args=[row.pk]),
                            ),
                            "name": row.title,
                        }
                        for index, row in enumerate(pagination.page)
                    ],
                },
            }),
            "breadcrumb_schema": _breadcrumbs(crumbs),
            "pagination_info": [
                {"rel": rel, "url": build_absolute_uri(request.path + url)}
                for rel, url in (
                    ("prev", pagination.previous_url),
                    ("next", pagination.next_url),
                )
                if url
            ],
            "query": query,
            "pagination": pagination,
            "robots_directive": "noindex, nofollow",
            "page_title": truncate_title(title),
            "page_description": description,
            "page_url": build_canonical_url(
                build_absolute_uri(request.path + query),
                {"page": pagination.page.number},
            ),
        },
    )


@require_safe
def archive_detail(request: HttpRequest, pk: int) -> HttpResponse:
    """Render only parsed text and verified local media, never publisher HTML.

    Returns:
        The rendered archive response.
    """
    snapshot = detail(pk)
    snapshot.title = unescape(snapshot.title)
    content = snapshot.content
    assets = {asset.url: asset for asset in snapshot.assets.all()}
    cover = next(
        (
            item
            for item in assets.values()
            if item.role == "cover" and item.kind == "image"
        ),
        None,
    )
    preview = cover or next(
        (item for item in assets.values() if item.kind == "image"),
        None,
    )
    inline = set()
    for block in content.get("blocks", []):
        if block.get("kind") == "media":
            block["asset"] = assets.get(block["url"])
            inline.add(block["url"])
    for item in content.get("rewards", []):
        item["asset"] = assets.get(item.get("media_url"))
        inline.add(item.get("media_url"))
    for event in content.get("events", []):
        for window in event.get("schedule") or [event]:
            window["start"] = timestamp(window.get("start"))
            window["end"] = timestamp(window.get("end"))
        if cover_url := event.get("cover_url"):
            event["cover"] = assets.get(cover_url)
            inline.add(cover_url)
        for tier in event.get("tiers", []):
            if url := tier.get("media_url"):
                event["illustrated"] = True
                tier["asset"] = assets.get(url)
                inline.add(url)
    description = content.get("description") or (
        f"{snapshot.title} · Archived {snapshot.get_publisher_display()} announcement "
        f"from {snapshot.captured_at:%B %Y} with original files, reward conditions and campaign links."
    )
    canonical = build_absolute_uri(reverse("publishers:detail", args=[pk]))
    structured = {
        "@context": "https://schema.org",
        "@type": "WebPage",
        "url": canonical,
        "name": snapshot.title,
        "description": truncate_description(description),
        "dateCreated": snapshot.captured_at.isoformat(),
        "isBasedOn": {
            "@type": "CreativeWork",
            "url": snapshot.source_url,
            "name": snapshot.title,
            "inLanguage": snapshot.locale,
        },
    }
    if snapshot.published_at:
        structured["isBasedOn"]["datePublished"] = snapshot.published_at.isoformat()
    if preview:
        structured["primaryImageOfPage"] = {
            "@type": "ImageObject",
            "contentUrl": build_absolute_uri(preview.file.url),
            "width": preview.width,
            "height": preview.height,
            "creditText": snapshot.get_publisher_display(),
        }
    linked_campaigns = campaigns(snapshot)
    gallery = [
        item
        for url, item in assets.items()
        if url not in inline and item != cover and item.kind
    ]
    tabs = [{"name": "article", "label": "Article", "query": None}]
    if linked_campaigns:
        tabs.append({
            "name": "campaigns",
            "label": f"Campaigns ({len(linked_campaigns)})",
            "query": "campaigns",
        })
    if gallery:
        tabs.append({
            "name": "media",
            "label": f"Artwork ({len(gallery)})",
            "query": "media",
        })
    tabs.append({"name": "files", "label": f"Files ({len(assets)})", "query": "files"})
    selected_tab = request.GET.get("tab", "article")
    if selected_tab not in {tab["name"] for tab in tabs}:
        selected_tab = "article"
    return render(
        request,
        "publishers/detail.html",
        {
            "snapshot": snapshot,
            "schema_data": _jsonld(structured),
            "breadcrumb_schema": _breadcrumbs([
                ("Home", reverse("core:dashboard")),
                ("Publisher archive", reverse("publishers:list")),
                (
                    snapshot.get_publisher_display(),
                    reverse("publishers:list") + "?publisher=" + snapshot.publisher,
                ),
                (snapshot.title, reverse("publishers:detail", args=[pk])),
            ]),
            "sections": [
                (f"event-{index}", event["name"])
                for index, event in enumerate(content.get("events", []), 1)
            ],
            "content": content,
            "cover": cover,
            "campaigns": linked_campaigns,
            "archive_tabs": tabs,
            "selected_tab": selected_tab,
            "assets": list(assets.values()),
            "gallery": gallery,
            "robots_directive": "noindex, nofollow",
            "page_title": truncate_title(f"{snapshot.title} · Drops archive"),
            "page_description": truncate_description(description),
            "page_url": build_absolute_uri(request.path),
            "page_image": build_absolute_uri(preview.file.url) if preview else None,
            "page_image_width": preview.width if preview else None,
            "page_image_height": preview.height if preview else None,
            "og_type": "website",
            "published_date": snapshot.published_at.isoformat()
            if snapshot.published_at
            else None,
            "modified_date": snapshot.revised_at.isoformat()
            if snapshot.revised_at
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
def archive_source(request: HttpRequest, pk: int, field: str) -> FileResponse:
    """Download a stored response, or the structured API representation.

    Returns:
        The rendered archive response.

    Raises:
        Http404: The requested archive record or file is unavailable.
    """
    if field == "data":
        data = json.dumps(
            payload(request, detail(pk)),
            ensure_ascii=False,
            indent=2,
        ).encode()
    else:
        snapshot = get_object_or_404(Snapshot.objects.only(field), pk=pk)
        data = bytes(getattr(snapshot, field))
        if not data:
            raise Http404
    extension = "html" if field == "html" else "json"
    return _attachment(BytesIO(data), f"publisher-{pk}-{field}.{extension}")


@require_safe
def archive_asset(request: HttpRequest, pk: int, asset_id: int) -> HttpResponse:
    """Redirect to a verified preview or serve an inert attachment.

    Returns:
        The rendered archive response.

    Raises:
        Http404: The requested archive record or file is unavailable.
    """
    asset = get_object_or_404(Asset, pk=asset_id, snapshot_id=pk, error="")
    if not asset.file:
        raise Http404
    if asset.kind:
        return HttpResponseRedirect(asset.file.url)
    try:
        return _attachment(asset.file.open("rb"), f"publisher-{pk}-{asset_id}.bin")
    except FileNotFoundError as exc:
        raise Http404 from exc
