"""Extract structured Overwatch rewards-guide content from Next.js HTML."""

from __future__ import annotations

import re
from datetime import UTC
from datetime import date
from datetime import datetime
from html import unescape
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from urllib.parse import SplitResult
from urllib.parse import parse_qs
from urllib.parse import unquote
from urllib.parse import urldefrag
from urllib.parse import urljoin
from urllib.parse import urlsplit

from core.nextjs import parse_next_stream

if TYPE_CHECKING:
    from collections.abc import Iterator

    from core.types import JsonValue


VOID_TAGS = frozenset({
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
})
WATCH_RE = re.compile(
    r"^Watch\s+\d+(?:\.\d+)?\s*(?:Mins?|Minutes?|Hours?|Hrs?)\b",
    re.IGNORECASE,
)
DATE_RE = re.compile(
    r"(?<![\d/])(\d{1,2})/(\d{1,2})(?:\s*[-\u2013\u2014]\s*(\d{1,2})/(\d{1,2}))?(?![\d/])",
)
NAMED_RANGE = re.compile(
    r"\b([A-Za-z]{3,9})\s*(\d{1,2})(?:st|nd|rd|th|s)?\s*(?:[-\u2013\u2014]|to|through)\s*"
    r"(?:([A-Za-z]{3,9})\s*)?(\d{1,2})(?:st|nd|rd|th)?\b",
    re.IGNORECASE,
)
MONTHS = {
    name.casefold(): number
    for number in range(1, 13)
    for name in (
        date(2000, number, 1).strftime("%b"),
        date(2000, number, 1).strftime("%B"),
    )
}
YEAR_RE = re.compile(r"\b(20\d{2})\b")
MEDIA_SUFFIXES = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".avif",
    ".svg",
    ".mp4",
    ".webm",
)

type Attributes = list[tuple[str, str | None]]


def html_text(value: str) -> str:
    """Return readable text from an embedded HTML fragment."""
    value = re.sub(r"<br\s*/?>", "\n", value, flags=re.IGNORECASE)
    value = re.sub(
        r"</?(?:p|div|li|ul|ol|h[1-6]|section|article|tr|td|th|blockquote)\b[^>]*>",
        "\n",
        value,
        flags=re.IGNORECASE,
    )
    text = unescape(re.sub(r"<[^>]+>", "", value))
    return " ".join(text.split())


def _split_media_url(base_url: str, reference: str) -> tuple[str, SplitResult]:
    url = urldefrag(urljoin(base_url, reference)).url
    return url, urlsplit(url)


def _decode_media_url(base_url: str, reference: str) -> str | None:
    reference = reference.strip()
    if not reference or reference.startswith(("#", "data:", "javascript:")):
        return None
    try:
        url, parsed = _split_media_url(base_url, reference)
    except ValueError:
        return None
    if (
        parsed.hostname in {"esports.overwatch.com", "localhost"}
        and parsed.path == "/_next/image"
    ):
        source = parse_qs(parsed.query).get("url", [""])[0]
        if source:
            return _decode_media_url(base_url, unquote(source))
    if parsed.scheme in {"http", "https"} and parsed.hostname and len(url) <= 2048:
        return url
    return None


