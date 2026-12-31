import importlib
from typing import TYPE_CHECKING

import pytest
from django.conf import settings
from django.test.utils import override_settings
from django.urls import clear_url_caches
from django.urls import resolve
from django.urls import reverse

from config.urls import urlpatterns

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path
    from types import ModuleType

    from django.test import Client


def _pattern_strings(module: ModuleType) -> Iterable[str]:
    """Return string representations of the URL patterns' route/regex."""
    return (str(p.pattern) for p in module.urlpatterns)


def _reload_urls_with(**overrides) -> ModuleType:
    """Reload `config.urls` while temporarily overriding Django settings.

    Returns:
        ModuleType: The `config.urls` module as imported under the
            overridden settings. The real `config.urls` module is reloaded
            back to the test-default settings before this function returns.
    """
    # Import under overridden settings
    with override_settings(**overrides):
        mod = importlib.reload(importlib.import_module("config.urls"))

    # Restore to the normal test settings to avoid leaking changes to other tests
    importlib.reload(importlib.import_module("config.urls"))
    return mod


def test_top_level_named_routes_available() -> None:
    """Top-level routes defined in `config.urls` are reversible."""
    assert reverse("sitemap") == "/sitemap.xml"
    assert reverse("favicon") == "/favicon.ico"

    # ensure the included `twitch` namespace is present
    msg: str = f"Expected 'twitch:dashboard' to reverse to '/twitch/', got {reverse('twitch:dashboard')}"
    assert reverse("twitch:dashboard") == "/twitch/", msg

    youtube_msg: str = f"Expected 'youtube:index' to reverse to '/youtube/', got {reverse('youtube:index')}"
    assert reverse("youtube:index") == "/youtube/", youtube_msg


def test_root_favicon_redirects_to_static_asset(client: Client) -> None:
    """Browsers and crawlers can fetch the favicon from the site root."""
    response = client.get("/favicon.ico")

    assert response.status_code == 301
    assert response["Location"] == "/static/favicon.ico"


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("/channels/", "/twitch/channels/"),
        ("/games/", "/twitch/games/"),
    ],
)
def test_legacy_twitch_urls_redirect(
    client: Client,
    source: str,
    target: str,
) -> None:
    """Old root-level Twitch URLs permanently redirect to their new homes."""
    response = client.get(source)

    assert response.status_code == 301
    assert response["Location"] == target


def test_legacy_twitch_urls_preserve_query_string(client: Client) -> None:
    """Query strings (for example search filters) survive the redirect."""
    response = client.get("/channels/?search=example&page=2")

    assert response.status_code == 301
    assert response["Location"] == "/twitch/channels/?search=example&page=2"


def test_debug_tools_not_present_while_testing() -> None:
    """Django Debug Toolbar URL patterns are not present while running tests."""
    # Default test environment should *not* expose debug routes.
    mod = _reload_urls_with(TESTING=True)
    patterns = list(_pattern_strings(mod))
    assert not any("__debug__" in p or "debug" in p for p in patterns)


@pytest.mark.parametrize(
    "url_name",
    [
        "sitemap",
        "sitemap-static",
        "sitemap-twitch-channels",
        "sitemap-twitch-drops",
        "sitemap-twitch-others",
        "sitemap-kick",
        "sitemap-chzzk",
        "sitemap-youtube",
    ],
)
def test_static_sitemap_urls(url_name: str) -> None:
    """Test that static sitemap URLs resolve correctly."""
    url: str = reverse(url_name)
    resolved_view: str = resolve(url).view_name
    assert resolved_view == url_name


def test_app_url_inclusion() -> None:
    """Test that app-specific URLs are included in urlpatterns."""
    assert any("core.urls" in str(pattern) for pattern in urlpatterns)
    assert any("twitch.urls" in str(pattern) for pattern in urlpatterns)
    assert any("kick.urls" in str(pattern) for pattern in urlpatterns)
    assert any("youtube.urls" in str(pattern) for pattern in urlpatterns)


def test_media_serving_in_development(client: Client, tmp_path: Path) -> None:
    """Local directory links work with the same media paths used by nginx."""
    media = tmp_path / "media"
    videos = media / "facepunch" / "media"
    videos.mkdir(parents=True)
    (videos / "hammer.mp4").write_bytes(b"saved video")
    artwork = media / "overwatch" / "media"
    artwork.mkdir(parents=True)
    (artwork / "spray.png").write_bytes(b"saved artwork")
    urls = importlib.import_module("config.urls")
    try:
        with override_settings(DEBUG=True, MEDIA_ROOT=media):
            importlib.reload(urls)
            clear_url_caches()
            assert b"facepunch/" in client.get("/media/").content
            assert b"overwatch/" in client.get("/media/").content
            assert b"hammer.mp4" in client.get("/media/facepunch/media/").content
            assert b"spray.png" in client.get("/media/overwatch/media/").content
            response = client.get("/media/facepunch/media/hammer.mp4")
            assert response["Content-Type"] == "video/mp4"
            assert b"".join(response) == b"saved video"
            response = client.get("/media/overwatch/media/spray.png")
            assert response["Content-Type"] == "image/png"
            assert b"".join(response) == b"saved artwork"
    finally:
        importlib.reload(urls)
        clear_url_caches()


def test_debug_toolbar_urls() -> None:
    """Test that debug toolbar URLs are included when appropriate."""
    if not settings.TESTING:
        assert any("debug_toolbar" in str(pattern) for pattern in urlpatterns)
