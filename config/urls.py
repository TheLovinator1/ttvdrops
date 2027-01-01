from typing import TYPE_CHECKING

from django.conf import settings
from django.conf.urls.static import static
from django.templatetags.static import static as static_url
from django.urls import include
from django.urls import path
from django.views.generic.base import RedirectView

from core import views as core_views
from core.mcp import server as mcp_server

if TYPE_CHECKING:
    from django.urls.resolvers import URLPattern
    from django.urls.resolvers import URLResolver

urlpatterns: list[URLPattern | URLResolver] = [
    # Browsers and crawlers request the favicon from the site root even when
    # the page already links to the static asset.
    path(
        route="favicon.ico",
        view=RedirectView.as_view(url=static_url("favicon.ico"), permanent=True),
        name="favicon",
    ),
    path(route="sitemap.xml", view=core_views.sitemap_view, name="sitemap"),
    path(
        route="sitemap-static.xml",
        view=core_views.sitemap_static_view,
        name="sitemap-static",
    ),
    path(
        route="sitemap-twitch-channels.xml",
        view=core_views.sitemap_twitch_channels_view,
        name="sitemap-twitch-channels",
    ),
    path(
        route="sitemap-twitch-drops.xml",
        view=core_views.sitemap_twitch_drops_view,
        name="sitemap-twitch-drops",
    ),
    path(
        route="sitemap-twitch-others.xml",
        view=core_views.sitemap_twitch_others_view,
        name="sitemap-twitch-others",
    ),
    path(
        route="sitemap-kick.xml",
        view=core_views.sitemap_kick_view,
        name="sitemap-kick",
    ),
    path(
        route="sitemap-chzzk.xml",
        view=core_views.sitemap_chzzk_view,
        name="sitemap-chzzk",
    ),
    path(
        route="sitemap-youtube.xml",
        view=core_views.sitemap_youtube_view,
        name="sitemap-youtube",
    ),
    # MCP server (no trailing slash: some clients strip it)
    path(route="mcp", view=mcp_server),
    # Legacy Twitch URLs from before the app moved to /twitch/
    path(
        route="channels/",
        view=RedirectView.as_view(
            pattern_name="twitch:channel_list",
            permanent=True,
            query_string=True,
        ),
    ),
    path(
        route="games/",
        view=RedirectView.as_view(
            pattern_name="twitch:games_grid",
            permanent=True,
            query_string=True,
        ),
    ),
    # API v1
    path(
        "api/v1/",
        include("config.api", namespace="api-v1"),
    ),
    # Core app
    path(route="", view=include("core.urls", namespace="core")),
    path(route="facepunch/", view=include("facepunch.urls", namespace="facepunch")),
    path(route="overwatch/", view=include("overwatch.urls", namespace="overwatch")),
    path(route="publishers/", view=include("publishers.urls", namespace="publishers")),
    # Twitch app
    path(route="twitch/", view=include("twitch.urls", namespace="twitch")),
    # Kick app
    path(route="kick/", view=include("kick.urls", namespace="kick")),
    # Chzzk app
    path(route="chzzk/", view=include("chzzk.urls", namespace="chzzk")),
    # YouTube app
    path(route="youtube/", view=include("youtube.urls", namespace="youtube")),
]

# Match nginx's browsable public media directory during local development.
if settings.DEBUG:
    urlpatterns += static(
        settings.MEDIA_URL,
        document_root=settings.MEDIA_ROOT,
        show_indexes=True,
    )

if not settings.TESTING:
    from debug_toolbar.toolbar import debug_toolbar_urls

    urlpatterns = [*urlpatterns, *debug_toolbar_urls()]
