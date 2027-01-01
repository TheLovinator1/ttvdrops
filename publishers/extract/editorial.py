"""Inert publisher articles, rich text and original publisher-hosted media."""

from __future__ import annotations

import json
import re
from datetime import date
from datetime import datetime
from typing import TYPE_CHECKING

from lxml import html

from publishers.extract.common import Document
from publishers.extract.common import blocks
from publishers.extract.common import parse_html
from publishers.extract.common import plain
from publishers.extract.common import public_url
from publishers.extract.common import timestamp
from publishers.extract.common import watch_minutes
from publishers.sources import resolve

if TYPE_CHECKING:
    from publishers.sources import Source

NARAKA_WATCH = re.compile(
    r"\b(?:for|watch)\s+(\d+\s*(?:hours?|minutes?|mins?))",
    re.IGNORECASE,
)
MARKDOWN_IMAGE = re.compile(r"!\[(.*?)\]\(([^)]+)\)")
MARKDOWN_LINK = re.compile(r"\[([^]]+)\]\(([^)]+)\)")


def _article(source: Source, raw: bytes) -> html.HtmlElement:
    root = html.fromstring(
        raw.decode("utf-8-sig"),
        parser=html.HTMLParser(no_network=True),
    )
    for canonical in root.xpath('//link[@rel="canonical"]/@href'):
        destination = resolve(public_url(source.url, canonical))
        if (
            not destination
            or destination.article_id != source.article_id
            or destination.publisher != source.publisher
        ):
            msg = "Publisher canonical URL does not identify this article"
            raise ValueError(msg)
    return root


def _body(doc: Document, node: html.HtmlElement) -> html.HtmlElement:
    # Preserve the publisher article itself, excluding unrelated page state.
    doc.html = html.tostring(node, encoding="utf-8", with_tail=False)
    return parse_html(doc.html)


def _naraka_tiers(article: list[dict]) -> list[dict]:
    section, period = "", ""
    tiers = []
    for index, block in enumerate(article):
        text = block["text"]
        if block["kind"] == "heading" and "drop" in text.casefold():
            section, period = text, ""
        elif re.search(
            r"\b(?:starts? from|event period|starts? on)\b",
            text,
            re.IGNORECASE,
        ) and re.search(r"\d", text):
            period = text
        elif block["kind"] == "row" and len(block["cells"]) >= 2:
            name, *rest = block["cells"]
            requirement = " ".join(rest)
            match = NARAKA_WATCH.search(requirement)
            if not name or not match:
                continue
            quantity = re.fullmatch(r"(.+?)\s*[*\u00d7]\s*(\d+)", name)
            tiers.append({
                "name": name,
                "quantity": int(quantity[2]) if quantity else None,
                "minutes": watch_minutes(match[1]),
                "section": section,
                "window": period or section,
                "condition": requirement,
                "block": index,
            })
    return tiers


def naraka(source: Source, raw: bytes) -> Document:
    """Archive the dated NARAKA article with each partner or weekly requirement.

    Returns:
        The extracted public article and its media references.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    root = _article(source, raw)
    body = root.get_element_by_id("NIE-art")
    title = plain(body.xpath(".//h1")[0])
    published = plain(body.find_class("article__date")[0]).strip("[]")
    published_date = date.fromisoformat(published.replace("/", "-"))
    doc = Document(source, title)
    content = _body(doc, body.find_class("article__content")[0])
    if "twitch" not in (title + " " + plain(content)).casefold():
        msg = "NARAKA article does not mention Twitch"
        raise ValueError(msg)
    article = blocks(content, doc)
    doc.content = {
        "article_date": published_date.isoformat(),
        "blocks": article,
        "tiers": _naraka_tiers(article),
    }
    return doc


def blizzard(source: Source, raw: bytes) -> Document:
    """Preserve the localized NewsArticle record and the matching article HTML.

    Returns:
        The extracted public article and its media references.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    root = _article(source, raw)
    metadata = {}
    for script in root.xpath('//script[@type="application/ld+json"]/text()'):
        try:
            record = json.loads(script)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and record.get("@type") == "NewsArticle":
            metadata = record
            break
    article = next(
        (el for el in root.find_class("Content") if el.tag == "article"),
        None,
    )
    if (
        article is None
        or not metadata.get("headline")
        or not article.find_class("blog")
    ):
        msg = "Missing Blizzard article or public metadata"
        raise ValueError(msg)
    doc = Document(
        source,
        metadata["headline"],
        source.article_id,
        timestamp(metadata.get("datePublished")),
        timestamp(metadata.get("dateModified")),
    )
    doc.save_public_json(metadata)
    for url in root.xpath('//meta[@property="og:image"]/@content'):
        doc.media(url, "cover", doc.title)
    body = _body(doc, article.find_class("blog")[0])
    doc.content = {"blocks": blocks(body, doc)}
    if not doc.content["blocks"]:
        msg = "Empty Blizzard article"
        raise ValueError(msg)
    return doc


