import contextvars
import re
from contextlib import contextmanager
from functools import lru_cache
from typing import TYPE_CHECKING
from urllib.parse import urlparse
from urllib.parse import urlunparse

import dateparser
from django.utils import timezone

if TYPE_CHECKING:
    from collections.abc import Generator
    from datetime import datetime
    from urllib.parse import ParseResult

    from django.core.files.base import ContentFile
    from django.db.models.fields.files import FieldFile

TWITCH_BOX_ART_HOST = "static-cdn.jtvnw.net"
TWITCH_BOX_ART_PATH_PREFIX = "/ttv-boxart/"
TWITCH_BOX_ART_SIZE_PATTERN: re.Pattern[str] = re.compile(
    r"-(\{width\}|\d+)x(\{height\}|\d+)(?=\.[A-Za-z0-9]+$)",
)

_IMAGE_TASKS_SUPPRESSED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "twitch_image_tasks_suppressed",
    default=False,
)


def save_file_field(
    file_field: FieldFile,
    file_name: str,
    content: ContentFile,
) -> None:
    """Persist a file field without saving every stale in-memory model field.

    A plain ``file_field.save(..., save=True)`` writes the whole model instance.
    If that instance was loaded before another process updated the row, it can
    silently overwrite unrelated fields such as a game's slug. Saving only the
    file field avoids that lost-update problem.

    Args:
        file_field: The FileField/ImageField value to write.
        file_name: Name to give the stored file.
        content: File content to store.
    """
    file_field.save(file_name, content, save=False)
    file_field.instance.save(update_fields=[file_field.field.name])  # type: ignore[union-attr]


@contextmanager
def suppress_image_tasks() -> Generator[None]:
    """Temporarily stop dispatching and performing Twitch image work.

    Yields:
        None: Control back to the caller.
    """
    token: contextvars.Token[bool] = _IMAGE_TASKS_SUPPRESSED.set(True)
    try:
        yield
    finally:
        _IMAGE_TASKS_SUPPRESSED.reset(token)


def image_tasks_suppressed() -> bool:
    """Return True when image downloads and task dispatch should be skipped.

    Returns:
        bool: Whether image work is currently suppressed.
    """
    return _IMAGE_TASKS_SUPPRESSED.get()


def is_twitch_box_art_url(url: str) -> bool:
    """Return True when the URL points at Twitch's box art CDN."""
    if not url:
        return False

    parsed: ParseResult = urlparse(url)
    return parsed.netloc == TWITCH_BOX_ART_HOST and parsed.path.startswith(
        TWITCH_BOX_ART_PATH_PREFIX,
    )


def normalize_twitch_box_art_url(url: str) -> str:
    """Normalize Twitch box art URLs to remove size suffixes for higher quality.

    Example:
        https://static-cdn.jtvnw.net/ttv-boxart/65654_IGDB-120x160.jpg
        -> https://static-cdn.jtvnw.net/ttv-boxart/65654_IGDB.jpg

    Args:
        url: The Twitch box art URL to normalize.

    Returns:
        The normalized Twitch box art URL without size suffixes.
    """
    if not url:
        return url

    parsed: ParseResult = urlparse(url)
    if parsed.netloc != TWITCH_BOX_ART_HOST:
        return url

    if not parsed.path.startswith(TWITCH_BOX_ART_PATH_PREFIX):
        return url

    normalized_path: str = TWITCH_BOX_ART_SIZE_PATTERN.sub("", parsed.path)
    return str(urlunparse(parsed._replace(path=normalized_path)))


def normalize_twitch_image_url(url: str) -> str:
    """Normalize Twitch CDN image URLs to the largest available variant.

    Handles box art, profile images, emotes, and VOD thumbnails.

    Args:
        url: Twitch CDN image URL.

    Returns:
        URL pointing at the highest-quality variant when possible.
    """
    if not url:
        return url

    parsed: ParseResult = urlparse(url)
    if parsed.netloc != TWITCH_BOX_ART_HOST:
        return url

    path: str = parsed.path
    if path.startswith(TWITCH_BOX_ART_PATH_PREFIX):
        path = TWITCH_BOX_ART_SIZE_PATTERN.sub("", path)
    elif "/emoticons/v1/" in path:
        path = re.sub(
            r"(/emoticons/v1/\d+/)[012][0-9.]*$",
            r"\g<1>3.0",
            path,
        )
    elif "/emoticons/v2/" in path:
        path = re.sub(
            r"(/emoticons/v2/(?:[0-9]+|emotesv2_[0-9a-f]{10,})/[^/]+/[a-z]+/)[0-4][0-9.]*$",
            r"\g<1>5.0",
            path,
        )
    elif "/thumb/thumb" in path:
        path = re.sub(
            r"(/thumb/thumb[0-9]*-)[0-9]+x[0-9]+(\.[a-z]+)$",
            r"\g<1>0x0\2",
            path,
        )
    elif "/jtv_user_pictures/" in path:
        upgraded: str = re.sub(
            r"-(?:50x50|70x70)(\.[^/.]+)$",
            r"-300x300\1",
            path,
        )
        path = (
            upgraded
            if upgraded != path
            else re.sub(r"-[0-9]+x[0-9]+(\.[^/.]+)$", r"\1", path)
        )
    else:
        path = re.sub(r"-[0-9]+x[0-9]+(\.[^/.]+)$", r"\1", path)

    return str(urlunparse(parsed._replace(path=path)))


