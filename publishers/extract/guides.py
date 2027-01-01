"""Publisher-specific reward guides with structured data in public HTML."""

from __future__ import annotations

import json
import re
from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from lxml import html

from core.nextjs import parse_next_stream
from publishers.extract.common import Document
from publishers.extract.common import blocks
from publishers.extract.common import objects
from publishers.extract.common import parse_html
from publishers.extract.common import public_url
from publishers.extract.common import timestamp

if TYPE_CHECKING:
    from collections.abc import Iterator

    from publishers.sources import Source

GOALS_TIER = re.compile(
    r"(\d+)\s*(½|1/2|\.5)?\s*hours?\s*(?:→|->|:)\s*(?:(\d+)\s*[x\u00d7]\s*)?(.+)",
    re.IGNORECASE,
)


def _records(raw: bytes) -> Iterator[dict]:
    rows, _stream = parse_next_stream(raw.decode("utf-8"))
    return objects(rows)


def goals(source: Source, raw: bytes) -> Document:
    """Extract weekend and FAQ blocks, distinguishing pack and player counts.

    Returns:
        The extracted public article and its media references.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    doc = Document(source, "GOALS Twitch Drops", html=raw)
    article, tiers = [], []
    heading = ""
    for obj in _records(raw):
        if isinstance(obj.get("backgroundImage"), str):
            doc.media(obj["backgroundImage"], "cover", doc.title)
        sections = obj.get("content")
        if (
            not isinstance(sections, list)
            or not sections
            or not isinstance(sections[0], dict)
        ):
            continue
        if sections[0].get("_type") != "block":
            continue
        for block in sections:
            if block.get("_type") == "image":
                ref = block.get("asset", {}).get("_ref", "")
                if match := re.fullmatch(r"image-([a-f0-9]+-\d+x\d+)-(\w+)", ref):
                    doc.media(
                        f"https://cdn.playgoals.com/sanity/images/{match[1]}.{match[2]}",
                        "guide",
                    )
                continue
            text = "".join(
                span.get("text", "") for span in block.get("children", [])
            ).strip()
            if not text:
                continue
            if block.get("style", "").startswith("h"):
                heading = text
                article.append({"kind": "heading", "text": text})
            elif match := GOALS_TIER.fullmatch(text):
                players = re.search(r"(\d+)\s+Players?\b", match[4], re.IGNORECASE)
                tiers.append({
                    "name": match[4],
                    "minutes": int(match[1]) * 60 + (30 if match[2] else 0),
                    "packs": int(match[3] or 1),
                    "players": int(players[1]) if players else None,
                    "window": heading,
                    "label": text,
                })
            else:
                article.append({"kind": "text", "text": text})
    if not tiers:
        msg = "GOALS guide has no watch tiers"
        raise ValueError(msg)
    doc.title = f"GOALS Twitch Drops · {tiers[0]['window']}"
    doc.content = {"tiers": tiers, "blocks": article}
    return doc


def standoff(source: Source, raw: bytes) -> Document:
    """Keep the possible contents of the advertised crate grouped by rarity.

    Returns:
        The extracted public article and its media references.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    doc = Document(source, "Standoff 2 | Twitch Drops", html=raw)
    for obj in _records(raw):
        page = obj.get("twitchDropsPage")
        if not isinstance(page, dict):
            continue
        for name in ("hero", "info", "rewards", "steps"):
            section = page.get(name, {})
            for device, url in section.get("background", section).items():
                if isinstance(url, str):
                    doc.media(
                        url,
                        "cover" if name == "hero" and device == "desktop" else name,
                        device,
                    )
        banner = page.get("rewardsBanner")
        if not banner or not banner.get("rewardsList"):
            continue
        doc.title = page["hiddenTitle"]
        steps = page.get("stepsBanner", {})
        about = page.get("aboutSection", {})
        doc.content = {
            "description": about.get("description", ""),
            "blocks": [
                {"kind": "heading", "text": steps.get("title", "")},
                *[
                    {"kind": "item", "text": f"{step['title']} · {step['description']}"}
                    for step in steps.get("steps", {}).values()
                ],
                {"kind": "text", "text": steps.get("description", "")},
            ],
            "pool_title": banner["rewardsListTitle"],
            "conditions": banner["description"],
            "possible_rewards": [
                {"rarity": group["title"], "items": group["rewards"]}
                for group in banner["rewardsList"].values()
            ],
        }
    if not doc.content:
        msg = "Standoff 2 guide has no reward pool"
        raise ValueError(msg)
    return doc


