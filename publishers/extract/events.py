"""Game-specific campaign arrays with independently dated reward groups."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING
from uuid import UUID

import json5

from core.nextjs import parse_next_stream
from publishers.extract.common import Document
from publishers.extract.common import blocks
from publishers.extract.common import objects
from publishers.extract.common import parse_html
from publishers.extract.common import plain
from publishers.extract.common import public_url
from publishers.extract.common import timestamp
from publishers.extract.common import watch_minutes

if TYPE_CHECKING:
    from publishers.sources import Source


def _window(start: str | None, end: str) -> dict:
    first, last = timestamp(start), timestamp(end)
    if not last or (first and last < first):
        msg = "Invalid event window"
        raise ValueError(msg)
    return {"start": first.isoformat() if first else "", "end": last.isoformat()}


def _reward(doc: Document, title: str, label: str | None, image: dict | None) -> dict:
    name = title.strip()
    if not name:
        msg = "Missing reward title"
        raise ValueError(msg)
    return {
        "name": name,
        "label": label or "",
        "minutes": watch_minutes(label or ""),
        "media_url": doc.media((image or {}).get("url"), "reward", name),
    }


def enshrouded(source: Source, raw: bytes) -> Document:
    """Keep live and historical drops, deduplicating the shared previous campaign.

    Returns:
        The extracted public article and its media references.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    doc = Document(source, "Enshrouded Twitch Drops", html=raw)
    events = []
    past = []
    rows, _stream = parse_next_stream(raw.decode())
    for item in objects(rows):
        if item.get("dropsEndInTargetedEndDate") and item.get("rewards"):
            events.append({
                "name": item.get("catchPhrase") or doc.title,
                "status": item["status"],
                **_window(
                    item.get("dropsStartInTargetedLiveDate"),
                    item["dropsEndInTargetedEndDate"],
                ),
                "tiers": [
                    _reward(
                        doc,
                        row["Name"],
                        row.get("Description"),
                        row.get("Thumbnail"),
                    )
                    for row in item["rewards"]
                ],
            })
        if isinstance(item.get("pastCampaign"), dict):
            past.append(item["pastCampaign"])
        past.extend(
            row for row in item.get("pastCampaigns") or [] if isinstance(row, dict)
        )
    seen = set()
    for item in past:
        key = (item["Name"], item["EndDate"])
        if key in seen:
            continue
        seen.add(key)
        events.append({
            "name": item["Name"],
            "status": "past",
            **_window(None, item["EndDate"]),
            "cover_url": doc.media(
                (item.get("Thumbnail") or {}).get("url"),
                "event",
                item["Name"],
            ),
            "tiers": [
                _reward(
                    doc,
                    row["Title"],
                    row.get("RewardCondition"),
                    row.get("RewardImage"),
                )
                for row in item["rewards"]
            ],
        })
    if not events:
        msg = "No Enshrouded rewards"
        raise ValueError(msg)
    doc.content = {"events": events}
    return doc


def _dreamlight_help(doc: Document, page: dict) -> list:
    article = []
    for step in (page.get("howto") or {}).get("steps", []):
        article.append({"kind": "heading", "text": plain(parse_html(step["title"]))})
        article.extend(blocks(parse_html(step["description"]), doc))
    for faq in (page.get("faq") or {}).get("faqs", []):
        article.append({"kind": "heading", "text": plain(parse_html(faq["question"]))})
        article.extend(blocks(parse_html(faq["answer"]), doc))
    return article


