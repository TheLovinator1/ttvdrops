"""Store verified archive media publicly and other archived files privately."""

from __future__ import annotations

import hashlib
from pathlib import Path
from pathlib import PurePosixPath
from typing import TYPE_CHECKING
from uuid import uuid4

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible

if TYPE_CHECKING:
    from typing import IO
    from typing import Any
    from typing import Protocol

    from django.db.models.fields.files import FieldFile

    class ArchivedAsset(Protocol):
        """File and verification fields shared by the archive models."""

        file: FieldFile
        content_type: str
        error: str


# Derive public extensions from the bytes, never from an HTML attribute or URL.
MEDIA_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/avif": ".avif",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
}


@deconstructible
class ArchiveStorage(FileSystemStorage):
    """Use the site's media server for previews and a separate directory for sources."""

    media_prefix: str
    private_prefix: str
    placeholder_digests: frozenset[str] = frozenset()

    @property
    def _private(self) -> FileSystemStorage:
        return FileSystemStorage(location=settings.DATA_DIR)

    def save(
        self,
        name: str | None,
        content: IO[Any],
        max_length: int | None = None,
    ) -> str:
        """Return the stored filename in the appropriate directory."""
        name = name or getattr(content, "name", None)
        if name and name.startswith(self.private_prefix):
            return self._private.save(name, content, max_length)
        return super().save(name, content, max_length)

    def path(self, name: str) -> str:
        """Return a path outside MEDIA_ROOT for non-previewable source files."""
        if name.startswith(self.private_prefix):
            return self._private.path(name)
        return super().path(name)

    def url(self, name: str | None) -> str:
        """Resolve the public media location.

        Returns:
            The URL of a preview.

        Raises:
            ValueError: If the file requires a download through the archive view.
        """
        if not name or not name.startswith(self.media_prefix):
            msg = "Archived sources have no public media URL."
            raise ValueError(msg)
        return super().url(name)


def _media_type(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:8] == b"ftyp" and 16 <= int.from_bytes(data[:4]) <= len(data):
        if data[8:12] in {b"avif", b"avis"}:
            return "image/avif"
        return "video/mp4"
    if data.startswith(b"\x1aE\xdf\xa3"):
        return "video/webm"
    return ""


def preview_kind(asset: ArchivedAsset) -> str:
    """Return a preview type only for matching passive file types and extensions."""
    if (
        asset.error
        or not asset.file
        or not asset.file.name.startswith(asset.file.storage.media_prefix)
    ):
        return ""
    suffix = PurePosixPath(asset.file.name).suffix.lower()
    if suffix != MEDIA_TYPES.get(asset.content_type):
        return ""
    return asset.content_type.partition("/")[0]


def save_content(asset: ArchivedAsset, data: bytes, content_type: str) -> None:
    """Share identical bytes across captures while preserving each source URL.

    Raises:
        ValueError: For empty downloads, error pages, or invalid media responses.
    """
    if not data or content_type in {"text/html", "application/xhtml+xml"}:
        msg = "Expected an asset but received an empty response or HTML."
        raise ValueError(msg)
    detected = (
        _media_type(data)
        if content_type in MEDIA_TYPES
        or content_type in {"", "application/octet-stream"}
        else ""
    )
    digest = hashlib.sha256(data).hexdigest()
    storage = asset.file.storage
    if digest in storage.placeholder_digests:
        msg = "Publisher returned known placeholder media."
        raise ValueError(msg)
    if detected:
        name = f"{storage.media_prefix}{digest}{MEDIA_TYPES[detected]}"
    elif content_type in MEDIA_TYPES:
        msg = f"File contents do not match {content_type}."
        raise ValueError(msg)
    else:
        name = f"{storage.private_prefix}{digest}.bin"

    if (
        asset.file
        and asset.file.name.startswith((storage.media_prefix, storage.private_prefix))
        and PurePosixPath(asset.file.name).stem != digest
    ):
        msg = "Recovered file differs from the original capture."
        raise ValueError(msg)

    if not storage.exists(name) or storage.size(name) != len(data):
        # Publish only complete files. Concurrent writers for a digest always
        # have the same bytes, and an interrupted write cannot poison a retry.
        staging = str(PurePosixPath(name).with_name(f"{uuid4().hex}.part"))
        temporary = storage.save(staging, ContentFile(data))
        try:
            Path(storage.path(temporary)).replace(storage.path(name))
        finally:
            Path(storage.path(temporary)).unlink(missing_ok=True)
    asset.file.name = name
    asset.content_type = detected or content_type
    asset.error = ""
