"""Decode one public record, excluding app shells and login/error responses."""

from __future__ import annotations

from typing import TYPE_CHECKING

from lxml import html
from lxml.etree import ParserError

from publishers.extract import editorial
from publishers.extract import events
from publishers.extract import guides
from publishers.extract import naver
from publishers.extract.warships import warships
from publishers.sources import Publisher

if TYPE_CHECKING:
    from publishers.extract.common import Document
    from publishers.sources import Source

READERS = {
    Publisher.CHZZK: naver.post,
    Publisher.NAVER: naver.feed,
    Publisher.NPAY: naver.npay,
    Publisher.GOALS: guides.goals,
    Publisher.STANDOFF: guides.standoff,
    Publisher.LAST_FLAG: guides.last_flag,
    Publisher.SPELLCASTERS: guides.spellcasters,
    Publisher.ENSHROUDED: events.enshrouded,
    Publisher.DREAMLIGHT: events.dreamlight,
    Publisher.UFL: events.ufl,
    Publisher.DARK: events.dark_and_darker,
    Publisher.GW2: events.guild_wars,
    Publisher.NARAKA: editorial.naraka,
    Publisher.BLIZZARD: editorial.blizzard,
    Publisher.UBISOFT: editorial.ubisoft,
    Publisher.MODERN_ARMOR: editorial.modern_armor,
}


def extract(source: Source, raw: bytes, body: bytes = b"") -> Document:
    """Parse both halves of a news article or a standalone document.

    Returns:
        The validated public revision.

    Raises:
        ValueError: A mandatory field is missing or malformed.
    """
    try:
        if source.publisher == Publisher.WARSHIPS:
            return warships(source, raw, body)
        doc = READERS[source.publisher](source, raw)
        if doc.html and b"og:video" in raw:
            root = html.fromstring(
                raw.decode("utf-8-sig"),
                parser=html.HTMLParser(no_network=True),
            )
            for url in root.xpath(
                '//meta[@property="og:video" or @property="og:video:url" or @property="og:video:secure_url"]/@content',
            ):
                doc.media(url, "video")
    except (
        AttributeError,
        KeyError,
        TypeError,
        IndexError,
        OverflowError,
        RecursionError,
        ParserError,
    ) as exc:
        msg = f"Invalid {source.publisher.label} article structure"
        raise ValueError(msg) from exc
    else:
        return doc