def spellcasters(source: Source, raw: bytes) -> Document:
    """Keep the beta redemption steps and FAQ, excluding unrelated site navigation.

    Returns:
        The extracted public article and its media references.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    for obj in _records(raw):
        if obj.get("Step2Title") and obj.get("FAQItems"):
            doc = Document(
                source,
                f"Spellcasters Chronicles · {obj['PageTitle']}",
                html=raw,
            )
            doc.media(obj.get("BackgroundAsset", {}).get("url"), "cover", doc.title)
            article = [
                {
                    "kind": "item",
                    "text": f"{obj[f'Step{i}Label']} · {obj[f'Step{i}Title']}",
                }
                for i in range(1, 6)
                if obj.get(f"Step{i}Title")
            ]
            if streams := [
                item["Name"] for item in obj.get("StreamList", []) if item.get("Name")
            ]:
                article.append({"kind": "text", "text": ", ".join(streams)})
            if help_link := obj.get("KeyRedeemHelpLink"):
                article.append({
                    "kind": "text",
                    "text": obj.get("LabelKeyPlaceholder", ""),
                    "links": [
                        {
                            "text": help_link["Text"],
                            "url": public_url(source.url, help_link.get("URL")),
                        },
                    ],
                })
            for item in obj["FAQItems"]:
                article.append({"kind": "heading", "text": item["Question"]})
                article.extend(
                    {
                        "kind": "text",
                        "text": "".join(
                            node.get("text", "") for node in objects(paragraph)
                        ),
                    }
                    for paragraph in item["Answer"]
                )
            doc.content = {"blocks": article}
            return doc
    msg = "Missing Spellcasters beta guide or FAQ"
    raise ValueError(msg)


def _last_flag_times(text: str) -> str:
    # The publisher gives a Pacific wall-clock time, including the DST label.
    value = text.partition(":")[2].strip().replace(".", "").upper()
    moment = datetime.strptime(value[:-4], "%B %d, %Y AT %I:%M %p").replace(
        tzinfo=ZoneInfo("America/Los_Angeles"),
    )
    if moment.tzname() != value[-3:]:
        msg = "Inconsistent Last Flag event timezone"
        raise ValueError(msg)
    return moment.astimezone(UTC).isoformat()


def last_flag(source: Source, raw: bytes) -> Document:
    """Read the launch article plus the matching Storyblok record in Nuxt state.

    Returns:
        The extracted public article and its media references.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    root = html.fromstring(raw.decode("utf-8"), parser=html.HTMLParser(no_network=True))
    records = json.loads(root.get_element_by_id("__NUXT_DATA__").text)
    story = next(
        (
            row
            for row in records
            if isinstance(row, dict)
            and "full_slug" in row
            and records[row["full_slug"]] == "news/twitch-drops"
        ),
        None,
    )
    if not story:
        msg = "Missing Last Flag launch article"
        raise ValueError(msg)
    doc = Document(
        source,
        records[story["name"]],
        records[story["uuid"]],
        timestamp(records[story["published_at"]]),
        timestamp(records[story["updated_at"]]),
        html=raw,
    )
    cover = records[records[story["content"]]["image"]]
    doc.media(records[cover["filename"]], "cover", doc.title)
    for url in root.xpath('//meta[@property="og:image"]/@content'):
        doc.media(url, "social", doc.title)
    body = root.find_class("article-content")[0]
    article = blocks(parse_html(html.tostring(body, encoding="utf-8")), doc)
    tiers = []
    doc.content = {
        "slug": records[story["full_slug"]],
        "blocks": article,
        "tiers": tiers,
    }
    for block in article:
        text = block["text"]
        if text.startswith("Drops Begin:"):
            doc.content["start"] = _last_flag_times(text)
        elif text.startswith("Drops End:"):
            doc.content["end"] = _last_flag_times(text)
        elif match := re.fullmatch(r"(\d+) hours?: (.*)", text):
            tiers.append({
                "minutes": int(match[1]) * 60,
                "name": match[2],
                "items": re.split(r", (?:and )?", match[2]),
            })
        elif block["kind"] == "media" and tiers and "media_url" not in tiers[-1]:
            tiers[-1]["media_url"] = block["url"]
    if not tiers:
        msg = "Last Flag article has no reward groups"
        raise ValueError(msg)
    return doc
