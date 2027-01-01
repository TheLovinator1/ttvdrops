"""Persist public revisions before attempting any media downloads."""

from __future__ import annotations

import hashlib
import json
from io import BytesIO
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

import httpx
from django.db import transaction
from django.utils import timezone
from PIL import Image

from core.archive_http import RateLimitedError
from core.archive_storage import save_content
from core.cache import bump_version
from publishers.extract import extract
from publishers.models import Asset
from publishers.models import Snapshot
from publishers.sources import Publisher

if TYPE_CHECKING:
    from datetime import datetime

    from publishers.extract.common import Document
    from publishers.http import PublicClient
    from publishers.sources import Source


def _fingerprint(doc: Document) -> str:
    # Ignore framework build identifiers, transient HTML attributes, and reader
    # state. A changed schedule, article, image, or publisher revision is new.
    record = [
        doc.article_id,
        doc.title,
        doc.published_at,
        doc.revised_at,
        doc.content,
        list(doc.assets.items()),
    ]
    material = json.dumps(record, sort_keys=True, default=str, allow_nan=False).encode()
    return hashlib.sha256(material).hexdigest()


@transaction.atomic
def store(
    doc: Document,
    *,
    captured_at: datetime,
    final_url: str,
    body_url: str = "",
    archive_url: str = "",
) -> tuple[Snapshot, bool]:
    """Record a revision and all its media references atomically.

    Returns:
        The first capture of this revision, and whether it is new.

    Raises:
        ValueError: If the timestamp is ambiguous or the document is incomplete.
    """
    if timezone.is_naive(captured_at):
        msg = "Capture time must include a timezone"
        raise ValueError(msg)
    if not doc.title or not doc.content or not (doc.raw_json or doc.html):
        msg = "Incomplete publisher document"
        raise ValueError(msg)
    source = doc.source
    snapshot, created = Snapshot.objects.get_or_create(
        source_key=source.key,
        fingerprint=_fingerprint(doc),
        defaults={
            "publisher": source.publisher,
            "source_url": source.url,
            "aliases": source.aliases,
            "final_url": final_url,
            "body_url": body_url,
            "archive_url": archive_url,
            "locale": source.locale,
            "article_id": doc.article_id or source.article_id,
            "title": doc.title,
            "captured_at": captured_at,
            "published_at": doc.published_at,
            "revised_at": doc.revised_at,
            "raw_json": doc.raw_json,
            "html": doc.html,
            "content": doc.content,
        },
    )
    if created:
        Asset.objects.bulk_create([
            Asset(snapshot=snapshot, url=url, role=role, caption=caption)
            for url, (role, caption) in doc.assets.items()
        ])
        transaction.on_commit(lambda: bump_version("publishers"))
    return snapshot, created


def capture(source: Source, client: PublicClient) -> tuple[Snapshot, bool]:
    """Fetch a public revision, never recording a partial two-part article.

    Returns:
        The archived document and whether it was newly created.
    """
    raw, _, final_url = client.get(source.endpoint)
    body, body_url = b"", ""
    if source.body_url:
        body, _, body_url = client.get(source.body_url)
    return store(
        extract(source, raw, body),
        captured_at=timezone.now(),
        final_url=final_url,
        body_url=body_url,
    )


def _save_file(asset: Asset, data: bytes, mime: str, final_url: str) -> None:
    if data.lstrip().startswith((b"<html", b"<!DOCTYPE", b"<!doctype", b"{")):
        msg = "Expected an asset but received an error document"
        raise ValueError(msg)
    if mime.startswith("image/") and mime != "image/svg+xml":
        with Image.open(BytesIO(data)) as image:
            asset.width, asset.height = image.size
            image.verify()
    save_content(asset, data, mime)
    # A parallel retry may have succeeded since this row was read. Never
    # replace a previously published file with a different response.
    Asset.objects.filter(pk=asset.pk, file="").update(
        file=asset.file.name,
        content_type=asset.content_type,
        final_url=final_url,
        sha256=PurePosixPath(asset.file.name).stem,
        size=len(data),
        width=asset.width,
        height=asset.height,
        download_source="live",
        downloaded_at=timezone.now(),
        error="",
    )


def retry_assets(snapshot: Snapshot, client: PublicClient) -> int:
    """Download only unresolved files; leave the saved document untouched.

    Returns:
        Count of still unavailable media references.

    Raises:
        RateLimitedError: Stop the batch if a host requests a pause.
    """
    missing = snapshot.assets.filter(file="")
    for asset in missing:
        try:
            _save_file(
                asset,
                *client.get(asset.url, media_for=Publisher(snapshot.publisher)),
            )
        except RateLimitedError as exc:
            Asset.objects.filter(pk=asset.pk, file="").update(error=str(exc)[:1000])
            raise
        except (
            ValueError,
            httpx.HTTPError,
            httpx.InvalidURL,
            OSError,
            Image.DecompressionBombError,
        ) as exc:
            Asset.objects.filter(pk=asset.pk, file="").update(error=str(exc)[:1000])
    if missing:
        bump_version("publishers")
    return snapshot.assets.filter(file="").count()
