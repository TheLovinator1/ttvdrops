"""Paths and media rules for the Overwatch archive."""

from django.utils.deconstruct import deconstructible

from core.archive_storage import MEDIA_TYPES
from core.archive_storage import ArchiveStorage
from core.archive_storage import preview_kind
from core.archive_storage import save_content

__all__ = [
    "MEDIA_PREFIX",
    "MEDIA_TYPES",
    "PRIVATE_PREFIX",
    "OverwatchStorage",
    "preview_kind",
    "save_content",
]

PRIVATE_PREFIX = "overwatch/source/"
MEDIA_PREFIX = "overwatch/media/"


@deconstructible
class OverwatchStorage(ArchiveStorage):
    """Keep existing Overwatch media URLs and migration paths stable."""

    media_prefix = MEDIA_PREFIX
    private_prefix = PRIVATE_PREFIX
