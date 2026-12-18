"""Build Discord component embed payloads for link previews.

Discord renders a custom link preview when a page includes a
``discord:component-embed`` script or link element in its server-rendered
``<head>``. The payload must be a JSON object with a single top-level
Container component and must stay under 3,000 bytes.

See https://docs.discord.com/developers/link-previews/component-embeds
"""

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from core.base_url import build_absolute_uri

if TYPE_CHECKING:
    from collections.abc import Iterable

    from core.types import JsonObject

MAX_EMBED_BYTES = 3000
MAX_BUTTON_LABEL_LENGTH = 80
MAX_BUTTON_URL_LENGTH = 512
MAX_IMAGE_URL_LENGTH = 2048

DEFAULT_ACCENT_COLOR = 5793266
TWITCH_ACCENT_COLOR = 0x9146FF
KICK_ACCENT_COLOR = 0x53FC18
CHZZK_ACCENT_COLOR = 0x00FFA3


def escape_markdown(text: str) -> str:
    """Escape characters that would otherwise be interpreted as markdown.

    Args:
        text: Plain text to escape.

    Returns:
        str: Text with Discord markdown characters escaped.
    """
    markdown_escape_chars = ("\\", "*", "_", "~", "`", "|", ">", "[", "]", "#")
    for char in markdown_escape_chars:
        text = text.replace(char, f"\\{char}")
    return text


def _clean_text(text: str, limit: int) -> str:
    """Collapse whitespace and truncate text on a word boundary.

    Args:
        text: Text to clean.
        limit: Maximum length before escaping markdown.

    Returns:
        str: Cleaned and markdown-escaped text.
    """
    cleaned: str = " ".join((text or "").split())
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].rsplit(" ", 1)[0].rstrip() + "…"
    return escape_markdown(cleaned)


def _clean_markdown_text(text: str, limit: int) -> str:
    """Trim markdown text on a line boundary while preserving formatting.

    Args:
        text: Markdown text to clean.
        limit: Maximum length in characters.

    Returns:
        str: Trimmed markdown with line breaks and markdown markers intact.
    """
    cleaned: str = (text or "").strip()
    if len(cleaned) <= limit:
        return cleaned

    truncated: str = cleaned[:limit]
    newline_index: int = truncated.rfind("\n")
    if newline_index > 0:
        return truncated[:newline_index].rstrip() + "\n…"
    return truncated.rsplit(" ", 1)[0].rstrip() + "…"


