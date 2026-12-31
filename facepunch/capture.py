"""Capture public Rust drops pages and their referenced files."""

from __future__ import annotations

import json
import logging
import re
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from typing import Literal
from typing import overload
from urllib.parse import urldefrag
from urllib.parse import urljoin
from urllib.parse import urlsplit

import httpx
from django.db import transaction

from core.cache import bump_version
from facepunch.display import campaign_summary
from facepunch.display import has_class
from facepunch.display import nodes
from facepunch.http import ARCHIVE_HOSTS
from facepunch.http import ASSET_HOSTS
from facepunch.http import ASSET_LIMIT
from facepunch.http import SITES
from facepunch.http import RateLimitedError
from facepunch.http import archive_location
from facepunch.http import download
from facepunch.links import claim_index
from facepunch.links import match_campaigns
from facepunch.models import FacepunchAsset
from facepunch.models import FacepunchSnapshot
from facepunch.storage import save_content

if TYPE_CHECKING:
    from datetime import datetime

type Attributes = list[tuple[str, str | None]]
VOID_TAGS = frozenset([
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
])


class PageParser(HTMLParser):
    """Preserve text and attributes in document order, including unfamiliar markup."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.root: dict = {"tag": "document", "children": []}
        self.stack = [self.root]
        self.assets: set[str] = set()

    def handle_starttag(self, tag: str, attrs: Attributes) -> None:
        """Collect references and append the element to its parent."""
        fields = dict(attrs)
        node = {"tag": tag, "attrs": fields, "children": []}
        self.stack[-1]["children"].append(node)
        if tag not in VOID_TAGS and len(self.stack) < 128:
            self.stack.append(node)
        references = []
        if tag in {"video", "audio", "source", "img", "track"}:
            references.extend(fields.get(key) for key in ("src", "poster", "data-src"))
        if tag == "meta" and fields.get("property") == "og:image":
            references.append(fields.get("content"))
        if tag in {"img", "source"}:
            references.extend(
                part.split()[0]
                for part in (fields.get("srcset") or "").split(",")
                if part.strip()
            )
        references.extend(
            re.findall(
                r"url\(\s*['\"]?([^)'\"]+)",
                fields.get("style") or "",
                flags=re.IGNORECASE,
            ),
        )
        for reference in references:
            if reference and not reference.startswith(("#", "data:")):
                self._collect(reference.strip())

    def _collect(self, reference: str) -> None:
        try:
            url = urldefrag(urljoin(self.base_url, reference)).url
            parts = urlsplit(url)
        except ValueError:
            return
        if parts.scheme in {"http", "https"} and parts.hostname and len(url) <= 2048:
            self.assets.add(url)

    def handle_startendtag(self, tag: str, attrs: Attributes) -> None:
        """Handle explicitly closed elements without closing their parent."""
        depth = len(self.stack)
        self.handle_starttag(tag, attrs)
        del self.stack[depth:]

    def handle_endtag(self, tag: str) -> None:
        """Tolerate unbalanced tags on older pages."""
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index]["tag"] == tag:
                del self.stack[index:]
                break

    def handle_data(self, data: str) -> None:
        """Preserve nonempty text, leaving the original HTML byte-for-byte intact."""
        if data.strip():
            self.stack[-1]["children"].append(data)


def _parse(source_url: str, html: bytes) -> PageParser:
    parser = PageParser(source_url)
    # PostgreSQL JSONB rejects NUL even when escaped. Keep it in the raw bytes.
    parser.feed(html.decode("utf-8", errors="replace").replace("\x00", "\ufffd"))
    parser.close()
    return parser


def _stats(data: bytes, item_ids: set[str]) -> dict:
    stats = json.loads(data)
    items = stats.get("items") if isinstance(stats, dict) else None
    if not isinstance(items, dict) or any(
        type(count) is not int or count < 0
        for count in (stats.get("accounts"), *items.values())
    ):
        msg = "Invalid Facepunch drop statistics"
        raise ValueError(msg)
    if items and item_ids and item_ids.isdisjoint(items):
        msg = "Drop statistics belong to a different campaign"
        raise ValueError(msg)
    return stats


def _fetch_stats(
    client: httpx.Client,
    snapshot: FacepunchSnapshot,
    rate_limits: dict[str, str],
) -> None:
    tree = snapshot.content
    if "drop_stats" in tree:
        return
    counters = [
        n
        for n in nodes(tree)
        if any(
            has_class(n, cls)
            for cls in ("drop-counter", "drop-account-count", "drop-total-count")
        )
    ]
    if not any(has_class(n, "is-loading") for n in counters):
        return
    archived = bool(snapshot.archive_url)
    url = f"{snapshot.source_url}?handler=DropsStats"
    item_ids = {
        n["attrs"]["data-itemid"] for n in counters if n["attrs"].get("data-itemid")
    }
    try:
        data, _ = download(
            client,
            archive_location(snapshot.captured_at, url) if archived else url,
            hosts=ARCHIVE_HOSTS if archived else frozenset({httpx.URL(url).host}),
            exact_capture=archived,
            rate_limits=rate_limits,
        )
        tree["drop_stats"] = _stats(data, item_ids)
        tree.pop("stats_error", None)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        # Keep HTML and media even when the independent statistics API fails.
        tree["stats_error"] = str(exc)
        if archived and isinstance(
            exc,
            (RateLimitedError, httpx.ConnectError, httpx.TimeoutException),
        ):
            raise
    finally:
        tree["summary"] = campaign_summary(tree)
        tree["claims"] = claim_index(tree)
        snapshot.save(update_fields=["content"])


def _save_live_asset(
    asset: FacepunchAsset,
    client: httpx.Client,
    rate_limits: dict[str, str],
) -> bool:
    target = httpx.URL(asset.url)
    if (
        target.scheme not in {"http", "https"}
        or target.host != "files.facepunch.com"
        or target.port
        or target.userinfo
    ):
        return False
    data, mime = download(
        client,
        str(target.copy_with(scheme="https")),
        limit=ASSET_LIMIT,
        hosts=frozenset({"files.facepunch.com"}),
        rate_limits=rate_limits,
    )
    save_content(asset, data, mime)
    asset.download_source = "live"
    asset.save(update_fields=["file", "content_type", "error", "download_source"])
    return True


def _save_asset(
    asset: FacepunchAsset,
    client: httpx.Client,
    snapshot: FacepunchSnapshot,
    rate_limits: dict[str, str],
    *,
    retry_partial: bool = True,
) -> None:
    url = asset.url
    if snapshot.archive_url:
        try:
            if _save_live_asset(asset, client, rate_limits):
                return
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            logging.getLogger(__name__).info("Live asset %s unavailable: %s", url, exc)
        except OSError as exc:
            FacepunchAsset.objects.filter(pk=asset.pk, file=asset.file.name).update(
                error=str(exc),
            )
            return
        if not retry_partial and (
            asset.error.startswith(
                "Expected a complete download, got a partial response",
            )
            or asset.error == "Expected a complete download, got HTTP 206"
        ):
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
        # A concurrent retry may have finished while this download failed.
        FacepunchAsset.objects.filter(pk=asset.pk, file=asset.file.name).update(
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
    snapshot: FacepunchSnapshot,
    client: httpx.Client,
    *,
    live: bool = False,
    retry_partial: bool = True,
) -> None:
    """Recover missing files from the original capture without replacing its data."""
    rate_limits: dict[str, str] = {}
    wanted = _parse(snapshot.source_url, bytes(snapshot.html)).assets
    # Drop obsolete failed manifest entries without deleting previously saved files.
    FacepunchAsset.objects.filter(snapshot=snapshot, file="").exclude(
        url__in=wanted,
    ).delete()
    # Never fetch current counts for an old local page or a retry. Wayback can
    # safely retry the statistics request at the original timestamp.
    try:
        if live or snapshot.archive_url:
            _fetch_stats(client, snapshot, rate_limits)
        for asset in FacepunchAsset.objects.filter(snapshot=snapshot).order_by("pk"):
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
        transaction.on_commit(lambda: bump_version("facepunch"))


def _active_campaign(tree: dict) -> bool:
    if not any(has_class(n, "drop-box") for n in nodes(tree)):
        return False
    statuses = [n for n in nodes(tree) if has_class(n, "status-badge")]
    return not statuses or any(has_class(n, "is-live") for n in statuses)


@overload
def import_snapshot(
    *,
    platform: str,
    captured_at: datetime,
    html: bytes,
    client: httpx.Client,
    archive_url: str = "",
    source_url: str = "",
    live: bool = False,
    active_only: Literal[False] = False,
) -> FacepunchSnapshot: ...


@overload
def import_snapshot(
    *,
    platform: str,
    captured_at: datetime,
    html: bytes,
    client: httpx.Client,
    archive_url: str = "",
    source_url: str = "",
    live: bool = False,
    active_only: bool,
) -> FacepunchSnapshot | None: ...


def import_snapshot(
    *,
    platform: str,
    captured_at: datetime,
    html: bytes,
    client: httpx.Client,
    archive_url: str = "",
    source_url: str = "",
    live: bool = False,
    active_only: bool = False,
) -> FacepunchSnapshot | None:
    """Store the page and its complete file manifest before downloading assets.

    Returns:
        The original snapshot on retries or None for an idle site during polling.

    Raises:
        ValueError: If the input contains no page to archive.
    """
    if not html.strip():
        msg = "Cannot archive an empty page."
        raise ValueError(msg)
    source_url = source_url or SITES[platform]
    parser = _parse(source_url, html)
    if active_only and not _active_campaign(parser.root):
        return None
    parser.root["summary"] = campaign_summary(parser.root)
    parser.root["claims"] = claim_index(parser.root)
    with transaction.atomic():
        snapshot, created = FacepunchSnapshot.objects.get_or_create(
            platform=platform,
            captured_at=captured_at,
            defaults={
                "source_url": source_url,
                "archive_url": archive_url,
                "html": html,
                "content": parser.root,
            },
        )
        if not created:
            parser = _parse(snapshot.source_url, bytes(snapshot.html))
        FacepunchAsset.objects.bulk_create(
            [
                FacepunchAsset(snapshot=snapshot, url=url)
                for url in sorted(parser.assets)
            ],
            ignore_conflicts=True,
        )
        match_campaigns(snapshot)
    retry_assets(snapshot, client, live=created and live)
    return snapshot
