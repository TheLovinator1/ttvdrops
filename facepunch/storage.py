"""Paths and media rules for the Facepunch archive."""

from django.utils.deconstruct import deconstructible

from core.archive_storage import MEDIA_TYPES
from core.archive_storage import ArchiveStorage
from core.archive_storage import preview_kind
from core.archive_storage import save_content

__all__ = [
    "MEDIA_PREFIX",
    "MEDIA_TYPES",
    "PLACEHOLDER_DIGESTS",
    "PRIVATE_PREFIX",
    "FacepunchStorage",
    "preview_kind",
    "save_content",
]

PRIVATE_PREFIX = "facepunch/source/"
MEDIA_PREFIX = "facepunch/media/"
# Facepunch's generic placeholder media can be returned with a successful HTTP
# status for many unrelated rewards. Do not treat those bytes as reward artwork.
PLACEHOLDER_DIGESTS = frozenset({
    "ac4f6afec890106808ce1c24c5b7db67553d2a9316f7fb438f9e35b02f705560",
    "88a82a1fec4c8833ded9ac00147b2656cbf53b08edb2b22627c13dccc5ff3176",
})


@deconstructible
class FacepunchStorage(ArchiveStorage):
    """Keep existing Facepunch media URLs and migration paths stable."""

    media_prefix = MEDIA_PREFIX
    private_prefix = PRIVATE_PREFIX
    placeholder_digests = PLACEHOLDER_DIGESTS
