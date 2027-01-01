"""Allowed origins for the Facepunch archive."""

from core.archive_http import ARCHIVE_HOST
from core.archive_http import ARCHIVE_HOSTS
from core.archive_http import ASSET_LIMIT
from core.archive_http import PAGE_LIMIT
from core.archive_http import RateLimitedError
from core.archive_http import archive_location
from core.archive_http import download

__all__ = [
    "ARCHIVE_HOST",
    "ARCHIVE_HOSTS",
    "ASSET_HOSTS",
    "ASSET_LIMIT",
    "PAGE_LIMIT",
    "SITES",
    "RateLimitedError",
    "archive_location",
    "download",
]

SITES = {name: f"https://{name}.facepunch.com/" for name in ("kick", "twitch")}
ASSET_HOSTS = frozenset({
    "twitch.facepunch.com",
    "kick.facepunch.com",
    "files.facepunch.com",
    "rust.facepunch.com",
    "cdn.facepunch.com",
    "assets.facepunch.com",
    "static-cdn.jtvnw.net",
    "images.kick.com",
    "files.kick.com",
    "fonts.googleapis.com",
    "cdn.jsdelivr.net",
})
