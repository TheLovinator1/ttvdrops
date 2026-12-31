"""Read-only API for archived Facepunch Rust drops."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING
from typing import Annotated
from typing import Literal

from django.db.models import Count
from django.db.models import Max
from django.db.models import Prefetch
from django.db.models import Q
from django.urls import reverse
from ninja import Field
from ninja import Query
from ninja import Router
from ninja import Schema
from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import PlainSerializer

from facepunch.archive import campaign_ids
from facepunch.archive import fill_missing_summaries
from facepunch.archive import filtered_snapshots
from facepunch.archive import load_capture
from facepunch.archive import numeric_metrics
from facepunch.archive import snapshot_payload
from facepunch.archive import summaries
from facepunch.models import FacepunchAsset
from facepunch.models import FacepunchSnapshot
from kick.models import KickDropCampaign
from twitch.models import DropCampaign

if TYPE_CHECKING:
    from django.http import HttpRequest

api = Router(tags=["facepunch"])
Platform = Literal["kick", "twitch"]
# Preserve the full timestamp from the JSON export. Django truncates microseconds.
CaptureTime = Annotated[
    datetime.datetime,
    PlainSerializer(lambda value: value.isoformat()),
]


class SnapshotFilters(Schema):
    """Match captures by their source and linked platform IDs."""

    platform: Platform | None = None
    campaign: str | None = Field(None, description="Twitch or Kick campaign ID")
    benefit: str | None = Field(None, description="Twitch benefit ID")
    reward: str | None = Field(None, description="Kick reward ID")


class ArchiveStats(Schema):
    """Archive totals across all captures, with identical files counted once."""

    total_snapshots: int
    twitch_snapshots: int
    kick_snapshots: int
    latest_captured_at: CaptureTime | None
    unique_files: int
    unique_videos: int


class Metric(Schema):
    """A counter reported on the captured page."""

    label: str
    value: int | None


class SnapshotInfo(Schema):
    """Capture identity and links to the original platform campaigns."""

    id: int
    platform: Platform
    captured_at: CaptureTime
    campaign_ids: list[str]
    web_url: str


class SnapshotSummary(SnapshotInfo):
    """Small index entry without the original document or files."""

    title: str
    metrics: list[Metric]
    api_url: str


class SnapshotList(Schema):
    """Paginated history, newest first."""

    total: int
    page: int
    page_size: int
    items: list[SnapshotSummary]


class ArchivedReward(Schema):
    """A reward, its original media URLs and the saved copies when available."""

    name: str
    item_id: str
    watch_time: str
    claimed: int | None
    streamer: str
    video: str | None
    image: str | None
    video_download: str | None
    image_download: str | None
    link: str | None
    anchor: str | None


class RewardGroup(Schema):
    """One section of the original campaign page."""

    title: str
    rewards: list[ArchivedReward]


class ArchivedCampaign(Schema):
    """Information extracted from the Facepunch campaign page."""

    title: str
    subtitle: str
    dates: list[str]
    hero_image: str | None
    metrics: list[Metric]
    groups: list[RewardGroup]


class ArchivedFile(Schema):
    """A referenced file. Missing files have a null download URL."""

    id: int
    url: str
    content_type: str
    download_source: str
    download: str | None


class DropStats(BaseModel):
    """Original Facepunch counters, including any extra fields in the response."""

    model_config = ConfigDict(extra="allow")
    items: dict[str, int]
    accounts: int


class SnapshotDetail(SnapshotInfo):
    """A full capture with links to the saved HTML and files."""

    source_url: str
    archive_url: str | None
    html: str
    campaign: ArchivedCampaign
    drop_stats: DropStats | None
    files: list[ArchivedFile]


@api.get("/", response=ArchiveStats, summary="Get Facepunch totals")
def stats(request: HttpRequest) -> dict:
    """Return capture counts and the number of unique downloaded files and videos."""
    counts = FacepunchSnapshot.objects.aggregate(
        total_snapshots=Count("pk"),
        twitch_snapshots=Count("pk", filter=Q(platform="twitch")),
        kick_snapshots=Count("pk", filter=Q(platform="kick")),
        latest_captured_at=Max("captured_at"),
    )
    files = (
        FacepunchAsset.objects
        .filter(error="")
        .exclude(file="")
        .aggregate(
            unique_files=Count("file", distinct=True),
            unique_videos=Count(
                "file",
                distinct=True,
                filter=Q(content_type__startswith="video/"),
            ),
        )
    )
    return {**counts, **files}


@api.get("/snapshots/", response=SnapshotList, summary="List Facepunch captures")
def list_snapshots(
    request: HttpRequest,
    filters: Query[SnapshotFilters],
    page: int = 1,
    page_size: int = 100,
) -> dict:
    """Return matching captures newest first. The page size is limited to 500."""
    rows = summaries(filtered_snapshots(**filters.model_dump())).prefetch_related(
        Prefetch("kick_campaigns", queryset=KickDropCampaign.objects.only("kick_id")),
        Prefetch("twitch_campaigns", queryset=DropCampaign.objects.only("twitch_id")),
    )
    page = max(page, 1)
    page_size = min(max(page_size, 1), 500)
    offset = (page - 1) * page_size
    total = rows.count()
    captures = list(rows[offset : offset + page_size]) if offset < total else []
    fill_missing_summaries(captures)
    items = []
    for snapshot in captures:
        summary = snapshot.summary or {}
        items.append({
            "id": snapshot.pk,
            "platform": snapshot.platform,
            "captured_at": snapshot.captured_at,
            "campaign_ids": campaign_ids(snapshot),
            "title": summary.get("title", ""),
            "metrics": numeric_metrics(summary.get("metrics", [])),
            "web_url": request.build_absolute_uri(
                reverse("facepunch:detail", args=[snapshot.pk]),
            ),
            "api_url": request.build_absolute_uri(
                reverse("api-v1:facepunch-api-v1_get_snapshot", args=[snapshot.pk]),
            ),
        })
    return {"total": total, "page": page, "page_size": page_size, "items": items}


@api.get(
    "/snapshots/latest/",
    response=SnapshotDetail,
    summary="Get the latest Facepunch capture",
)
def latest_snapshot(request: HttpRequest, filters: Query[SnapshotFilters]) -> dict:
    """Return the newest capture matching the supplied filters, or 404 if none match."""
    rows = filtered_snapshots(**filters.model_dump())
    return snapshot_payload(request, *load_capture(rows))


@api.get(
    "/snapshots/{snapshot_id}/",
    response=SnapshotDetail,
    summary="Get a Facepunch capture by ID",
)
def get_snapshot(request: HttpRequest, snapshot_id: int) -> dict:
    """Return archived rewards, claim counts, original HTML link and file downloads."""
    rows = FacepunchSnapshot.objects.filter(pk=snapshot_id)
    return snapshot_payload(request, *load_capture(rows))
