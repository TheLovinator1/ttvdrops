"""Discover distinct public articles from campaign URLs or the research reports."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from django.db.models import Q
from django.utils import timezone

from chzzk.models import ChzzkCampaign
from kick.models import KickDropCampaign
from publishers.sources import SITES
from publishers.sources import Publisher
from publishers.sources import dark_index
from publishers.sources import resolve
from twitch.models import DropCampaign

if TYPE_CHECKING:
    from collections.abc import Iterator
    from datetime import datetime
    from pathlib import Path

    from publishers.models import Snapshot
    from publishers.sources import Source


@dataclass(frozen=True)
class Candidate:
    """Minimum identifying data needed before attempting a campaign match."""

    platform: str
    pk: int
    title: str
    game: str
    start: datetime | None
    end: datetime | None


def candidates(
    publisher: Publisher | None = None,
    *,
    recent: bool = False,
) -> dict[str, tuple[Source, list[Candidate]]]:
    """Group campaigns by canonical identity, excluding testing and account links.

    Returns:
        Distinct articles and the matching candidates, ordered by campaign date.
    """
    sources: dict[str, Source] = {}
    groups: dict[str, list[Candidate]] = defaultdict(list)
    hosts = (
        SITES[publisher]
        if publisher
        else [h for sites in SITES.values() for h in sites]
    )
    pattern = r"^\s*https?://(?:" + "|".join(map(re.escape, hosts)) + ")/"
    earliest = timezone.now() - timedelta(days=7)
    for platform, query, fields, links in (
        (
            "twitch",
            DropCampaign.objects.all(),
            ("name", "game__name", "start_at", "end_at"),
            ("details_url",),
        ),
        (
            "kick",
            KickDropCampaign.objects.all(),
            ("name", "category__name", "starts_at", "ends_at"),
            ("url",),
        ),
        (
            "chzzk",
            ChzzkCampaign.objects.exclude(state="TESTING"),
            ("title", "category_value", "start_date", "end_date"),
            ("pc_link_url", "mobile_link_url"),
        ),
    ):
        where = Q()
        for field in links:
            where |= Q(**{f"{field}__iregex": pattern})
        if recent:
            where &= Q(**{f"{fields[-1]}__gte": earliest})
        rows = (
            query
            .filter(where)
            .order_by("-" + fields[-2], "pk")
            .values_list("pk", *fields, *links)
        )
        for pk, title, game, start, end, *urls in rows.iterator():
            seen = set()
            for url in urls:
                source = resolve(url)
                if not source or source.key in seen:
                    continue
                seen.add(source.key)
                sources.setdefault(source.key, source)
                groups[source.key].append(
                    Candidate(platform, pk, title, game or "", start, end),
                )
    return {key: (source, groups[key]) for key, source in sources.items()}


def report_sources(
    directory: Path,
    publisher: Publisher | None = None,
) -> Iterator[Source]:
    """Read only the first column of the URL inventory, never example image links.

    Yields:
        Recognized article routes, in report order.
    """
    for name, hosts in SITES.items():
        if publisher and publisher != name:
            continue
        for host in hosts:
            report = directory / f"{host}.md"
            if not report.is_file():
                continue
            table = report.read_text(encoding="utf-8").partition("## Details URL")[2]
            for url in re.findall(
                r"^\| \[.*?\]\(<(https?://[^>]+)>\) \|",
                table,
                re.MULTILINE,
            ):
                source = resolve(url)
                if source and source.publisher == name:
                    yield source


def related_sources(snapshot: Snapshot, *, recent: bool) -> Iterator[Source]:
    """Yield the allowed detail routes for a paginated, public campaign index."""
    if snapshot.publisher != Publisher.DARK or snapshot.article_id != "campaigns":
        return
    data = snapshot.content
    for event in data["events"]:
        if recent and event["status"] == "ENDED":
            continue
        if source := resolve(f"{snapshot.source_url}/{event['slug']}"):
            yield source
    page = data["page"]
    if not recent and 0 < page < 100 and page * data["page_size"] < data["total"]:
        yield dark_index(page + 1)


def candidate_refs(
    work: dict[str, tuple[Source, list[Candidate]]],
    publisher: str,
    key: str,
) -> list[Candidate]:
    """Include campaigns linking to a generic index when comparing dated waves.

    Returns:
        The matching archived records and their public metadata.
    """
    refs = work.get(key, (None, []))[1]
    if publisher == Publisher.DARK and key != dark_index().key:
        return [*refs, *work.get(dark_index().key, (None, []))[1]]
    return refs
