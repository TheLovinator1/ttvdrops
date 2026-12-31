"""Read-only API for archived Overwatch rewards guides."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING
from typing import Annotated
from typing import Any

from django.db.models import Count
from django.db.models import Max
from django.db.models import Prefetch
from django.db.models import Q
from django.urls import reverse
from ninja import Field
from ninja import Query
from ninja import Router
from ninja import Schema
from pydantic import PlainSerializer

from overwatch.archive import campaign_ids
from overwatch.archive import fill_missing_summaries
from overwatch.archive import filtered_snapshots
from overwatch.archive import load_capture
from overwatch.archive import snapshot_payload
from overwatch.archive import summaries
from overwatch.models import OverwatchAsset
from overwatch.models import OverwatchSnapshot
from twitch.models import DropCampaign

if TYPE_CHECKING:
    from django.http import HttpRequest

api = Router(tags=["overwatch"])
CaptureTime = Annotated[
    datetime.datetime,
    PlainSerializer(lambda value: value.isoformat()),
]


class SnapshotFilters(Schema):
    """Match captures by linked Twitch campaign or benefit IDs."""

    campaign: str | None = Field(None, description="Twitch campaign ID")
    benefit: str | None = Field(None, description="Twitch benefit ID")


class ArchiveStats(Schema):
    """Archive totals across all captures, with identical files counted once."""

    total_snapshots: int
    latest_captured_at: CaptureTime | None
    unique_files: int
    unique_images: int
    unique_videos: int


class SnapshotInfo(Schema):
    """Capture identity and links to platform campaigns."""

    id: int
    captured_at: CaptureTime
    campaign_ids: list[str]
    web_url: str


class SnapshotSummary(SnapshotInfo):
    """Small index entry without the original document or files."""

    title: str
    groups: int
    rewards: int
    faq: int
    starts_on: str | None
    ends_on: str | None
    api_url: str


class SnapshotList(Schema):
    """Paginated history, newest first."""

    total: int
    page: int
    page_size: int
    items: list[SnapshotSummary]


class ArchivedReward(Schema):
    """A reward, its original media URLs and saved copies when available."""

    name: str
    watch_time: str
    image_url: str
    image: str | None
    video: str | None
    image_download: str | None
    video_download: str | None
    link: str | None
    anchor: str | None


class RewardGroup(Schema):
    """One dated event group from the guide."""

    title: str
    description: str
    starts_on: str
    ends_on: str
    rewards: list[ArchivedReward]


class GuideStep(Schema):
    """One step from the guide's instructions."""

    title: str
    text: str
    body: str
    links: list[str]


class GuideNote(Schema):
    """An embedded note or eligibility paragraph."""

    html: str
    text: str


class FaqItem(Schema):
    """A question and answer pair copied from the guide."""

    question: str
    answer_html: str
    answer_text: str


class ArchivedGuide(Schema):
    """Structured content extracted from the Overwatch rewards guide."""

    title: str
    intro_html: str
    intro_text: str
    hero_image_url: str
    hero_image: str | None
    rewards_heading: str
    rewards_intro: str
    steps: list[GuideStep]
    notes: list[GuideNote]
    groups: list[RewardGroup]
    faq: list[FaqItem]


class ArchivedFile(Schema):
    """A referenced file. Missing files have a null download URL."""

    id: int
    url: str
    content_type: str
    download_source: str
    download: str | None


class SnapshotDetail(SnapshotInfo):
    """A full capture with links to saved HTML, data and files."""

    source_url: str
    archive_url: str | None
    html: str
    campaign: ArchivedGuide
    files: list[ArchivedFile]


@api.get("/", response=ArchiveStats, summary="Get Overwatch archive totals")
def stats(request: HttpRequest) -> dict:
    """Return capture counts and the number of unique saved files."""
    counts = OverwatchSnapshot.objects.aggregate(
        total_snapshots=Count("pk"),
        latest_captured_at=Max("captured_at"),
    )
    files = (
        OverwatchAsset.objects
        .filter(error="")
        .exclude(file="")
        .aggregate(
            unique_files=Count("file", distinct=True),
            unique_images=Count(
                "file",
                distinct=True,
                filter=Q(content_type__startswith="image/"),
            ),
            unique_videos=Count(
                "file",
                distinct=True,
                filter=Q(content_type__startswith="video/"),
            ),
        )
    )
    return {**counts, **files}


@api.get("/snapshots/", response=SnapshotList, summary="List Overwatch captures")
def list_snapshots(
    request: HttpRequest,
    filters: Query[SnapshotFilters],
    page: int = 1,
    page_size: int = 100,
) -> dict:
    """Return matching captures newest first. The page size is limited to 500."""
    rows = summaries(filtered_snapshots(**filters.model_dump())).prefetch_related(
        Prefetch("twitch_campaigns", queryset=DropCampaign.objects.only("twitch_id")),
    )
    page = max(page, 1)
    page_size = min(max(page_size, 1), 500)
    offset = (page - 1) * page_size
    total = rows.count()
    captures = list(rows[offset : offset + page_size]) if offset < total else []
    fill_missing_summaries(captures)
    items: list[dict[str, Any]] = []
    for snapshot in captures:
        summary = snapshot.summary or {}
        items.append({
            "id": snapshot.pk,
            "captured_at": snapshot.captured_at,
            "campaign_ids": campaign_ids(snapshot),
            "title": summary.get("title", ""),
            "groups": summary.get("groups", 0),
            "rewards": summary.get("rewards", 0),
            "faq": summary.get("faq", 0),
            "starts_on": summary.get("starts_on") or None,
            "ends_on": summary.get("ends_on") or None,
            "web_url": request.build_absolute_uri(
                reverse("overwatch:detail", args=[snapshot.pk]),
            ),
            "api_url": request.build_absolute_uri(
                reverse("api-v1:overwatch-api-v1_get_snapshot", args=[snapshot.pk]),
            ),
        })
    return {"total": total, "page": page, "page_size": page_size, "items": items}


@api.get(
    "/snapshots/latest/",
    response=SnapshotDetail,
    summary="Get the latest Overwatch capture",
)
def latest_snapshot(request: HttpRequest, filters: Query[SnapshotFilters]) -> dict:
    """Return the newest capture matching the filters, or 404 if none match."""
    rows = filtered_snapshots(**filters.model_dump())
    return snapshot_payload(request, *load_capture(rows))


@api.get(
    "/snapshots/{snapshot_id}/",
    response=SnapshotDetail,
    summary="Get an Overwatch capture by ID",
)
def get_snapshot(request: HttpRequest, snapshot_id: int) -> dict:
    """Return reward groups, FAQ, original HTML link and file downloads."""
    rows = OverwatchSnapshot.objects.filter(pk=snapshot_id)
    return snapshot_payload(request, *load_capture(rows))
