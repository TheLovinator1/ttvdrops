"""Capture the public Overwatch rewards guide and its original media files."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from typing import overload

import httpx
from django.db import transaction

from core.cache import bump_version
from overwatch.extract import extract_page
from overwatch.http import ARCHIVE_HOSTS
from overwatch.http import ASSET_HOSTS
from overwatch.http import ASSET_LIMIT
from overwatch.http import SITES
from overwatch.http import RateLimitedError
from overwatch.http import archive_location
from overwatch.http import download
from overwatch.links import match_campaigns
from overwatch.models import OverwatchAsset
from overwatch.models import OverwatchSnapshot
from overwatch.storage import save_content

if TYPE_CHECKING:
    from datetime import datetime


def _extract(snapshot: OverwatchSnapshot) -> tuple[dict, set[str]]:
    captured = snapshot.captured_at.date()
    return extract_page(
        snapshot.source_url,
        bytes(snapshot.html),
        captured,
    )


def _save_live_asset(
    asset: OverwatchAsset,
    client: httpx.Client,
    rate_limits: dict[str, str],
) -> bool:
    target = httpx.URL(asset.url)
    if (
        target.scheme not in {"http", "https"}
        or target.host not in ASSET_HOSTS
        or target.port
        or target.userinfo
    ):
        return False
    data, mime = download(
        client,
        str(target.copy_with(scheme="https")),
        limit=ASSET_LIMIT,
        hosts=ASSET_HOSTS,
        rate_limits=rate_limits,
    )
    save_content(asset, data, mime)
    asset.download_source = "live"
    asset.save(update_fields=["file", "content_type", "error", "download_source"])
    return True


def _is_partial_error(error: str) -> bool:
    return (
        error.startswith(
            "Expected a complete download, got a partial response",
        )
        or error == "Expected a complete download, got HTTP 206"
    )


def _save_asset(
    asset: OverwatchAsset,
    client: httpx.Client,
    snapshot: OverwatchSnapshot,
    rate_limits: dict[str, str],
    *,
    retry_partial: bool = True,
) -> None:
    url = asset.url
    if snapshot.archive_url:
        if not retry_partial and _is_partial_error(asset.error):
            return
        try:
            if _save_live_asset(asset, client, rate_limits):
                return
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            logging.getLogger(__name__).info("Live asset %s unavailable: %s", url, exc)
        except OSError as exc:
            OverwatchAsset.objects.filter(pk=asset.pk, file=asset.file.name).update(
                error=str(exc),
            )
            return
    if snapshot.archive_url:
        url = archive_location(snapshot.captured_at, url)
    elif url.startswith("http:"):
        url = "https:" + url[5:]
    try:
        data, mime = download(
            client,
            url,
            limit=ASSET_LIMIT,
            hosts=ARCHIVE_HOSTS if snapshot.archive_url else ASSET_HOSTS,
            rate_limits=rate_limits,
        )
        save_content(asset, data, mime)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError) as exc:
        OverwatchAsset.objects.filter(pk=asset.pk, file=asset.file.name).update(
            error=str(exc),
        )
        if snapshot.archive_url and isinstance(
            exc,
            (RateLimitedError, httpx.ConnectError, httpx.TimeoutException),
        ):
            raise
    else:
        asset.download_source = "wayback" if snapshot.archive_url else "live"
        asset.save(update_fields=["file", "content_type", "error", "download_source"])


def retry_assets(
    snapshot: OverwatchSnapshot,
    client: httpx.Client,
    *,
    live: bool = False,
    retry_partial: bool = True,
) -> None:
    """Recover missing files from the original capture without replacing its data."""
    rate_limits: dict[str, str] = {}
    content, wanted = _extract(snapshot)
    # Keep the stored extracted content in sync with older captures.
    if content.get("summary") and snapshot.content.get("summary") != content["summary"]:
        snapshot.content["summary"] = content["summary"]
        snapshot.save(update_fields=["content"])
    OverwatchAsset.objects.bulk_create(
        [OverwatchAsset(snapshot=snapshot, url=url) for url in sorted(wanted)],
        ignore_conflicts=True,
    )
    OverwatchAsset.objects.filter(snapshot=snapshot, file="").exclude(
        url__in=wanted,
    ).delete()
    try:
        for asset in OverwatchAsset.objects.filter(snapshot=snapshot).order_by("pk"):
            if asset.file and asset.file.storage.exists(asset.file.name):
                if asset.error:
                    asset.error = ""
                    asset.save(update_fields=["error"])
                continue
            _save_asset(
                asset,
                client,
                snapshot,
                rate_limits,
                retry_partial=retry_partial,
            )
    finally:
        transaction.on_commit(lambda: bump_version("overwatch"))


@overload
def import_snapshot(
    *,
    captured_at: datetime,
    html: bytes,
    client: httpx.Client,
    archive_url: str = "",
    source_url: str = "",
    live: bool = False,
    active_only: bool = False,
) -> OverwatchSnapshot | None: ...


def import_snapshot(
    *,
    captured_at: datetime,
    html: bytes,
    client: httpx.Client,
    archive_url: str = "",
    source_url: str = "",
    live: bool = False,
    active_only: bool = False,
) -> OverwatchSnapshot | None:
    """Store the page, its extracted content and asset manifest, then download files.

    Returns:
        The original snapshot on retries or None for an empty guide during polling.

    Raises:
        ValueError: If the input contains no page to archive.
    """
    if not html.strip():
        msg = "Cannot archive an empty page."
        raise ValueError(msg)
    source_url = source_url or SITES["twitch"]
    content, wanted = extract_page(
        source_url,
        html,
        captured_at.date(),
    )
    if active_only and not content.get("groups"):
        return None
    if (
        not content.get("title")
        and not content.get("groups")
        and not content.get("faq")
    ):
        msg = "Could not extract Overwatch rewards guide content."
        raise ValueError(msg)
    with transaction.atomic():
        snapshot, created = OverwatchSnapshot.objects.get_or_create(
            source_url=source_url,
            captured_at=captured_at,
            defaults={
                "archive_url": archive_url,
                "html": html,
                "content": content,
            },
        )
        if not created:
            _content, wanted = _extract(snapshot)
        OverwatchAsset.objects.bulk_create(
            [OverwatchAsset(snapshot=snapshot, url=url) for url in sorted(wanted)],
            ignore_conflicts=True,
        )
        match_campaigns(snapshot)
    retry_assets(snapshot, client, live=created and live)
    return snapshot