class DocumentParser(HTMLParser):
    """Preserve a document tree and collect its media references."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.root: dict = {"tag": "document", "attrs": {}, "children": []}
        self.stack = [self.root]
        self.assets: set[str] = set()

    def handle_starttag(self, tag: str, attrs: Attributes) -> None:
        """Record an element and collect any media references it declares."""
        fields = dict(attrs)
        node = {"tag": tag, "attrs": fields, "children": []}
        self.stack[-1]["children"].append(node)
        if tag not in VOID_TAGS and len(self.stack) < 256:
            self.stack.append(node)
        references: list[str | None] = []
        if tag in {"img", "video", "audio", "source", "track", "input"}:
            references.extend(fields.get(key) for key in ("src", "poster", "data-src"))
        if tag in {"img", "source"}:
            references.extend(
                part.strip().split()[0]
                for part in (fields.get("srcset") or "").split(",")
                if part.strip()
            )
        if tag == "meta" and fields.get("property") in {"og:image", "twitter:image"}:
            references.append(fields.get("content"))
        references.extend(
            re.findall(
                r"url\(\s*['\"]?([^)'\"]+)",
                fields.get("style") or "",
                flags=re.IGNORECASE,
            ),
        )
        for reference in references:
            if reference:
                self._collect(reference)

    def _collect(self, reference: str) -> None:
        url = _decode_media_url(self.base_url, reference)
        if url:
            self.assets.add(url)

    def handle_startendtag(self, tag: str, attrs: Attributes) -> None:
        """Record a self-closing element without leaving it on the stack."""
        depth = len(self.stack)
        self.handle_starttag(tag, attrs)
        del self.stack[depth:]

    def handle_endtag(self, tag: str) -> None:
        """Close the matching element and any unclosed descendants."""
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index]["tag"] == tag:
                del self.stack[index:]
                break

    def handle_data(self, data: str) -> None:
        """Keep non-whitespace text nodes for fallback extraction."""
        if data.strip():
            self.stack[-1]["children"].append(data)


def parse_document(source_url: str, html: bytes) -> DocumentParser:
    """Parse HTML into a navigable tree and collect referenced media.

    Returns:
        The completed parser with its root tree and media set.
    """
    parser = DocumentParser(source_url)
    parser.feed(html.decode("utf-8", errors="replace").replace("\x00", "\ufffd"))
    parser.close()
    return parser


def _is_element(value: JsonValue) -> bool:
    return isinstance(value, list) and len(value) >= 4 and value[0] == "$"


def _props(element: JsonValue) -> dict:
    return element[3] if isinstance(element[3], dict) else {}


def _element_children(element: JsonValue) -> JsonValue:
    return _props(element).get("children")


def _iter_elements(value: JsonValue) -> Iterator[list]:
    if _is_element(value):
        yield value
        yield from _iter_elements(_element_children(value))
    elif isinstance(value, list):
        for item in value:
            if _is_element(item) or isinstance(item, list):
                yield from _iter_elements(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key == "children" and isinstance(item, (list, dict)):
                yield from _iter_elements(item)


def _element_text(value: JsonValue) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool) or value is None:
        return ""
    if _is_element(value):
        props = _props(value)
        embedded = props.get("dangerouslySetInnerHTML")
        if isinstance(embedded, dict) and isinstance(embedded.get("__html"), str):
            return html_text(embedded["__html"])
        return _element_text(props.get("children"))
    if isinstance(value, dict):
        return ""
    if isinstance(value, list):
        return " ".join(text for item in value if (text := _element_text(item).strip()))
    return ""


def _element_class(element: list) -> str:
    value = _props(element).get("className") or _props(element).get("class") or ""
    return value if isinstance(value, str) else ""


def _embedded_html(element: JsonValue) -> str:
    if not _is_element(element):
        return ""
    embedded = _props(element).get("dangerouslySetInnerHTML")
    if isinstance(embedded, dict) and isinstance(embedded.get("__html"), str):
        return embedded["__html"]
    return ""


def _first_embedded_html(element: JsonValue) -> str:
    if _is_element(element):
        if value := _embedded_html(element):
            return value
        children = _element_children(element)
        if children is not None and (value := _first_embedded_html(children)):
            return value
    elif isinstance(element, list):
        if _is_element(element):
            return _first_embedded_html(element)
        for child in element:
            if value := _first_embedded_html(child):
                return value
    elif isinstance(element, dict):
        for child in element.values():
            if value := _first_embedded_html(child):
                return value
    return ""


def _element_attr(element: list, name: str) -> str:
    value = _props(element).get(name)
    return value if isinstance(value, str) else ""


def _is_media_url(url: str) -> bool:
    parsed = urlsplit(url)
    return (
        parsed.path.lower().endswith(MEDIA_SUFFIXES)
        or parsed.hostname == "a.storyblok.com"
    )


def _element_image_url(element: JsonValue, base_url: str) -> str:
    for node in _iter_elements(element):
        props = _props(node)
        tag = node[1] if isinstance(node[1], str) else ""
        candidates: list[str] = []
        if tag in {"$L14", "img", "image", "Picture"}:
            candidates.extend(
                props.get(key)
                for key in ("src", "url", "filename", "image")
                if isinstance(props.get(key), str)
            )
        for candidate in candidates:
            if (url := _decode_media_url(base_url, candidate)) and _is_media_url(url):
                return url
    return ""


def _media_references(element: JsonValue, base_url: str) -> set[str]:
    """Return media referenced by element properties in a React element tree."""
    found: set[str] = set()
    if _is_element(element):
        props = _props(element)
        for key in ("src", "poster", "filename", "image", "url"):
            candidate = props.get(key)
            if (
                isinstance(candidate, str)
                and (url := _decode_media_url(base_url, candidate))
                and _is_media_url(url)
            ):
                found.add(url)
        found |= _media_references(_element_children(element), base_url)
    elif isinstance(element, list):
        for item in element:
            found |= _media_references(item, base_url)
    elif isinstance(element, dict):
        for item in element.values():
            found |= _media_references(item, base_url)
    return found


def _watch_text(element: list) -> str:
    candidates = []
    for node in _iter_elements(element):
        text = " ".join(_element_text(node).split())
        if WATCH_RE.fullmatch(text):
            candidates.append(text)
    if candidates:
        return min(candidates, key=len)
    full = " ".join(_element_text(element).split())
    match = re.search(
        r"Watch\s+\d+(?:\.\d+)?\s*(?:Mins?|Minutes?|Hours?|Hrs?)\b",
        full,
        re.IGNORECASE,
    )
    return match.group(0) if match else ""


def _cards_in(element: JsonValue, base_url: str) -> list[dict]:
    candidates = [
        node
        for node in _iter_elements(element)
        if _element_image_url(node, base_url) and _watch_text(node)
    ]
    candidate_ids = {id(node) for node in candidates}
    minimal = []
    for node in candidates:
        children = _element_children(node)
        if any(
            id(descendant) in candidate_ids
            for descendant in _iter_elements(children)
            if descendant is not node
        ):
            continue
        minimal.append(node)
    cards: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for card in minimal:
        watch = _watch_text(card)
        image_url = _element_image_url(card, base_url)
        name = ""
        for node in _iter_elements(card):
            if "line-clamp-2" in _element_class(node):
                name = " ".join(_element_text(node).split())
                if name:
                    break
        if not name:
            name = " ".join(_element_text(card).split()).replace(watch, "", 1).strip()
        name = " ".join(name.split())
        key = (name, watch, image_url)
        if (not name and not watch) or key in seen:
            continue
        seen.add(key)
        cards.append({
            "name": name,
            "watch_time": watch,
            "image_url": image_url,
        })
    return cards


def _parse_date_range(label: str, fallback_year: int) -> tuple[str, str]:
    if match := DATE_RE.search(label):
        first, start_day, last, end_day = match.groups()
        start_month, end_month = int(first), int(last) if last else None
    elif match := NAMED_RANGE.search(label):
        first, start_day, last, end_day = match.groups()
        start_month = MONTHS.get(first.casefold(), 0)
        end_month = MONTHS.get((last or first).casefold(), 0)
    else:
        return "", ""
    year_match = YEAR_RE.search(label)
    year = int(year_match.group(1)) if year_match else fallback_year
    end_year = year + (end_month < start_month) if end_month is not None else year
    try:
        start = date(year, start_month, int(start_day))
        end = (
            date(end_year, end_month, int(end_day))
            if end_month is not None and end_day
            else start
        )
    except ValueError:
        return "", ""
    if end < start:
        return "", ""
    return start.isoformat(), end.isoformat()


def _group_range(title: str, description: str, captured_at: date) -> tuple[str, str]:
    # Older broadcasts sometimes put the dates only in the supporting line.
    start, end = _parse_date_range(title, captured_at.year)
    if start:
        return start, end
    year = YEAR_RE.search(title)
    return _parse_date_range(description, int(year[1]) if year else captured_at.year)


def _main_sections(rows: list[JsonValue]) -> list[list]:
    candidates: list[list] = []

    def visit(value: JsonValue) -> None:
        if isinstance(value, list):
            direct_sections = [
                item for item in value if _is_element(item) and item[1] == "section"
            ]
            if len(direct_sections) >= 2:
                candidates.append(direct_sections)
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            for item in value.values():
                visit(item)

    for row in rows:
        visit(row)
    if candidates:
        return max(candidates, key=len)
    for row in rows:
        sections = [node for node in _iter_elements(row) if node[1] == "section"]
        if len(sections) >= 2:
            return sections
    return []


def _rsc_parents(sections: list[list[JsonValue]]) -> dict[int, list[JsonValue]]:
    parents: dict[int, list[JsonValue]] = {}

    def index(value: JsonValue, parent: list[JsonValue] | None = None) -> None:
        if _is_element(value):
            if parent is not None:
                parents[id(value)] = parent
            index(_element_children(value), value)
        elif isinstance(value, list):
            for child in value:
                index(child, parent)

    for section in sections:
        index(section)
    return parents


def _rsc_pick_sections(
    sections: list[list[JsonValue]],
) -> tuple[
    list[JsonValue] | None,
    list[JsonValue] | None,
    list[JsonValue] | None,
    list[JsonValue] | None,
]:
    def text_of(section: list[JsonValue]) -> str:
        return " ".join(_element_text(section).split())

    hero = next(
        (
            section
            for section in sections
            if any(node[1] == "h1" for node in _iter_elements(section))
            and _element_attr(section, "id") != "faq"
        ),
        None,
    )
    howto = next(
        (section for section in sections if "HOW IT WORKS" in text_of(section).upper()),
        None,
    )
    faq_section = next(
        (
            section
            for section in sections
            if _element_attr(section, "id") == "faq"
            or "ANY QUESTIONS?" in text_of(section).upper()
        ),
        None,
    )
    excluded_ids = {id(item) for item in (hero, howto, faq_section) if item is not None}
    rewards_section = next(
        (
            section
            for section in sections
            if id(section) not in excluded_ids
            and (
                "VIEWERSHIP INCENTIVES" in text_of(section).upper()
                or any(
                    "text-[38px]" in _element_class(node)
                    or "text-[44px]" in _element_class(node)
                    for node in _iter_elements(section)
                )
            )
        ),
        None,
    )
    return hero, howto, faq_section, rewards_section


def _rsc_header(
    hero: list[JsonValue] | None,
    sections: list[list[JsonValue]],
    base_url: str,
) -> tuple[str, str, str, str]:
    heading = None
    if hero is not None:
        heading = next(
            (node for node in _iter_elements(hero) if node[1] == "h1"),
            None,
        )
    if heading is None:
        heading = next(
            (
                node
                for section in sections
                for node in _iter_elements(section)
                if node[1] == "h1"
            ),
            None,
        )
    title = " ".join(_element_text(heading).split()) if heading else ""
    intro_html = ""
    intro_text = ""
    hero_image_url = ""
    if hero is not None:
        intro_html = _first_embedded_html(hero)
        intro_text = html_text(intro_html)
        hero_image_url = _element_image_url(hero, base_url)
    return title, intro_html, intro_text, hero_image_url


def _rsc_howto(howto: list[JsonValue] | None) -> tuple[list[dict], list[dict]]:
    steps: list[dict] = []
    notes: list[dict] = []
    if howto is None:
        return steps, notes
    seen_cards: set[int] = set()
    for node in _iter_elements(howto):
        if "bg-[#fafafa]" not in _element_class(node) or id(node) in seen_cards:
            continue
        seen_cards.add(id(node))
        spans = [
            item
            for item in _iter_elements(node)
            if item[1] == "span"
            and "bignoodletoo" in _element_class(item)
            and " ".join(_element_text(item).split())
        ]
        if not spans:
            continue
        badge = " ".join(_element_text(spans[0]).split())
        body = " ".join(_element_text(spans[1]).split()) if len(spans) > 1 else ""
        links = []
        for item in _iter_elements(node):
            if item[1] == "a":
                href = _element_attr(item, "href")
                if href and href not in links:
                    links.append(href)
        steps.append({
            "title": badge,
            "text": " ".join(_element_text(node).split()),
            "body": body,
            "links": links,
        })
    seen_notes: set[tuple[str, str]] = set()
    for node in _iter_elements(howto):
        value = _embedded_html(node)
        if not value:
            continue
        text = html_text(value)
        if not text or (value, text) in seen_notes:
            continue
        seen_notes.add((value, text))
        notes.append({"html": value, "text": text})
    return steps, notes


def _rsc_group(
    heading_node: list[JsonValue],
    parents: dict[int, list[JsonValue]],
    base_url: str,
    captured_at: date,
) -> dict | None:
    group_title = " ".join(_element_text(heading_node).split())
    group_root = heading_node
    cards: list[dict] = []
    while (parent := parents.get(id(group_root))) is not None:
        if parent[1] == "section":
            break
        group_root = parent
        if found := _cards_in(group_root, base_url):
            cards = found
            break
    if not cards:
        return None
    description = ""
    for node in _iter_elements(group_root):
        if "text-[18px]" in _element_class(node):
            text = " ".join(_element_text(node).split())
            if text and text not in {card["watch_time"] for card in cards}:
                description = text
                break
    starts_on, ends_on = _group_range(group_title, description, captured_at)
    return {
        "title": group_title,
        "description": description,
        "starts_on": starts_on,
        "ends_on": ends_on,
        "rewards": cards,
    }


def _rsc_groups(
    rewards_section: list[JsonValue] | None,
    parents: dict[int, list[JsonValue]],
    base_url: str,
    captured_at: date,
) -> tuple[str, str, list[dict]]:
    groups: list[dict] = []
    rewards_heading = ""
    rewards_intro = ""
    if rewards_section is None:
        return rewards_heading, rewards_intro, groups
    for node in _iter_elements(rewards_section):
        if "text-[44px]" in _element_class(node):
            rewards_heading = " ".join(_element_text(node).split())
            break
    headings = [
        node
        for node in _iter_elements(rewards_section)
        if "text-[38px]" in _element_class(node)
        and " ".join(_element_text(node).split())
    ]
    for heading_node in headings:
        group = _rsc_group(heading_node, parents, base_url, captured_at)
        if group is None:
            continue
        if not rewards_intro and group["description"]:
            rewards_intro = group["description"]
        groups.append(group)
    return rewards_heading, rewards_intro, groups


def _rsc_faq(
    faq_section: list[JsonValue] | None,
    sections: list[list[JsonValue]],
) -> list[dict]:
    faq: list[dict] = []
    seen_questions: set[str] = set()
    faq_roots = [faq_section] if faq_section is not None else sections
    for root in faq_roots:
        for node in _iter_elements(root):
            question = _element_attr(node, "question").strip()
            if not question or question in seen_questions:
                continue
            answer_html = _first_embedded_html(_element_children(node))
            if not answer_html:
                answer_html = _first_embedded_html(node)
            seen_questions.add(question)
            faq.append({
                "question": " ".join(question.split()),
                "answer_html": answer_html,
                "answer_text": html_text(answer_html)
                or " ".join(
                    _element_text(node).split(),
                ),
            })
    return faq


def _rsc_media_urls(
    selected: tuple[
        list[JsonValue] | None,
        list[JsonValue] | None,
        list[JsonValue] | None,
        list[JsonValue] | None,
    ],
    content: dict,
    base_url: str,
) -> set[str]:
    media_urls: set[str] = set()
    for section in selected:
        if section is not None:
            media_urls |= _media_references(section, base_url)
    if content["hero_image_url"]:
        media_urls.add(content["hero_image_url"])
    for group in content["groups"]:
        for reward in group["rewards"]:
            if reward["image_url"]:
                media_urls.add(reward["image_url"])
    return media_urls


def _rsc_structured(
    sections: list[list[JsonValue]],
    selected: tuple[
        list[JsonValue] | None,
        list[JsonValue] | None,
        list[JsonValue] | None,
        list[JsonValue] | None,
    ],
    base_url: str,
    captured_at: date,
) -> dict | None:
    parents = _rsc_parents(sections)
    title, intro_html, intro_text, hero_image_url = _rsc_header(
        selected[0],
        sections,
        base_url,
    )
    steps, notes = _rsc_howto(selected[1])
    rewards_heading, rewards_intro, groups = _rsc_groups(
        selected[3],
        parents,
        base_url,
        captured_at,
    )
    faq = _rsc_faq(selected[2], sections)
    if not title and not groups and not faq:
        return None
    return {
        "title": title,
        "intro_html": intro_html,
        "intro_text": intro_text,
        "hero_image_url": hero_image_url,
        "rewards_heading": rewards_heading,
        "rewards_intro": rewards_intro,
        "steps": steps,
        "notes": notes,
        "groups": groups,
        "faq": faq,
    }


def _extract_rsc(
    rows: list[JsonValue],
    base_url: str,
    captured_at: date,
) -> dict | None:
    sections = _main_sections(rows)
    if not sections:
        return None
    selected = _rsc_pick_sections(sections)
    content = _rsc_structured(sections, selected, base_url, captured_at)
    if content is None:
        return None
    content["_media_urls"] = _rsc_media_urls(selected, content, base_url)
    return content


def _dom_text(node: JsonValue) -> str:
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return ""
    if node.get("tag") in {"script", "style", "noscript", "svg", "head"}:
        return ""
    return " ".join(
        text for child in node.get("children", []) if (text := _dom_text(child).strip())
    )


def _dom_nodes(node: JsonValue) -> Iterator[dict]:
    if isinstance(node, dict):
        yield node
        for child in node.get("children", []):
            yield from _dom_nodes(child)


def _dom_has_class(node: dict, fragment: str) -> bool:
    return fragment in (node.get("attrs", {}).get("class") or "")


def _dom_image_url(node: dict, base_url: str) -> str:
    for child in _dom_nodes(node):
        if child.get("tag") != "img":
            continue
        attrs = child.get("attrs", {})
        for key in ("src", "data-src"):
            if (
                url := _decode_media_url(base_url, attrs.get(key) or "")
            ) and _is_media_url(url):
                return url
        for part in (attrs.get("srcset") or "").split(","):
            if (
                url := _decode_media_url(base_url, part.strip().split(" ")[0])
            ) and _is_media_url(url):
                return url
    return ""


def _dom_watch(node: dict) -> str:
    for child in _dom_nodes(node):
        text = " ".join(_dom_text(child).split())
        if WATCH_RE.fullmatch(text):
            return text
    full = " ".join(_dom_text(node).split())
    match = re.search(
        r"Watch\s+\d+(?:\.\d+)?\s*(?:Mins?|Minutes?|Hours?|Hrs?)\b",
        full,
        re.IGNORECASE,
    )
    return match.group(0) if match else ""


def _dom_cards(node: dict, base_url: str) -> list[dict]:
    candidates = [
        child
        for child in _dom_nodes(node)
        if _dom_image_url(child, base_url) and _dom_watch(child)
    ]
    candidate_ids = {id(child) for child in candidates}
    minimal = [
        child
        for child in candidates
        if not any(
            id(descendant) in candidate_ids
            for descendant in _dom_nodes(child)
            if descendant is not child
        )
    ]
    cards: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for card in minimal:
        name = ""
        for child in _dom_nodes(card):
            if _dom_has_class(child, "line-clamp-2"):
                name = " ".join(_dom_text(child).split())
                if name:
                    break
        watch = _dom_watch(card)
        image_url = _dom_image_url(card, base_url)
        if not name:
            name = " ".join(_dom_text(card).split()).replace(watch, "", 1).strip()
        key = (name, watch, image_url)
        if key in seen:
            continue
        seen.add(key)
        cards.append({"name": name, "watch_time": watch, "image_url": image_url})
    return cards


def _dom_parents(root: dict) -> dict[int, dict]:
    parents: dict[int, dict] = {}

    def walk(node: dict, parent: dict | None = None) -> None:
        if parent is not None:
            parents[id(node)] = parent
        for child in node.get("children", []):
            if isinstance(child, dict):
                walk(child, node)

    walk(root)
    return parents


def _dom_faq_question(
    node: dict,
    group: dict | None,
) -> str:
    if group is None:
        return ""
    for candidate in _dom_nodes(group):
        ccls = candidate.get("attrs", {}).get("class") or ""
        if "uppercase" in ccls:
            text = " ".join(_dom_text(candidate).split())
            if text:
                return text
    return ""


def _dom_faq(tree: dict, parents: dict[int, dict]) -> list[dict]:
    faq: list[dict] = []
    faq_node = next(
        (node for node in _dom_nodes(tree) if node.get("attrs", {}).get("id") == "faq"),
        None,
    )
    if faq_node is None:
        return faq
    for node in _dom_nodes(faq_node):
        cls = node.get("attrs", {}).get("class") or ""
        if "p-4 text-black" not in cls:
            continue
        answer_text = " ".join(_dom_text(node).split())
        if not answer_text:
            continue
        group = node
        while group is not None and not _dom_has_class(group, "group"):
            group = parents.get(id(group))
        question = _dom_faq_question(node, group)
        if question:
            faq.append({
                "question": question,
                "answer_html": answer_text,
                "answer_text": answer_text,
            })
    return faq


def _dom_group(
    node: dict,
    parents: dict[int, dict],
    base_url: str,
    captured_at: date,
) -> dict | None:
    group_title = " ".join(_dom_text(node).split())
    if not group_title:
        return None
    group_root = node
    cards: list[dict] = []
    while True:
        parent = parents.get(id(group_root))
        if parent is None or parent.get("tag") in {"section", "document"}:
            break
        group_root = parent
        if cards := _dom_cards(group_root, base_url):
            break
    if not cards:
        return None
    description = ""
    for child in _dom_nodes(group_root):
        text = " ".join(_dom_text(child).split())
        if (
            "text-[18px]" in (child.get("attrs", {}).get("class") or "")
            and text
            and text not in {card["watch_time"] for card in cards}
        ):
            description = text
            break
    starts_on, ends_on = _group_range(group_title, description, captured_at)
    return {
        "title": group_title,
        "description": description,
        "starts_on": starts_on,
        "ends_on": ends_on,
        "rewards": cards,
    }


def _dom_groups(
    tree: dict,
    parents: dict[int, dict],
    base_url: str,
    captured_at: date,
) -> tuple[str, str, list[dict]]:
    groups: list[dict] = []
    rewards_heading = ""
    rewards_intro = ""
    for node in _dom_nodes(tree):
        cls = node.get("attrs", {}).get("class") or ""
        if "text-[44px]" in cls and not rewards_heading:
            rewards_heading = " ".join(_dom_text(node).split())
        if "text-[38px]" not in cls:
            continue
        group = _dom_group(node, parents, base_url, captured_at)
        if group is None:
            continue
        if not rewards_intro and group["description"]:
            rewards_intro = group["description"]
        groups.append(group)
    return rewards_heading, rewards_intro, groups


def _extract_dom(tree: dict, base_url: str, captured_at: date) -> dict:
    parents = _dom_parents(tree)
    title_node = next(
        (node for node in _dom_nodes(tree) if node.get("tag") == "h1"),
        None,
    )
    title = " ".join(_dom_text(title_node).split()) if title_node else ""
    hero = None
    for node in _dom_nodes(tree):
        if node.get("tag") == "section" and any(
            child.get("tag") == "h1" for child in _dom_nodes(node)
        ):
            hero = node
            break
    hero_image_url = _dom_image_url(hero, base_url) if hero is not None else ""
    intro_text = " ".join(_dom_text(hero).split()) if hero is not None else ""
    faq = _dom_faq(tree, parents)
    rewards_heading, rewards_intro, groups = _dom_groups(
        tree,
        parents,
        base_url,
        captured_at,
    )
    media_urls = {hero_image_url} if hero_image_url else set()
    for group in groups:
        for reward in group["rewards"]:
            if reward["image_url"]:
                media_urls.add(reward["image_url"])
    return {
        "title": title,
        "intro_html": "",
        "intro_text": intro_text,
        "hero_image_url": hero_image_url,
        "rewards_heading": rewards_heading,
        "rewards_intro": rewards_intro,
        "steps": [],
        "notes": [],
        "groups": groups,
        "faq": faq,
        "_media_urls": media_urls,
    }


def _summary(content: dict) -> dict:
    groups = content.get("groups", [])
    rewards = sum(len(group.get("rewards", [])) for group in groups)
    starts = [group["starts_on"] for group in groups if group.get("starts_on")]
    ends = [group["ends_on"] for group in groups if group.get("ends_on")]
    return {
        "title": content.get("title", ""),
        "groups": len(groups),
        "rewards": rewards,
        "faq": len(content.get("faq", [])),
        "starts_on": min(starts) if starts else "",
        "ends_on": max(ends) if ends else "",
    }


def extract_page(
    source_url: str,
    html: bytes,
    captured_at: date | None = None,
) -> tuple[dict, set[str]]:
    """Return structured guide content and the referenced media URLs."""
    captured_at = captured_at or datetime.now(UTC).date()
    parser = parse_document(source_url, html)
    text = html.decode("utf-8", errors="replace")
    rows, _stream = parse_next_stream(text)
    content = _extract_rsc(rows, source_url, captured_at)
    if content is None:
        content = _extract_dom(parser.root, source_url, captured_at)
        content["_media_urls"] = set(parser.assets)
    else:
        fallback = _extract_dom(parser.root, source_url, captured_at)
        for key in (
            "title",
            "intro_html",
            "intro_text",
            "hero_image_url",
            "rewards_heading",
            "rewards_intro",
            "steps",
            "notes",
            "groups",
            "faq",
        ):
            if not content.get(key) and fallback.get(key):
                content[key] = fallback[key]
    assets = set(content.pop("_media_urls", set()))
    for url in (
        content.get("hero_image_url", ""),
        *(
            reward.get("image_url", "")
            for group in content.get("groups", [])
            for reward in group.get("rewards", [])
        ),
    ):
        if url:
            assets.add(url)
    content["summary"] = _summary(content)
    return content, assets