def modern_armor(source: Source, raw: bytes) -> Document:
    """Keep instructions, FAQ and article screenshots without the game navigation.

    Returns:
        The extracted public article and its media references.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    root = _article(source, raw)
    section = root.find_class("news_post-body")[0]
    doc = Document(source, plain(section.find_class("news_page-heading")[0]))
    for url in root.xpath('//meta[@property="og:image"]/@content'):
        doc.media(url, "cover", doc.title)
    body = _body(doc, section)
    for image in list(body.iter("img")):
        if "/dcont/images/" not in image.get("src", ""):
            image.drop_tree()
    if "twitch" not in plain(body).casefold():
        msg = "Missing World of Tanks stream or guide content"
        raise ValueError(msg)
    doc.content = {"blocks": blocks(body, doc)}
    return doc


def _markdown(doc: Document, text: str) -> list:
    article = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line in {"<br>", "<br/>", "<br />"}:
            continue
        article.extend(
            {"kind": "media", "url": url, "text": match[1]}
            for match in MARKDOWN_IMAGE.finditer(line)
            if (url := doc.media(match[2], "inline", match[1]))
        )
        line = MARKDOWN_IMAGE.sub("", line).strip()
        if not line:
            continue
        links = [
            {"text": match[1], "url": url}
            for match in MARKDOWN_LINK.finditer(line)
            if (url := public_url(doc.source.url, match[2]))
        ]
        line = MARKDOWN_LINK.sub(r"\1", line)
        block = {"kind": "text", "text": plain(parse_html(line)).replace("**", "")}
        if line.startswith("#"):
            block.update(kind="heading", text=block["text"].lstrip("# "))
        elif line.startswith(("- ", "* ")):
            block.update(kind="item", text=block["text"][2:])
        if links:
            block["links"] = links
        article.append(block)
    return article


def ubisoft(source: Source, raw: bytes) -> Document:
    """Read the public Ubisoft news record, excluding user and navigation state.

    Returns:
        The extracted public article and its media references.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    match = re.search(r"window\.__PRELOADED_STATE__\s*=\s*", raw.decode())
    if not match:
        msg = "Missing Ubisoft news state"
        raise ValueError(msg)
    state, _end = json.JSONDecoder().raw_decode(raw.decode(), match.end())
    items = state["Updates"]["UpdatesDetailContainer"]["items"]
    record = next((row for row in items if row.get("id") == source.article_id), None)
    if not record or not record.get("content"):
        msg = "Missing Ubisoft article"
        raise ValueError(msg)
    published = datetime.strptime(
        record["date"].split(" (")[0],
        "%a %b %d %Y %H:%M:%S GMT%z",
    )
    doc = Document(source, record["title"], record["id"], published)
    doc.save_public_json({
        key: record[key]
        for key in ("id", "title", "date", "content", "abstract", "thumbnail")
        if key in record
    })
    doc.media((record.get("thumbnail") or {}).get("url"), "cover", doc.title)
    doc.content = {"blocks": _markdown(doc, record["content"])}
    return doc
