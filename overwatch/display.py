"""Extract display data from archived Overwatch guide captures."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from overwatch.storage import preview_kind

if TYPE_CHECKING:
    from overwatch.models import OverwatchAsset
    from overwatch.models import OverwatchSnapshot


def normalized_name(name: str) -> str:
    """Return a consistent reward key for linking and display."""
    return " ".join(name.split()).casefold()


def normalized_tokens(name: str) -> list[str]:
    """Return normalized tokens, expanding the common Name Card abbreviation."""
    value = name.casefold().replace("&", " and ").replace("\u2019", "'")
    value = re.sub(r"\bnc\b", "name card", value)
    return re.findall(r"[a-z0-9+]+", value)


def watch_minutes(label: str) -> int | None:
    """Parse a guide's Watch label into minutes.

    Returns:
        Whole minutes, or None when the label has no recognizable watch time.
    """
    match = re.search(
        r"(\d+(?:\.\d+)?)\s*(mins?|minutes?|hours?|hrs?)\b",
        label,
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    value = float(match.group(1))
    unit = match.group(2).lower()
    return round(value * 60) if unit.startswith("h") else round(value)


def summary(content: dict) -> dict:
    """Return small fields for indexes and APIs without expanding the guide."""
    groups = content.get("groups", [])
    rewards = [reward for group in groups for reward in group.get("rewards", [])]
    return {
        "title": content.get("title", ""),
        "groups": len(groups),
        "rewards": len(rewards),
        "faq": len(content.get("faq", [])),
        "starts_on": min(
            (group.get("starts_on", "") for group in groups if group.get("starts_on")),
            default="",
        ),
        "ends_on": max(
            (group.get("ends_on", "") for group in groups if group.get("ends_on")),
            default="",
        ),
    }


def _preview(
    url: str,
    kind: str,
    assets: dict[str, OverwatchAsset],
) -> OverwatchAsset | None:
    asset = assets.get(url)
    if asset and preview_kind(asset) == kind:
        return asset
    return None


def campaign_display(
    snapshot: OverwatchSnapshot,
    asset_list: list[OverwatchAsset],
) -> dict:
    """Return the archived guide with reward media resolved to saved assets."""
    content = snapshot.content or {}
    assets = {asset.url: asset for asset in asset_list}
    groups = []
    for group in content.get("groups", []):
        rewards = []
        for reward in group.get("rewards", []):
            image_url = reward.get("image_url", "")
            rewards.append({
                "name": reward.get("name", ""),
                "watch_time": reward.get("watch_time", ""),
                "image_url": image_url,
                "image": _preview(image_url, "image", assets),
                "video": _preview(image_url, "video", assets),
                "link": None,
                "anchor": None,
            })
        groups.append({
            "title": group.get("title", ""),
            "description": group.get("description", ""),
            "starts_on": group.get("starts_on", ""),
            "ends_on": group.get("ends_on", ""),
            "rewards": rewards,
        })
    return {
        "title": content.get("title", ""),
        "intro_html": content.get("intro_html", ""),
        "intro_text": content.get("intro_text", ""),
        "hero_image_url": content.get("hero_image_url", ""),
        "hero_image": _preview(content.get("hero_image_url", ""), "image", assets),
        "rewards_heading": content.get("rewards_heading", ""),
        "rewards_intro": content.get("rewards_intro", ""),
        "steps": content.get("steps", []),
        "notes": content.get("notes", []),
        "groups": groups,
        "faq": content.get("faq", []),
    }