def _valid_url(url: str, *, max_length: int) -> str:
    """Return the URL when it is a usable absolute HTTP(S) URL.

    Args:
        url: URL to validate.
        max_length: Maximum allowed URL length.

    Returns:
        str: The URL, or an empty string when it cannot be used.
    """
    url = (url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        return ""
    if len(url) > max_length:
        return ""
    return url


def _absolute_http_url(url: str, *, max_length: int) -> str:
    """Resolve a relative URL and validate that the result is HTTP(S).

    URLs with a non-HTTP scheme (for example ``javascript:``) are rejected
    before they can be turned into an absolute URL.

    Args:
        url: Relative or absolute URL.
        max_length: Maximum allowed URL length.

    Returns:
        str: Absolute HTTP(S) URL, or an empty string when unusable.
    """
    url = (url or "").strip()
    if not url:
        return ""

    scheme: str = urlsplit(url).scheme.lower()
    if scheme and scheme not in {"http", "https"}:
        return ""

    return _valid_url(build_absolute_uri(url), max_length=max_length)


def embed_buttons(*entries: tuple[str, str]) -> list[dict[str, str]]:
    """Build a list of link buttons, skipping entries without a usable URL.

    Relative URLs are resolved against ``settings.BASE_URL`` so the resulting
    buttons always point at absolute URLs.

    Args:
        *entries: ``(label, url)`` pairs.

    Returns:
        list[dict[str, str]]: Button definitions for the component embed.
    """
    buttons: list[dict[str, str]] = []
    buttons_by_url: dict[str, dict[str, str]] = {}
    for label, url in entries:
        absolute_url: str = _absolute_http_url(
            url,
            max_length=MAX_BUTTON_URL_LENGTH,
        )
        if not label or not absolute_url:
            continue
        existing_button: dict[str, str] | None = buttons_by_url.get(absolute_url)
        if existing_button is not None:
            existing_labels: list[str] = existing_button["label"].split(" / ")
            if label not in existing_labels:
                existing_button["label"] = f"{existing_button['label']} / {label}"[
                    :MAX_BUTTON_LABEL_LENGTH
                ]
            continue
        button: dict[str, str] = {
            "label": label[:MAX_BUTTON_LABEL_LENGTH],
            "url": absolute_url,
        }
        buttons.append(button)
        buttons_by_url[absolute_url] = button
    return buttons


def _normalize_buttons(
    buttons: Iterable[Mapping[str, str] | tuple[str, str]],
) -> list[dict[str, str]]:
    """Validate and normalize button definitions.

    Args:
        buttons: Mapping entries with ``label`` and ``url`` keys, or tuples.

    Returns:
        list[dict[str, str]]: At most five valid link buttons.
    """
    max_buttons = 5
    normalized: list[dict[str, str]] = []
    for button in buttons:
        if isinstance(button, Mapping):
            label = str(button.get("label", ""))
            url = str(button.get("url", ""))
        else:
            label, url = button

        absolute_url: str = _absolute_http_url(
            url,
            max_length=MAX_BUTTON_URL_LENGTH,
        )
        if not label or not absolute_url:
            continue

        normalized.append({
            "label": label.strip()[:MAX_BUTTON_LABEL_LENGTH],
            "url": absolute_url,
        })
        if len(normalized) >= max_buttons:
            break
    return normalized


def _normalize_gallery(
    items: Iterable[Mapping[str, str] | tuple[str, str]],
) -> list[dict[str, str]]:
    """Validate and normalize media gallery items.

    Args:
        items: Mapping entries with ``url`` and optional ``description`` keys,
            or ``(url, description)`` tuples.

    Returns:
        list[dict[str, str]]: At most ten valid media gallery items.
    """
    max_gallery_items = 10
    max_gallery_description_length = 100
    gallery: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for item in items:
        if isinstance(item, Mapping):
            url = str(item.get("url", ""))
            description = str(item.get("description", ""))
        else:
            url, description = item

        absolute_url: str = _absolute_http_url(
            url,
            max_length=MAX_IMAGE_URL_LENGTH,
        )
        if not absolute_url or absolute_url in seen_urls:
            continue

        seen_urls.add(absolute_url)
        gallery_item: dict[str, str] = {"url": absolute_url}
        description_text: str = _clean_text(
            description,
            max_gallery_description_length,
        )
        if description_text:
            gallery_item["description"] = description_text

        gallery.append(gallery_item)
        if len(gallery) >= max_gallery_items:
            break
    return gallery


def _serialize(payload: JsonObject) -> str:
    """Serialize the payload compactly, escaping characters that could break HTML.

    Args:
        payload: Component embed payload.

    Returns:
        str: Compact JSON safe to embed inside a ``<script>`` element.
    """
    data: str = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    return data.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")


def _markdown_url(url: str) -> str:
    """Escape parentheses and whitespace so a URL cannot break markdown links.

    Args:
        url: Absolute HTTP(S) URL.

    Returns:
        str: URL safe to place inside a Discord markdown link.
    """
    return url.replace("(", "%28").replace(")", "%29").replace(" ", "%20")


def _make_payload(  # ruff:ignore[too-many-positional-parameters]
    title: str,
    description: str,
    image_url: str,
    gallery: list[dict[str, str]],
    buttons: list[dict[str, str]],
    accent_color: int,
    page_url: str = "",
) -> JsonObject:
    """Assemble the Container component for the embed.

    Args:
        title: Markdown-escaped title.
        description: Markdown-escaped description, may be empty.
        image_url: Absolute thumbnail URL, may be empty.
        gallery: Valid media gallery items.
        buttons: Valid link buttons.
        accent_color: Container accent color as a 24-bit integer.
        page_url: Absolute URL the title should link to, may be empty.

    Returns:
        JsonObject: Component embed payload.
    """
    title_content: str = title
    if page_url:
        title_content = f"**[{title}]({_markdown_url(page_url)})**"
    content: str = f"# {title_content}"
    if description:
        content += f"\n{description}"

    text_display: JsonObject = {"type": 10, "content": content}
    components: list[JsonObject] = []
    if image_url:
        components.append({
            "type": 9,
            "components": [text_display],
            "accessory": {"type": 11, "media": {"url": image_url}},
        })
    else:
        components.append(text_display)

    if gallery:
        components.extend((
            {"type": 14, "spacing": 1},
            {
                "type": 12,
                "items": [
                    {
                        "media": {"url": item["url"]},
                        **(
                            {"description": item["description"]}
                            if item.get("description")
                            else {}
                        ),
                    }
                    for item in gallery
                ],
            },
        ))

    if buttons:
        components.extend((
            {"type": 14, "spacing": 1},
            {
                "type": 1,
                "components": [
                    {
                        "type": 2,
                        "style": 5,
                        "label": button["label"],
                        "url": button["url"],
                    }
                    for button in buttons
                ],
            },
        ))

    return {
        "component": {
            "type": 17,
            "accent_color": accent_color,
            "components": components,
        },
    }


def build_component_embed(
    *,
    title: str,
    description: str = "",
    description_is_markdown: bool = False,
    image_url: str = "",
    page_url: str = "",
    gallery: Iterable[Mapping[str, str] | tuple[str, str]] = (),
    buttons: Iterable[Mapping[str, str] | tuple[str, str]] = (),
    accent_color: int = DEFAULT_ACCENT_COLOR,
    max_bytes: int = MAX_EMBED_BYTES,
) -> str:
    """Build a Discord component embed JSON payload under the size limit.

    Optional parts are dropped in order of least importance until the payload
    fits within Discord's 3,000-byte limit.

    Args:
        title: Embed title.
        description: Description shown under the title.
        description_is_markdown: Preserve line breaks and markdown formatting in
            the description instead of escaping it. Only use this for trusted,
            server-generated text.
        image_url: Optional thumbnail image URL.
        page_url: Optional URL to link the title to.
        gallery: Optional media gallery images shown below the text.
        buttons: Optional link buttons.
        accent_color: Container accent color as a 24-bit integer.
        max_bytes: Maximum serialized payload size in bytes.

    Returns:
        str: Compact JSON payload, or an empty string if nothing fits.
    """
    max_page_url_length = 2048
    max_title_length = 120
    description_length_candidates: tuple[int, ...] = (
        2500,
        2400,
        2300,
        2200,
        2100,
        2000,
        1800,
        1600,
        1400,
        1200,
        1000,
        850,
        700,
        550,
        450,
        350,
        250,
        160,
        90,
        50,
        0,
    )
    image: str = _absolute_http_url(image_url, max_length=MAX_IMAGE_URL_LENGTH)
    link_url: str = _absolute_http_url(page_url, max_length=max_page_url_length)
    normalized_gallery: list[dict[str, str]] = _normalize_gallery(gallery)
    normalized_buttons: list[dict[str, str]] = _normalize_buttons(buttons)

    title_candidates: list[str] = []
    for limit in (max_title_length, 80, 50, 30):
        candidate: str = _clean_text(title, limit)
        if candidate and candidate not in title_candidates:
            title_candidates.append(candidate)
    if not title_candidates:
        title_candidates = ["TTVDrops"]

    description_candidates: list[str] = []
    for limit in description_length_candidates:
        if not limit:
            candidate = ""
        elif description_is_markdown:
            candidate = _clean_markdown_text(description, limit)
        else:
            candidate = _clean_text(description, limit)
        if candidate not in description_candidates:
            description_candidates.append(candidate)

    candidates: Iterable[tuple[str, str, bool, int, int]] = (
        (
            title_text,
            description_text,
            keep_image,
            button_count,
            gallery_count,
        )
        for title_text in title_candidates
        for description_text in description_candidates
        for keep_image in (True, False)
        if not (keep_image and not image)
        for button_count in range(len(normalized_buttons), -1, -1)
        for gallery_count in range(len(normalized_gallery), -1, -1)
    )
    for (
        title_text,
        description_text,
        keep_image,
        button_count,
        gallery_count,
    ) in candidates:
        payload: JsonObject = _make_payload(
            title_text,
            description_text,
            image if keep_image else "",
            normalized_gallery[:gallery_count],
            normalized_buttons[:button_count],
            accent_color,
            link_url,
        )
        data: str = _serialize(payload)
        if len(data.encode("utf-8")) <= max_bytes:
            return data

    return ""
