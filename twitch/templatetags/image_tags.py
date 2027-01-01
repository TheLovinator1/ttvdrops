import logging
import posixpath
from urllib.parse import ParseResult
from urllib.parse import urlparse

from django import template
from django.conf import settings
from django.core.files.storage import default_storage
from django.utils.html import format_html
from django.utils.safestring import SafeString

from facepunch.storage import MEDIA_PREFIX
from overwatch.storage import MEDIA_PREFIX as OVERWATCH_MEDIA_PREFIX
from publishers.models import PublisherStorage
from twitch.utils import normalize_twitch_image_url

register = template.Library()
logger = logging.getLogger("ttvdrops.image_tags")


def _media_exists(name: str) -> bool:
    """Return whether a stored media file exists without masking callers.

    Args:
        name: Storage-relative file name.

    Returns:
        True when the file can be served, False on a miss or storage error.
    """
    try:
        return default_storage.exists(name)
    except (ValueError, OSError) as exc:
        logger.debug("Error while resolving media file %s: %s", name, exc)
        return False


@register.inclusion_tag("facepunch/includes/reward_art.html")
def reward_art(
    src: str,
    video: str,
    *,
    alt: str = "",
    width: int,
    height: int | None = None,
    loading: str = "lazy",
    css_class: str = "",
) -> dict:
    """Return artwork with a local, verified MP4 when the reward has one."""
    video_url = ""
    if (
        video
        and video.startswith((
            MEDIA_PREFIX,
            OVERWATCH_MEDIA_PREFIX,
            PublisherStorage.media_prefix,
        ))
        and ".." not in video.split("/")
        and video.endswith(".mp4")
        and _media_exists(video)
    ):
        video_url = default_storage.url(video)
    return {
        "src": src,
        "video": video_url,
        "alt": alt,
        "width": width,
        "height": height,
        "loading": loading,
        "css_class": css_class,
    }


def _media_name(path: str, media_url: str) -> str | None:
    """Return the storage-relative name for a MEDIA_URL path.

    Args:
        path: URL path, without query string.
        media_url: Configured MEDIA_URL prefix.

    Returns:
        The storage-relative name, or None when the path is not local media.
    """
    if not path.startswith(media_url):
        return None
    return path[len(media_url) :].lstrip("/")


def get_format_url(
    image_url: str,
    fmt: str,
    width: int | None = None,
    height: int | None = None,
) -> str:
    """Convert an image URL to a different format.

    Local media variants are only returned when the converted file actually
    exists. Otherwise the original URL is returned so ``picture`` does not
    emit a ``<source>`` tag that would 404.

    Args:
        image_url: The original image URL
        fmt: The target format (webp or avif)
        width: Rendered width, used to prefer a pre-generated thumbnail
        height: Rendered height, used to prefer a pre-generated thumbnail

    Returns:
        The URL with the new format extension
    """
    if not image_url:
        return ""

    # Parse the URL to separate the path from query params
    parsed = urlparse(image_url)
    path = parsed.path

    # Only convert jpg, jpeg, and png to modern formats
    if not path.lower().endswith((".jpg", ".jpeg", ".png")):
        return image_url

    # Replace extension with new format using string manipulation to preserve forward slashes
    # (Path would convert to backslashes on Windows)
    dot_index: int = path.rfind(".")
    media_url: str = settings.MEDIA_URL or "/media/"
    local_media_name: str | None = _media_name(path, media_url)

    if local_media_name is not None:
        if width and height:
            sized_path: str = f"{path[:dot_index]}_{width}x{height}.{fmt}"
            sized_name: str = _media_name(sized_path, media_url) or ""
            if _media_exists(sized_name):
                return parsed._replace(path=sized_path).geturl()

        new_path: str = path[:dot_index] + f".{fmt}"
        new_name: str = _media_name(new_path, media_url) or ""
        if not new_name or not _media_exists(new_name):
            # The conversion has not been generated (or failed). Serving the
            # original file beats pointing the browser at a 404.
            return image_url
        return parsed._replace(path=new_path).geturl()

    new_path = path[:dot_index] + f".{fmt}"

    # Reconstruct URL with new path
    return parsed._replace(path=new_path).geturl()


