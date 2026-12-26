from __future__ import annotations

from typing import Any
from typing import TypedDict

from core.base_url import build_absolute_uri

MIN_META_DESCRIPTION_LENGTH = 120
MAX_META_DESCRIPTION_LENGTH = 160
# Keep the rendered <title> under 70 characters. The base template appends the
# " | TTVDrops" suffix only when it still fits.
MAX_PAGE_TITLE_LENGTH = 69


class SeoMeta(TypedDict, total=False):
    """Shared typed optional SEO metadata for template context generation."""

    page_url: str | None
    page_image: str | None
    page_image_width: int | None
    page_image_height: int | None
    og_type: str
    schema_data: dict[str, Any] | None
    breadcrumb_schema: dict[str, Any] | None
    pagination_info: list[dict[str, str]] | None
    feed_links: list[dict[str, str]] | None
    published_date: str | None
    modified_date: str | None
    robots_directive: str


def truncate_title(
    text: str,
    max_length: int = MAX_PAGE_TITLE_LENGTH,
) -> str:
    """Truncate a page title so the rendered title fits in search results.

    The base template only appends ``" | TTVDrops"`` when the resulting
    ``<title>`` stays under 70 characters.

    Args:
        text: The title to truncate.
        max_length: Maximum length of the returned page title.

    Returns:
        The normalized title, truncated at a word boundary with an ellipsis
        if it exceeds ``max_length``.
    """
    title = " ".join((text or "").split())
    if len(title) <= max_length:
        return title

    truncated = title[: max_length - 1].rstrip()
    if " " in truncated:
        truncated = truncated.rsplit(" ", 1)[0].rstrip()
    return f"{truncated}…"


def truncate_description(
    text: str,
    max_length: int = MAX_META_DESCRIPTION_LENGTH,
) -> str:
    """Truncate text to a reasonable description length (for meta tags).

    Args:
        text: The text to truncate.
        max_length: Maximum length for the description.

    Returns:
        Truncated text with ellipsis if needed.
    """
    if not text:
        return ""
    text = text.strip()
    if len(text) <= max_length:
        return text
    return text[:max_length].rsplit(" ", 1)[0] + "…"


def build_meta_description(
    text: str | None,
    *,
    default: str,
    padding: str,
    min_length: int = MIN_META_DESCRIPTION_LENGTH,
    max_length: int = MAX_META_DESCRIPTION_LENGTH,
) -> str:
    """Return a meta description long enough to be useful in search results.

    Search engines flag descriptions shorter than roughly 50 characters, so
    short descriptions are extended with a site-wide explanation, while longer
    ones are capped so search engines can show the full snippet.

    Args:
        text: Page-specific description, or None to use the site default.
        default: Site default used when ``text`` is empty.
        padding: Explanation appended to short descriptions.
        min_length: Minimum length to pad up to.
        max_length: Maximum length before truncation.

    Returns:
        str: Description between the minimum and maximum supported lengths.
    """
    description: str = " ".join((text or default).split())
    if description and description[-1] not in ".!?…":
        description += "."

    while len(description) < min_length:
        separator: str = " " if description else ""
        description = f"{description}{separator}{padding}"

    return truncate_description(description, max_length)


def build_image_object(
    image_url: str,
    creator_name: str,
    creator_url: str,
    *,
    copyright_notice: str | None = None,
) -> dict[str, Any]:
    """Build a Schema.org ImageObject with attribution metadata.

    This intentionally omits a ``license`` property: most archived images are
    third-party artwork, logos, or trademarks, so TTVDrops should only credit
    them rather than claim a license for them.

    Args:
        image_url: Relative or absolute image URL.
        creator_name: Human-readable creator/owner name.
        creator_url: URL for the creator organization or fallback owner page.
        copyright_notice: Optional copyright text.

    Returns:
        Dict with ImageObject fields used in structured data.
    """
    creator: dict[str, str] = {
        "@type": "Organization",
        "name": creator_name,
        "url": creator_url,
    }

    return {
        "@type": "ImageObject",
        "contentUrl": build_absolute_uri(image_url),
        "creditText": creator_name,
        "copyrightNotice": copyright_notice or creator_name,
        "creator": creator,
    }
