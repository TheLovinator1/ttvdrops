"""Browse and download archived publisher announcements and reward guides."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db.models import Count
from django.db.models import Max
from django.db.models import Q
from django.http import Http404
from ninja import Field
from ninja import Query
from ninja import Router
from ninja import Schema

from publishers.archive import detail
from publishers.archive import payload
from publishers.archive import snapshots
from publishers.archive import summary
from publishers.models import Asset
from publishers.models import Snapshot
from publishers.sources import Publisher  # ruff: ignore[typing-only-first-party-import] - Ninja resolves schema annotations at runtime.

if TYPE_CHECKING:
    from django.http import HttpRequest


api = Router(tags=["publishers"])


class Filters(Schema):
    """Filter by publisher or the public ID of a linked campaign."""

    publisher: Publisher | None = None
    twitch: str = ""
    kick: str = ""
    chzzk: int | None = Field(default=None, ge=1, le=2**63 - 1)


class SnapshotInfo(Schema):
    """One public guide, article or announcement revision."""

    id: int
    title: str
    publisher: Publisher
    article_id: str
    locale: str
    captured_at: str
    published_at: str | None
    revised_at: str | None
    source_url: str
    web_url: str
    api_url: str


class Entry(SnapshotInfo):
    """A small index record without raw article text."""

    file_count: int


class Index(Schema):
    """Paginated captures ordered newest first."""

    total: int
    page: int
    page_size: int
    items: list[Entry]


class ArchivedAsset(Schema):
    """Original reference and verified copy, or an error for a missing file."""

    id: int
    url: str
    role: str
    caption: str
    download: str | None
    content_type: str
    sha256: str
    size: int | None
    width: int | None
    height: int | None
    final_url: str
    download_source: str
    downloaded_at: str | None
    error: str
    twitch_benefits: list[str]
    kick_rewards: list[str]
    chzzk_rewards: list[dict[str, int]]


class Revision(SnapshotInfo):
    """Public source downloads and publisher-specific structured content."""

    aliases: list[str]
    final_url: str
    body_url: str
    archive_url: str
    source_json: str | None
    html: str | None
    content: dict
    assets: list[ArchivedAsset]
    campaigns: list[dict[str, str]]


@api.get("/")
def stats(request: HttpRequest) -> dict:
    """Return capture and media counts, counting identical bytes only once."""
    totals = Snapshot.objects.aggregate(
        total_snapshots=Count("pk"),
        latest_captured_at=Max("captured_at"),
        distinct_sources=Count("source_key", distinct=True),
    )
    files = (
        Asset.objects
        .exclude(file="")
        .filter(error="")
        .aggregate(
            unique_files=Count("sha256", distinct=True),
            unique_images=Count(
                "sha256",
                distinct=True,
                filter=Q(content_type__startswith="image/"),
            ),
            unique_videos=Count(
                "sha256",
                distinct=True,
                filter=Q(content_type__startswith="video/"),
            ),
        )
    )
    return {**totals, **files}


@api.get("/snapshots/", response=Index)
def list_snapshots(
    request: HttpRequest,
    filters: Query[Filters],
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
) -> dict:
    """List publisher captures, optionally filtered by platform campaign ID.

    Returns:
        The matching archived records and their public metadata.
    """
    rows = snapshots(**filters.model_dump(exclude_none=True))
    start = (page - 1) * page_size
    return {
        "total": rows.count(),
        "page": page,
        "page_size": page_size,
        "items": [
            {**summary(request, row), "file_count": row.file_count}
            for row in rows[start : start + page_size]
        ],
    }


@api.get("/snapshots/latest/", response=Revision)
def latest_snapshot(request: HttpRequest, filters: Query[Filters]) -> dict:
    """Return the most recent matching revision, with original source links.

    Raises:
        Http404: The requested archive record or file is unavailable.
    """
    pk = (
        snapshots(**filters.model_dump(exclude_none=True))
        .values_list("pk", flat=True)
        .first()
    )
    if pk is None:
        raise Http404
    return payload(request, detail(pk))


@api.get("/snapshots/{snapshot_id}/", response=Revision)
def get_snapshot(request: HttpRequest, snapshot_id: int) -> dict:
    """Return one article, with its source downloads and media manifest."""
    return payload(request, detail(snapshot_id))