@register.simple_tag
def picture(  # ruff:ignore[too-many-positional-parameters]
    src: str,
    alt: str = "",
    width: int | None = None,
    height: int | None = None,
    loading: str = "lazy",
    css_class: str = "",
    style: str = "",
) -> SafeString:
    """Render a responsive picture element with modern image formats.

    Args:
        src: The source image URL (jpg/png fallback)
        alt: Alt text for the image
        width: Width attribute
        height: Height attribute
        loading: Loading strategy (lazy/eager)
        css_class: CSS class to apply
        style: Inline styles to apply

    Returns:
        SafeString containing the picture element HTML
    """
    if not src:
        return SafeString("")

    # If the src points to a local MEDIA file but the underlying file is
    # missing on disk, prefer a modern variant that does exist, then fall
    # back to a small static placeholder. Never emit a URL that will 404.
    media_url: str = settings.MEDIA_URL or "/media/"
    parsed_src: ParseResult = urlparse(src)
    media_name: str | None = _media_name(parsed_src.path, media_url)
    if media_name is not None and not _media_exists(media_name):
        stem, _extension = posixpath.splitext(media_name)
        replacement_path: str = ""
        for fallback_extension in (".webp", ".avif"):
            candidate: str = f"{stem}{fallback_extension}"
            if _media_exists(candidate):
                replacement_path = f"{media_url.rstrip('/')}/{candidate}"
                break
        src = (
            parsed_src._replace(path=replacement_path).geturl()
            if replacement_path
            else "/static/404.svg"
        )

    # For Twitch and Kick CDN URLs, skip format conversion and use simple img tags.
    is_twitch_cdn: bool = "static-cdn.jtvnw.net" in src
    is_kick_cdn: bool = urlparse(src).netloc.endswith("kick.com")
    if is_twitch_cdn or is_kick_cdn:
        if is_twitch_cdn:
            src = normalize_twitch_image_url(src)
        return format_html(
            format_string='<img src="{src}"{width}{height}{loading}{css_class}{style}{alt} />',
            src=src,
            width=format_html(' width="{}"', width) if width else "",
            height=format_html(' height="{}"', height) if height else "",
            loading=format_html(' loading="{}"', loading) if loading else "",
            css_class=format_html(' class="{}"', css_class) if css_class else "",
            style=format_html(' style="{}"', style) if style else "",
            alt=format_html(' alt="{}"', alt) if alt is not None else "",
        )

    # Generate URLs for modern formats
    avif_url: str = get_format_url(src, "avif", width, height)
    webp_url: str = get_format_url(src, "webp", width, height)

    # Build source elements using format_html for safety
    sources: list[SafeString] = []

    # AVIF first (best compression)
    if avif_url != src:
        sources.append(
            format_html('<source srcset="{}" type="image/avif" />', avif_url),
        )

    # WebP second (good compression, widely supported)
    if webp_url != src:
        sources.append(
            format_html('<source srcset="{}" type="image/webp" />', webp_url),
        )

    # Build img tag with format_html
    img_html: SafeString = format_html(
        format_string='<img src="{src}"{width}{height}{loading}{css_class}{style}{alt} />',
        src=src,
        width=format_html(' width="{}"', width) if width else "",
        height=format_html(' height="{}"', height) if height else "",
        loading=format_html(' loading="{}"', loading) if loading else "",
        css_class=format_html(' class="{}"', css_class) if css_class else "",
        style=format_html(' style="{}"', style) if style else "",
        alt=format_html(' alt="{}"', alt) if alt is not None else "",
    )

    # Combine all parts safely
    return format_html(
        "<picture>{}{}</picture>",
        SafeString("".join(sources)),
        img_html,
    )