def dreamlight(source: Source, raw: bytes) -> Document:
    """Associate each illustrated reward with the watch condition on its own card.

    Returns:
        The extracted public article and its media references.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    doc = Document(source, "Disney Dreamlight Valley Twitch Drops", html=raw)
    rows, _stream = parse_next_stream(raw.decode())
    for item in objects(rows):
        events = []
        campaigns = item.get("twitchDropsCampaigns")
        if not isinstance(campaigns, list) or not campaigns:
            continue
        for campaign in campaigns:
            tiers = []
            for card in campaign["cards"]:
                label = plain(parse_html(card.get("bottomText") or ""))
                for row in card["rewards"]:
                    tier = _reward(doc, row["title"], label, row.get("image"))
                    if card.get("endDate"):
                        tier.update(_window(card.get("startDate"), card["endDate"]))
                    tiers.append(tier)
            if tiers:
                events.append({
                    "name": campaign["title"],
                    "date_label": campaign.get("campaignDateText", ""),
                    **_window(campaign["startDate"], campaign["endDate"]),
                    "tiers": tiers,
                })
        if events:
            page = item.get("twitchDropPage") or {}
            doc.media(
                page.get("campaign", {}).get("background", {}).get("url"),
                "cover",
                doc.title,
            )
            doc.content = {"events": events, "blocks": _dreamlight_help(doc, page)}
            return doc
    msg = "No Disney Dreamlight Valley campaigns"
    raise ValueError(msg)


def guild_wars(source: Source, raw: bytes) -> Document:
    """Read the SvelteKit drops array as data without evaluating JavaScript.

    Returns:
        The extracted public article and its media references.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    text = raw.decode()
    match = re.search(r"\bdrops:\s*(?=\[\s*{\s*schedule:)", text)
    if not match:
        msg = "Missing Guild Wars 2 schedule"
        raise ValueError(msg)
    entries, error, _pos = json5.parse(text, start=match.end(), consume_trailing=False)
    if error or not entries:
        msg = "Invalid Guild Wars 2 campaign list"
        raise ValueError(msg)
    doc = Document(source, "Guild Wars 2 Twitch Drops", html=raw)
    events = []
    for entry in entries:
        info = entry["text"]
        schedule = [
            _window(item["range"]["start"], item["range"]["end"])
            for item in entry["schedule"]
        ]
        if not schedule:
            msg = "Missing Guild Wars 2 dates"
            raise ValueError(msg)
        events.append({
            "name": info["heading"],
            "active": entry["active"],
            "upcoming": entry["upcoming"],
            "schedule": schedule,
            "cover_url": doc.media(info.get("imageurl"), "event", info["heading"]),
            "text": "\n".join(
                block["text"] for block in blocks(parse_html(info["body"]), doc)
            ),
        })
    doc.content = {"events": events}
    return doc


def ufl(source: Source, raw: bytes) -> Document:
    """Keep UFL display dates separate from earning windows and item IDs.

    Returns:
        The extracted public article and its media references.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    doc = Document(source, "UFL Twitch Drops", raw_json=raw)
    events = []
    for item in json.loads(raw):
        tiers = []
        for row in item["rewards"]:
            minutes = float(row["hours_to_watch"]) * 60
            if not minutes.is_integer() or minutes <= 0:
                msg = "Invalid UFL watch time"
                raise ValueError(msg)
            name = str(row["text"]).strip()
            tiers.append({
                "minutes": int(minutes),
                "name": name,
                "is_item_id": name.isdecimal(),
            })
        events.append({
            "id": str(UUID(item["uuid"])),
            "name": f"UFL · {item['start'][:10]}",
            **_window(item["start"], item["end"]),
            "publish": item["publish"],
            "publish_from": item.get("publish_from"),
            "publish_until": item.get("publish_until"),
            "tiers": tiers,
        })
    if not events or not any(event["tiers"] for event in events):
        msg = "Missing UFL rewards"
        raise ValueError(msg)
    doc.content = {"events": events}
    return doc


def _dark_event(source: Source, row: dict) -> dict:
    tiers = []
    for schedule in row.get("Schedules", []):
        for drop in schedule["Drops"]:
            label = drop["Item"]
            match = re.fullmatch(
                r"(\d+)\s*[x\u00d7]\s*(.+)",
                label,
                flags=re.IGNORECASE,
            )
            tiers.append({
                "window": schedule["Description"],
                "name": match[2] if match else label,
                "quantity": int(match[1]) if match else None,
                "label": label,
                "minutes": int(drop["TimeToEarn"]),
            })
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,120}", row["Slug"]):
        msg = "Invalid campaign slug"
        raise ValueError(msg)
    return {
        "id": str(row["CampaignId"]),
        "slug": row["Slug"],
        "name": row["Title"],
        "status": row["Status"],
        "tiers": tiers,
        **_window(row["BeginDate"], row["EndDate"]),
        "references": [
            {"text": label, "url": url}
            for label, key in (
                ("YouTube", "YoutubeShortsUrl"),
                ("Twitch", "WatchOnTwitchUrl"),
            )
            if (url := public_url(source.url, row.get(key)))
        ],
    }


def dark_and_darker(source: Source, raw: bytes) -> Document:
    """Preserve dated campaign lists and the corresponding detailed wave rewards.

    Returns:
        The extracted public article and its media references.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    data = json.loads(raw)
    doc = Document(source, "Dark and Darker Twitch Drops", raw_json=raw)
    if data.get("result") != 0:
        msg = "Unsuccessful Dark and Darker API response"
        raise ValueError(msg)
    if source.article_id == "campaigns":
        events = [_dark_event(source, item) for item in data["Campaigns"]]
        doc.content = {
            "events": events,
            "total": data["Total"],
            "page": data["Page"],
            "page_size": data["PageSize"],
        }
    else:
        event = _dark_event(source, data["Campaign"])
        if event["slug"] != source.article_id or not event["tiers"]:
            msg = "Missing or mismatched Dark and Darker campaign"
            raise ValueError(msg)
        doc.title = event["name"]
        doc.article_id = event["id"]
        doc.content = {"events": [event]}
    return doc