def merge_display_names(
    existing: list[str] | None,
    *incoming: str,
) -> list[str]:
    """Merge observed names into a de-duplicated alias list.

    Names are compared case-insensitively so a lowercase login does not add a
    second entry beside its capitalized display name. A later capitalized
    spelling upgrades an existing all-lowercase entry.

    Args:
        existing: Previously stored display names.
        *incoming: Newly observed names.

    Returns:
        Display names in first-seen order.
    """
    merged: list[str] = []
    index_by_key: dict[str, int] = {}
    for name in [*(existing or []), *incoming]:
        cleaned: str = (name or "").strip()
        if not cleaned:
            continue
        key: str = cleaned.casefold()
        if key in index_by_key:
            index: int = index_by_key[key]
            current: str = merged[index]
            if current == current.lower() and cleaned != cleaned.lower():
                merged[index] = cleaned
            continue
        index_by_key[key] = len(merged)
        merged.append(cleaned)
    return merged


def prefer_earliest_benefit_snapshot(
    existing_created_at: datetime | None,
    incoming_created_at: datetime | None,
) -> bool:
    """Return whether an incoming benefit snapshot is canonical.

    Twitch reuses one benefit ID across multiple campaigns, but some
    campaigns expose a later/synthetic ``createdAt`` value and a different
    iOS-availability flag. Keeping the earliest creation time gives a stable
    canonical snapshot and stops those duplicate entries from flapping.

    Args:
        existing_created_at: Creation time already stored for the benefit.
        incoming_created_at: Creation time from the incoming snapshot.

    Returns:
        True when the incoming snapshot may update the benefit.
    """
    if existing_created_at is None or incoming_created_at is None:
        return True
    return incoming_created_at <= existing_created_at


def merge_channel_names(
    existing_display_name: str,
    existing_display_names: list[str] | None,
    *incoming: str,
) -> tuple[str, list[str]]:
    """Return the primary name and merged name list for a channel.

    ``display_names`` is authoritative. The legacy ``display_name`` field is
    only used as a seed when an old row has no name list yet, so replaying
    historical imports cannot move the primary name backwards or overwrite a
    richer list with a single stale value.

    Args:
        existing_display_name: Legacy singular display name.
        existing_display_names: Existing list of all observed names.
        *incoming: Newly observed names.

    Returns:
        The primary display name and the merged alias list.
    """
    names: list[str] = [
        name.strip() for name in existing_display_names or [] if name and name.strip()
    ]
    if not names and existing_display_name:
        names = [existing_display_name.strip()]

    merged: list[str] = merge_display_names(names, *incoming)
    primary: str = merged[0] if merged else (existing_display_name or "")
    return primary, merged


def prefer_display_name(existing: str, incoming: str, login: str) -> str:
    """Keep a real display name instead of replacing it with the login name.

    Twitch logins are lowercase ASCII, while display names can be capitalized
    or use non-Latin scripts (for example ``象先輩``). Comparing against the
    login avoids treating uncased scripts as lowercase logins.

    Args:
        existing: Current display name.
        incoming: New display name, possibly a login-name fallback.
        login: The channel's lowercase login name.

    Returns:
        The preferred display name.
    """
    if not incoming:
        return existing
    if existing and existing != login and incoming == login:
        return existing
    return incoming


@lru_cache(maxsize=40 * 40 * 1024)
def parse_date(value: str) -> datetime | None:
    """Parse a datetime string into a timezone-aware datetime using dateparser.

    Args:
        value: The datetime string to parse.

    Returns:
        A timezone-aware datetime object or None if parsing fails.
    """
    dateparser_settings: dict[str, bool | int] = {
        "RETURN_AS_TIMEZONE_AWARE": True,
        "CACHE_SIZE_LIMIT": 0,
    }
    dt: datetime | None = dateparser.parse(
        date_string=value,
        settings=dateparser_settings,  # pyright: ignore[reportArgumentType]
    )
    if not dt:
        return None

    # Ensure aware in Django's current timezone
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt
