"""Publisher-independent document, media, and plain-text extraction helpers."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING
from urllib.parse import urldefrag
from urllib.parse import urljoin
from urllib.parse import urlsplit

from lxml import html

from publishers.sources import MEDIA_HOSTS

if TYPE_CHECKING:
    from collections.abc import Iterator

    from core.types import JsonValue
    from publishers.sources import Source


def timestamp(value: str | int | None) -> datetime | None:
    """Parse UTC seconds, milliseconds, or a time with an explicit timezone.

    Returns:
        The timezone-aware UTC time, or None for an absent value.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    if value in {None, ""}:
        return None
    if isinstance(value, int):
        return datetime.fromtimestamp(value / 1000 if value > 10**11 else value, UTC)
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        msg = "Publisher time is missing a timezone"
        raise ValueError(msg)
    return parsed.astimezone(UTC)


def public_url(base: str, link: str | None) -> str:
    """Keep regular HTTP links without credentials or executable schemes.

    Returns:
        The resolved HTTP URL, or an empty string for an unsupported link.
    """
    if not link or not isinstance(link, str) or link.strip().startswith("#"):
        return ""
    try:
        url = urljoin(base, link.strip())
        parts = urlsplit(url)
        if (
            parts.scheme in {"http", "https"}
            and parts.hostname
            and not (parts.username or parts.password)
            and not parts.port
            and len(url) <= 2048
        ):
            return url
    except ValueError:
        return ""
    return ""


@dataclass
class Document:
    """The public material from one fetch, ready to persist in one transaction."""

    source: Source
    title: str
    article_id: str = ""
    published_at: datetime | None = None
    revised_at: datetime | None = None
    raw_json: bytes = b""
    html: bytes = b""
    content: dict = field(default_factory=dict)
    assets: dict[str, tuple[str, str]] = field(default_factory=dict)

    def media(self, link: str | None, role: str, caption: str = "") -> str:
        """Resolve relative URLs and preserve first-use order without duplicates.

        Returns:
            The accepted media URL, or an empty string when the host is unsupported.
        """
        url = urldefrag(public_url(self.source.url, link)).url
        if not url:
            return ""
        parts = urlsplit(url)
        if parts.hostname not in MEDIA_HOSTS[self.source.publisher]:
            return ""
        url = parts._replace(scheme="https").geturl()
        if url not in self.assets or role == "reward":
            self.assets[url] = (role, caption or "")
        return url

    def save_public_json(self, record: dict) -> None:
        """Serialize a field allowlist instead of retaining any surrounding state."""
        self.raw_json = json.dumps(record, ensure_ascii=False, sort_keys=True).encode()


def objects(value: JsonValue) -> Iterator[dict]:
    """Visit data objects in their original order, independent of framework IDs.

    Yields:
        Each nested data object in its original traversal order.
    """
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from objects(child)


def parse_html(data: bytes | str) -> html.HtmlElement:
    """Read an inert HTML tree without network access, scripts, or styles.

    Returns:
        The inert article tree with executable elements removed.
    """
    parser = html.HTMLParser(encoding="utf-8", no_network=True, remove_comments=True)
    root = html.fragment_fromstring(data, create_parent="div", parser=parser)
    for node in root.xpath(
        './/script|.//style|.//custom-script|.//component[@is="style"]|.//iframe|.//noscript|.//svg',
    ):
        node.drop_tree()
    return root


def plain(node: html.HtmlElement) -> str:
    """Strip layout whitespace while preserving word boundaries around inline text.

    Returns:
        The article text with normalized whitespace.
    """
    return " ".join(node.text_content().split())


def blocks(root: html.HtmlElement, doc: Document) -> list[dict]:
    """Preserve article order, headings, lists, table cells, and original media.

    The display layer only handles these small typed blocks. Publisher HTML
    and arbitrary attributes are never interpreted as application markup.


    Returns:
        The ordered text, table and media blocks.
    """
    result: list[dict] = []
    if root.text and root.text.strip():
        result.append({"kind": "text", "text": root.text.strip()})
    for br in root.iter("br"):
        br.tail = "\n" + (br.tail or "")
    for node in root.iterdescendants():
        tag = node.tag
        if tag in {"img", "vue-image", "video", "source"}:
            if tag == "source" and node.getparent().tag != "video":
                continue
            if tag == "video" and node.get("poster"):
                doc.media(node.get("poster"), "poster")
            if node.get("width", "").isdigit() and int(node.get("width")) <= 32:
                continue
            src = (
                node.get("sourcefull")
                or node.get("data-src")
                or node.get("src")
                or node.get("source")
            )
            parent = node.getparent()
            if parent.tag == "a" and re.search(
                r"\.(?:jpg|jpeg|png|gif|webp|avif)(?:\?|$)",
                parent.get("href", ""),
                re.IGNORECASE,
            ):
                src = parent.get("href")
            caption = (
                node.get("alt") or node.get("description") or node.get("title") or ""
            )
            role = "video" if tag in {"source", "video"} else "inline"
            if url := doc.media(src, role, caption):
                result.append({"kind": "media", "url": url, "text": caption})
        elif tag == "vue-gallery":
            for item in json.loads(node.get(":items", "[]")):
                caption = item.get("title", "")
                if url := doc.media(item.get("full"), "inline", caption):
                    result.append({"kind": "media", "url": url, "text": caption})
        elif tag == "tr":
            cells = [plain(cell) for cell in node.xpath("./td|./th")]
            if any(cells):
                result.append({
                    "kind": "row",
                    "cells": cells,
                    "text": " | ".join(cells),
                })
        elif tag in {
            "p",
            "li",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "figcaption",
            "div",
            "blockquote",
            "dt",
            "dd",
        }:
            if (
                node.xpath("ancestor::td|ancestor::th")
                or node.find(
                    ".//p",
                )
                is not None
                or node.xpath("./div|./ul|./ol|./h1|./h2|./h3|./h4|./table")
            ):
                continue
            text = "\n".join(
                filter(
                    None,
                    (
                        " ".join(line.split())
                        for line in node.text_content().splitlines()
                    ),
                ),
            )
            if not text:
                continue
            block = {"kind": "text", "text": text}
            if tag.startswith("h"):
                block.update(kind="heading", level=int(tag[1]))
            elif tag == "li":
                block["kind"] = "item"
            links = [
                {"text": plain(anchor), "url": url}
                for anchor in node.iter("a")
                if (url := public_url(doc.source.url, anchor.get("href")))
            ]
            if links:
                block["links"] = links
            result.append(block)
    return result


def watch_minutes(label: str) -> int | None:
    """Return a duration for an explicit watch label, preserving missing tiers."""
    parts = re.findall(
        r"(\d+)\s*(h(?:ours?)?|m(?:in(?:ute)?s?)?)(?![a-z])",
        label,
        re.IGNORECASE,
    )
    if not parts:
        return None
    return sum(
        int(number) * (60 if unit[0].lower() == "h" else 1) for number, unit in parts
    )
