"""Conservative campaign matches for reused guides and dated announcements."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING

from django.db import transaction

from chzzk.models import ChzzkReward
from core.cache import bump_version
from kick.models import KickReward
from publishers.sources import Publisher
from twitch.models import TimeBasedDrop

EVENT_GAMES = {
    Publisher.ENSHROUDED: "enshrouded",
    Publisher.DREAMLIGHT: "disney dreamlight valley",
    Publisher.GW2: "guild wars 2",
    Publisher.UFL: "ufl",
    Publisher.DARK: "dark and darker",
}

if TYPE_CHECKING:
    from collections.abc import Iterator

    from publishers.inventory import Candidate
    from publishers.models import Snapshot


def _words(text: str) -> set[str]:
    return {
        word
        for word in re.findall(r"[^\W_]+", text.casefold())
        if len(word) >= 3 and not word.isdecimal()
    } - {
        "twitch",
        "drops",
        "drop",
        "event",
        "드롭스",
        "이벤트",
        "치지직",
        "시청",
        "the",
        "and",
    }


def _event_matches(event: dict, candidate: Candidate) -> bool:
    if not candidate.start or not candidate.end or candidate.start > candidate.end:
        return False
    for window in event.get("schedule") or [event]:
        end = datetime.fromisoformat(window["end"])
        if abs(end - candidate.end) > timedelta(days=1):
            continue
        if window.get("start"):
            start = datetime.fromisoformat(window["start"])
            if (
                abs(start - candidate.start) < timedelta(hours=2)
                and candidate.start < end
            ):
                return True
        # Some historical guides only supply an end and event name.
        elif _words(candidate.title) & _words(event["name"]):
            return True
    return False


def _item_key(name: str) -> str:
    return " ".join(name.casefold().split()).removeprefix("the ")


def _same_event(snapshot: Snapshot, candidate: Candidate) -> bool:
    start, end = candidate.start, candidate.end
    if not start or not end or start > end:
        return False
    data = snapshot.content
    game = candidate.game.casefold()
    site = snapshot.publisher
    if site == Publisher.NARAKA:
        # This article is republished under an old slug. Never use its URL
        # date to attach a replacement season's tiers to historical campaigns.
        if game != "naraka: bladepoint" or not data["tiers"]:
            return False
        posted = datetime.fromisoformat(data["article_date"]).date()
        if not -1 <= (start.date() - posted).days <= 42:
            return False
        types = {"weekly", "partner"} & _words(candidate.title)
        return any(types & _words(tier["section"]) for tier in data["tiers"])
    if site in {Publisher.BLIZZARD, Publisher.UBISOFT}:
        if (
            not snapshot.published_at
            or not -3 <= (start - snapshot.published_at).days <= 21
        ):
            return False
        article = (
            snapshot.title + " " + " ".join(block["text"] for block in data["blocks"])
        )
        specific = _words(candidate.title) - {
            "launch",
            "season",
            "rewards",
            "campaign",
            "new",
            "update",
        }
        if site == Publisher.BLIZZARD and (
            match := re.search(r"\bS(\d{1,2})\b", candidate.title, re.IGNORECASE)
        ):
            return bool(re.search(rf"\bSeason\s+{match[1]}\b", article, re.IGNORECASE))
        return bool(specific & _words(article))
    if site == Publisher.WARSHIPS:
        if game != "world of warships" or not snapshot.published_at:
            return False
        # A previous update's URL is often reused until the next announcement.
        if not -3 <= (start - snapshot.published_at).days <= 56:
            return False
        version = re.search(r"\b\d{1,2}\.\d{1,2}\b", candidate.title)
        if version:
            return version[0] == data.get("update")
        return bool(
            _words(candidate.title)
            & _words(snapshot.title) - {"community", "update", "warships"},
        )
    if site == Publisher.GOALS and game == "goals":
        # A yearless weekend is only evidence in the season it was captured.
        for tier in data["tiers"]:
            dates = re.search(
                r"([A-Za-z]+) (\d{1,2})\s*[-\u2013\u2014]\s*(\d{1,2})",
                tier["window"],
            )
            if not dates:
                continue
            if start.year == snapshot.captured_at.year and (
                dates[1] == start.strftime("%B")
                and int(dates[2]) == start.day
                and start.month == end.month
                and int(dates[3]) == end.day
            ):
                return True
    if (
        site == Publisher.LAST_FLAG
        and game == "last flag"
        and data.get("start")
        and data.get("end")
    ):
        return (
            start.date() == datetime.fromisoformat(data["start"]).date()
            and end.date() == datetime.fromisoformat(data["end"]).date()
        )
    if site in {Publisher.NAVER, Publisher.CHZZK} and candidate.platform == "chzzk":
        if (
            not snapshot.published_at
            or not -2 <= (start - snapshot.published_at).days <= 45
        ):
            return False
        return bool(_words(candidate.title) & _words(snapshot.title))
    if site == Publisher.NPAY and candidate.platform == "chzzk":
        years = {
            int(match[1])
            for row in data["rewards"]
            if (match := re.search(r"/(20\d{2})/\d{2}/", row["media_url"]))
        }
        return start.year in years and "lck" in _words(candidate.title)
    # Standing FAQs and undated reward pools have no event-level evidence.
    return False


def _rewards(platform: str, campaigns: list[int]) -> Iterator[tuple[int, str, int]]:
    if platform == "chzzk":
        yield from ChzzkReward.objects.filter(campaign_id__in=campaigns).values_list(
            "pk",
            "title",
            "condition_for_minutes",
        )
    elif platform == "kick":
        yield from KickReward.objects.filter(campaign_id__in=campaigns).values_list(
            "pk",
            "name",
            "required_units",
        )
    else:
        yield from TimeBasedDrop.objects.filter(
            campaign_id__in=campaigns,
            benefits__isnull=False,
        ).values_list(
            "benefits__pk",
            "benefits__name",
            "required_minutes_watched",
        )


def _link_art(
    snapshot: Snapshot,
    platform: str,
    campaigns: list[int],
    group: dict,
) -> None:
    items = group.get("rewards", []) + group.get("tiers", [])
    by_name = defaultdict(list)
    for item in items:
        if item.get("media_url"):
            for name in item.get("items") or [item["name"]]:
                by_name[_item_key(name)].append(item)
    if not by_name:
        return
    links = defaultdict(set)
    for pk, name, minutes in _rewards(platform, campaigns):
        matches = [
            item
            for item in by_name[_item_key(name)]
            if item.get("minutes") in {None, minutes}
        ]
        if len(matches) == 1:
            links[matches[0]["media_url"]].add(pk)
    for asset in snapshot.assets.filter(url__in=links):
        relation = "twitch_benefits" if platform == "twitch" else f"{platform}_rewards"
        getattr(asset, relation).add(*links[asset.url])


@transaction.atomic
def link(snapshot: Snapshot, candidates: list[Candidate]) -> int:
    """Link only candidates for this source with independent event evidence.

    Returns:
        The number of matching campaigns.
    """
    matches = defaultdict(set)
    grouped = defaultdict(list)
    events = snapshot.content.get("events", [])
    for candidate in candidates:
        if snapshot.publisher in EVENT_GAMES:
            if candidate.game.casefold() != EVENT_GAMES[snapshot.publisher]:
                continue
            for index, event in enumerate(events):
                if _event_matches(event, candidate):
                    matches[candidate.platform].add(candidate.pk)
                    grouped[candidate.platform, index].append(candidate.pk)
        elif _same_event(snapshot, candidate):
            matches[candidate.platform].add(candidate.pk)
            grouped[candidate.platform, None].append(candidate.pk)
    for platform, campaigns in matches.items():
        getattr(snapshot, f"{platform}_campaigns").add(*campaigns)
    for (platform, index), group_ids in grouped.items():
        group = events[index] if index is not None else snapshot.content
        _link_art(snapshot, platform, group_ids, group)
    if matches:
        transaction.on_commit(
            lambda: bump_version("publishers", *(f"{site}:shared" for site in matches)),
        )
    return sum(map(len, matches.values()))
