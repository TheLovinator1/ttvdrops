import re
from typing import TYPE_CHECKING

from django.template.loader import render_to_string
from django.test import RequestFactory

from core.seo import MAX_PAGE_TITLE_LENGTH
from core.seo import truncate_title

if TYPE_CHECKING:
    from django.core.handlers.wsgi import WSGIRequest


def _render_meta_tags(context: dict | None = None, path: str = "/test/") -> str:
    """Helper function to render meta tags template with a test request and given context.

    Args:
        context: Optional dictionary of context variables to pass to the template.
        path: The URL path for the test request.

    Returns:
        The rendered HTML content of the meta tags.
    """
    request: WSGIRequest = RequestFactory().get(path)
    return render_to_string(
        "includes/meta_tags.html",
        context=context or {},
        request=request,
    )


def _extract_meta_content(content: str, key: str) -> str:
    """Extract the content of a meta tag by its name or property.

    Args:
        content: The full HTML content to search within.
        key: The value of the name or property attribute to match.

    Returns:
        The content attribute value of the matched meta tag.
    """
    pattern: re.Pattern[str] = re.compile(
        rf'<meta\s+(?:name|property)="{re.escape(key)}"\s+content="([^"]*)"\s*/?>',
    )
    match: re.Match[str] | None = pattern.search(content)
    assert match is not None, f"Expected meta tag for {key!r} in rendered output."
    return match.group(1)


def test_meta_tags_use_request_absolute_url_for_og_url_and_canonical() -> None:
    """Test that without page_url in context, og:url and canonical tags use request.build_absolute_uri."""
    content: str = _render_meta_tags(path="/drops/")

    assert _extract_meta_content(content, "og:url") == "https://ttvdrops.org/drops/"
    canonical_pattern: re.Pattern[str] = re.compile(
        r'<link\s+rel="canonical"\s+href="https://ttvdrops\.org/drops/"\s*/?>',
    )
    assert canonical_pattern.search(content) is not None


def test_meta_tags_use_explicit_page_url_for_og_url_and_canonical() -> None:
    """Test that providing page_url in context results in correct og:url and canonical tags."""
    content: str = _render_meta_tags(
        {
            "page_url": "https://ttvdrops.org/custom-page/",
        },
        path="/ignored/",
    )

    assert (
        _extract_meta_content(content, "og:url") == "https://ttvdrops.org/custom-page/"
    )
    canonical_pattern: re.Pattern[str] = re.compile(
        r'<link\s+rel="canonical"\s+href="https://ttvdrops\.org/custom-page/"\s*/?>',
    )
    assert canonical_pattern.search(content) is not None


def test_meta_tags_twitter_card_is_summary_with_default_image() -> None:
    """Without page_image, use the site icon as the summary image."""
    content: str = _render_meta_tags()

    assert _extract_meta_content(content, "twitter:card") == "summary"
    assert (
        _extract_meta_content(content, "twitter:image")
        == "https://ttvdrops.org/static/android-chrome-512x512.png"
    )
    assert (
        _extract_meta_content(content, "og:image")
        == "https://ttvdrops.org/static/android-chrome-512x512.png"
    )


def test_meta_tags_include_site_name() -> None:
    """Discord uses og:site_name as the provider name in previews."""
    content: str = _render_meta_tags()

    assert _extract_meta_content(content, "og:site_name") == "TTVDrops"


def test_meta_tags_twitter_card_is_summary_large_image_with_page_image() -> None:
    """Test that providing page_image in context results in twitter:card being summary_large_image and correct og:image and twitter:image tags."""
    content: str = _render_meta_tags({
        "page_image": "https://ttvdrops.org/image.png",
        "page_image_width": 1200,
        "page_image_height": 630,
    })

    assert _extract_meta_content(content, "twitter:card") == "summary_large_image"
    assert (
        _extract_meta_content(content, "og:image") == "https://ttvdrops.org/image.png"
    )
    assert (
        _extract_meta_content(content, "twitter:image")
        == "https://ttvdrops.org/image.png"
    )
    assert _extract_meta_content(content, "og:image:width") == "1200"
    assert _extract_meta_content(content, "og:image:height") == "630"


def test_meta_tags_use_summary_card_for_small_images() -> None:
    """Small square images should not be marked as summary_large_image."""
    content: str = _render_meta_tags({
        "page_image": "https://ttvdrops.org/media/reward.png",
        "page_image_width": 160,
        "page_image_height": 160,
    })

    assert _extract_meta_content(content, "twitter:card") == "summary"


def test_meta_tags_render_feed_discovery_links() -> None:
    """RSS/Atom links from SEO context are emitted for crawlers."""
    content: str = _render_meta_tags({
        "feed_links": [
            {
                "rel": "alternate",
                "type": "application/rss+xml",
                "title": "Latest Twitch drops (RSS)",
                "href": "https://ttvdrops.org/rss/campaigns/",
            },
        ],
    })

    assert 'rel="alternate"' in content
    assert 'type="application/rss+xml"' in content
    assert 'title="Latest Twitch drops (RSS)"' in content
    assert 'href="https://ttvdrops.org/rss/campaigns/"' in content


def test_meta_tags_render_pagination_links() -> None:
    """Test that pagination_info in context results in correct prev/next link tags in output."""
    content: str = _render_meta_tags({
        "pagination_info": [
            {"rel": "prev", "url": "https://ttvdrops.org/page/1/"},
            {"rel": "next", "url": "https://ttvdrops.org/page/3/"},
        ],
    })

    assert '<link rel="prev" href="https://ttvdrops.org/page/1/" />' in content
    assert '<link rel="next" href="https://ttvdrops.org/page/3/" />' in content


def test_meta_tags_allow_large_image_previews() -> None:
    """Indexable pages opt into large Google Images previews."""
    content: str = _render_meta_tags()

    assert (
        _extract_meta_content(content, "robots")
        == "index, follow, max-image-preview:large"
    )


def test_meta_tags_keep_noindex_without_image_preview_directive() -> None:
    """Noindex pages keep their explicit robots directive."""
    content: str = _render_meta_tags({"robots_directive": "noindex, follow"})

    assert _extract_meta_content(content, "robots") == "noindex, follow"


def test_meta_tags_include_image_alt_text() -> None:
    """Open Graph and Twitter image tags describe the image for search engines."""
    content: str = _render_meta_tags({
        "page_title": "Example Drop Campaign",
        "page_image": "https://ttvdrops.org/image.png",
    })

    assert _extract_meta_content(content, "og:image:alt") == "Example Drop Campaign"
    assert (
        _extract_meta_content(content, "twitter:image:alt") == "Example Drop Campaign"
    )


def test_truncate_title_keeps_short_titles_unchanged() -> None:
    """Short campaign titles are not modified."""
    assert truncate_title("Test Campaign - Test Game Twitch Drops") == (
        "Test Campaign - Test Game Twitch Drops"
    )


def test_truncate_title_keeps_rendered_title_under_70_characters() -> None:
    """Overlong titles are truncated so the rendered title stays under 70 chars."""
    title: str = truncate_title(
        "A Very Long Campaign Name That Keeps Going And Going - "
        "A Very Long Game Name Twitch Drops",
    )

    assert len(title) <= MAX_PAGE_TITLE_LENGTH
    assert len(title) < 70
    assert title.endswith("…")
