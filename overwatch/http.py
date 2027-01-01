"""Allowed origins for the Overwatch archive."""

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
    "SITE",
    "SITES",
    "RateLimitedError",
    "archive_location",
    "download",
]

SITE = "https://esports.overwatch.com/en-us/rewards"
SITES = {"twitch": SITE}
ASSET_HOSTS = frozenset({
    "a.storyblok.com",
    "esports.overwatch.com",
})
