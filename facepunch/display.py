"""Extract campaign information from an archived Facepunch document tree."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import urldefrag
from urllib.parse import urljoin

from facepunch.storage import preview_kind

if TYPE_CHECKING:
    from collections.abc import Iterator

    from facepunch.models import FacepunchAsset
    from facepunch.models import FacepunchSnapshot


def visible_text(node: dict | str) -> list[str]:
    """Return visible text in source order without scripts or styles."""
    if isinstance(node, str):
        text = " ".join(node.split())
        return [text] if text else []
    if node.get("tag") in {"script", "style", "noscript", "head", "svg"}:
        return []
    return [text for child in node.get("children", []) for text in visible_text(child)]


def nodes(node: dict | None) -> Iterator[dict]:
    """Walk archived elements in source order.

    Yields:
        The element and all its descendants, including attributes.
    """
    if node:
        yield node
        for child in node.get("children", []):
            if isinstance(child, dict):
                yield from nodes(child)


def has_class(node: dict, name: str) -> bool:
    """Return whether an archived element has a CSS class."""
    return name in (node.get("attrs", {}).get("class") or "").split()


def find_class(node: dict | None, name: str) -> dict | None:
    """Return the first descendant with the given class."""
    return next((child for child in nodes(node) if has_class(child, name)), None)


def _text(node: dict | None) -> str:
    return " ".join(visible_text(node)) if node else ""


def class_text(node: dict | None, name: str) -> str:
    """Return the text of the first matching element."""
    return _text(find_class(node, name))


def normalized_name(name: str) -> str:
    """Return a consistent reward key for linking and display."""
    return " ".join(name.split()).casefold()


def reward_item_id(card: dict) -> str:
    """Return the Facepunch item number used for this card's claim count."""
    counter = find_class(card, "drop-counter")
    return (counter["attrs"].get("data-itemid") or "") if counter else ""


def _count(node: dict | None, fallback: int | None) -> str:
    # Live Twitch HTML contains placeholders that the public stats handler fills.
    # A browser-saved Twitch page includes the label inside the counter.
    value = _text(node).removesuffix(" claimed")
    if re.fullmatch(r"\d[\d,\s.]*", value):
        return value
    return f"{fallback:,}" if fallback is not None else ""


def claimed_count(card: dict, stats: dict) -> str:
    """Return a card's recorded count, preserving zero and missing counters."""
    counter = find_class(card, "drop-counter")
    item_id = reward_item_id(card)
    return _count(
        counter,
        stats["items"].get(item_id, 0) if stats and item_id else None,
    )


def _metrics(tree: dict, stats: dict) -> list[dict[str, str]]:
    metrics = []
    for stat in (node for node in nodes(tree) if has_class(node, "stat-box")):
        number = find_class(stat, "stat-number")
        fallback = None
        if number and stats:
            if has_class(number, "drop-account-count"):
                fallback = stats["accounts"]
            elif has_class(number, "drop-total-count"):
                fallback = sum(stats["items"].values())
        value = _count(number, fallback)
        label = class_text(stat, "subtitle")
        if value and label:
            metrics.append({"value": value, "label": label})
    return metrics


def campaign_summary(tree: dict) -> dict:
    """Return small fields for the archive index without loading every page tree."""
    return {
        "title": class_text(tree, "event-title"),
        "metrics": _metrics(tree, tree.get("drop_stats", {})),
    }


def media_urls(
    node: dict | None,
    kind: str,
    base_url: str,
) -> Iterator[str]:
    """Resolve references in the same order used for local previews.

    Yields:
        Candidate URLs, skipping malformed references in historical pages.
    """
    for child in nodes(node):
        attrs = child.get("attrs", {})
        tag = child.get("tag")
        if kind == "image" and tag == "video":
            src = attrs.get("poster")
        elif tag in {"source", "img" if kind == "image" else "video"}:
            src = attrs.get("src") or attrs.get("data-src")
        else:
            continue
        if src:
            try:
                yield urldefrag(urljoin(base_url, src.strip())).url
            except ValueError:
                continue


def _preview(
    node: dict | None,
    kind: str,
    assets: dict[str, FacepunchAsset],
    base_url: str,
) -> FacepunchAsset | None:
    for url in media_urls(node, kind, base_url):
        asset = assets.get(url)
        if asset and preview_kind(asset) == kind:
            return asset
    return None


def _reward(
    card: dict,
    assets: dict[str, FacepunchAsset],
    base_url: str,
    stats: dict,
) -> dict:
    body = find_class(card, "drop-box-body") or card
    return {
        "name": class_text(card, "drop-type"),
        "item_id": reward_item_id(card),
        "watch_time": class_text(card, "drop-time"),
        "claimed": claimed_count(card, stats),
        "streamer": class_text(card, "streamer-info"),
        "video": _preview(body, "video", assets, base_url),
        "image": _preview(body, "image", assets, base_url),
    }


def campaign_display(
    snapshot: FacepunchSnapshot,
    asset_list: list[FacepunchAsset],
) -> dict:
    """Return structured details, including for previously imported pages."""
    tree = snapshot.content
    stats = tree.get("drop_stats", {})
    assets = {asset.url: asset for asset in asset_list}
    hero = find_class(tree, "hero-visual")
    dates = [
        _text(node)
        for node in nodes(find_class(tree, "event-date"))
        if has_class(node, "date")
    ]
    groups = []
    sections = [
        node
        for node in nodes(tree)
        if has_class(node, "drops") and has_class(node, "section")
    ]
    # Cards on older pages can appear without the current section wrapper.
    for section in sections or [tree]:
        cards = [node for node in nodes(section) if has_class(node, "drop-box")]
        heading = class_text(find_class(section, "section-header"), "title") or "Drops"
        rewards = [
            _reward(card, assets, snapshot.source_url, stats)
            for card in cards
            if find_class(card, "drop-type")
        ]
        if rewards:
            groups.append({"title": heading, "rewards": rewards})
    return {
        **campaign_summary(tree),
        "subtitle": class_text(tree, "event-subtitle"),
        "dates": dates,
        "groups": groups,
        "hero_image": _preview(hero, "image", assets, snapshot.source_url),
    }
