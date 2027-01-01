"""World of Warships regional news JSON and its companion HTML fragment."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from publishers.extract.common import Document
from publishers.extract.common import blocks
from publishers.extract.common import parse_html
from publishers.extract.common import plain
from publishers.extract.common import timestamp

if TYPE_CHECKING:
    from lxml.html import HtmlElement

    from publishers.sources import Source

UPDATE = re.compile(r"\bUpdate\s+(\d{1,2}\.\d{1,2})\b", re.IGNORECASE)
WATCH = re.compile(r"\b(\d+)\s*(minutes?|mins?|hours?)\b", re.IGNORECASE)
ENTITY_FIELD = re.compile(r"""['"]?\b(id|type|amount)['"]?\s*:\s*['"]?([\w.-]+)""")


def _expand_widgets(root: HtmlElement) -> None:
    """Replace Vue placeholders with readable quantities and absolute times."""
    for node in root.iter("vue-wows-entity"):
        item = dict(ENTITY_FIELD.findall(node.get(":entity", "")))
        if not item.get("id"):
            continue
        name = plain(node)
        if not name or name.startswith("Entity "):
            name = f"{item.get('type', 'Item')} {item['id']}"
        if item.get("amount"):
            name = f"{item['amount']} \u00d7 {name}"
        node.text = name
    for node in root.iter("vue-local-time"):
        times = [
            f"{entry.get('title', '').strip()} {moment:%Y-%m-%d %H:%M UTC}".strip()
            for entry in json.loads(node.get("time-list", "[]"))
            if (moment := timestamp(entry.get("date")))
        ]
        if times:
            node.text = " — ".join(times)


def _twitch_tiers(article: list[dict]) -> list[dict]:
    """Recognize both older table rows and the newer illustrated drop cards.

    Returns:
        The matching archived records and their public metadata.
    """
    separate = any(
        item["kind"] == "heading" and item["text"].lower() == "twitch drops"
        for item in article
    )
    platform = "general" if separate else "twitch"
    heading = ""
    window = ""
    tiers = []
    for index, block in enumerate(article):
        text = block["text"]
        if block["kind"] == "heading":
            heading, window = text, ""
            if block["level"] <= 2:
                for site in ("discord", "youtube", "twitch"):
                    if site in heading.casefold():
                        platform = site
                        break
                else:
                    platform = "general" if separate else "twitch"
        block["section"] = platform
        if platform != "twitch":
            continue
        if match := re.search(
            r"(?:Drop window|When)\s*:?\s*(.*?)(?:\s+How\b|$)",
            text,
            re.IGNORECASE,
        ):
            window = match[1].strip()
        if not re.search(r"\bwatch(?:ing)?\b|watch time", text, re.IGNORECASE):
            continue
        for match in WATCH.finditer(text):
            minutes = int(match[1]) * (60 if match[2].lower().startswith("hour") else 1)
            tiers.append({
                "name": heading or "Twitch Drops",
                "minutes": minutes,
                "window": window,
                "block": index,
            })
        window = ""
    return tiers


def warships(source: Source, raw: bytes, body: bytes) -> Document:
    """Keep both original responses and the Twitch portion's ordered watch tiers.

    Returns:
        The extracted public article and its media references.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    data = json.loads(raw)
    if (
        not isinstance(data, dict)
        or data.get("slug") != source.article_id
        or not data.get("id")
    ):
        msg = "Warships response does not identify the requested article"
        raise ValueError(msg)
    root = parse_html(body)
    text = plain(root).lower()
    twitch = "twitch" in text
    # Some linked tournament announcements give the schedule and prizes
    # without promising a Twitch drop. Keep the article as general context.
    if (
        not data.get("title")
        or not root.xpath(".//p|.//tr|.//li")
        or not (twitch or ("tournament" in text and "prize" in text))
    ):
        msg = "Missing Warships event article or Twitch content"
        raise ValueError(msg)
    doc = Document(
        source,
        data["title"],
        str(data["id"]),
        timestamp(data["published_at"]),
        timestamp(data.get("updated_at")),
        raw_json=raw,
        html=body,
    )
    for key, role in (
        ("image_url", "cover"),
        ("preview_image_url", "preview"),
        ("narrow_image_url", "narrow"),
        ("background_media_url", "background"),
    ):
        doc.media(data.get(key), role, data["title"])
    _expand_widgets(root)
    article = blocks(root, doc)
    tiers = _twitch_tiers(article) if twitch else []
    twitch_text = " ".join(
        block["text"] for block in article if block.get("section") == "twitch"
    )
    match = UPDATE.search(doc.title) or UPDATE.search(twitch_text)
    doc.content = {
        "region": urlsplit(source.url).hostname,
        "slug": data["slug"],
        "description": data.get("description") or "",
        "update": match[1] if match else "",
        "blocks": article,
        "tiers": tiers,
    }
    return doc
