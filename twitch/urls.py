from typing import TYPE_CHECKING

from django.urls import path
from django.views.generic.base import RedirectView

from twitch import views

if TYPE_CHECKING:
    from django.urls.resolvers import URLPattern
    from django.urls.resolvers import URLResolver

app_name = "twitch"


urlpatterns: list[URLPattern | URLResolver] = [
    # /twitch/
    path("", views.dashboard_view, name="dashboard"),
    # Redirect old standalone Twitch v1 API URLs to the new combined API
    # These must come before the catch-all below.
    path(
        "api/v1/docs/",
        RedirectView.as_view(
            pattern_name="api-v1:openapi-view",
            permanent=True,
        ),
    ),
    path(
        "api/v1/openapi.json",
        RedirectView.as_view(
            pattern_name="api-v1:openapi-json",
            permanent=True,
        ),
    ),
    path(
        "api/v1/<path:rest>",
        RedirectView.as_view(
            url="/api/v1/twitch/%(rest)s",
            permanent=True,
            query_string=True,
        ),
    ),
    # /twitch/history/
    path("history/", views.history_view, name="history"),
    path(
        "history/event/<path:slug>/",
        views.history_event_detail_view,
        name="history_event_detail",
    ),
    # /twitch/badges/
    path("badges/", views.badge_list_view, name="badge_list"),
    # /twitch/badges/<set_id>/
    path("badges/<str:set_id>/", views.badge_set_detail_view, name="badge_set_detail"),
    # /twitch/campaigns/
    path("campaigns/", views.drop_campaign_list_view, name="campaign_list"),
    # /twitch/campaigns/<twitch_id>/
    path(
        "campaigns/<str:twitch_id>/",
        views.drop_campaign_detail_view,
        name="campaign_detail",
    ),
    # /twitch/benefits/
    path("benefits/", views.benefit_list_view, name="benefit_list"),
    # /twitch/benefits/<twitch_id>/
    path(
        "benefits/<str:twitch_id>/",
        views.benefit_detail_view,
        name="benefit_detail",
    ),
    # /twitch/campaigns/<twitch_id>/history/
    path(
        "campaigns/<str:twitch_id>/history/",
        views.drop_campaign_history_view,
        name="campaign_history",
    ),
    # /twitch/campaigns/<twitch_id>/history/tab/
    path(
        "campaigns/<str:twitch_id>/history/tab/",
        views.drop_campaign_history_tab_view,
        name="campaign_history_tab",
    ),
    # /twitch/channels/
    path("channels/", views.ChannelListView.as_view(), name="channel_list"),
    # /twitch/channels/<twitch_id>/
    path(
        "channels/<str:twitch_id>/",
        views.ChannelDetailView.as_view(),
        name="channel_detail",
    ),
    # /twitch/channels/<twitch_id>/history/
    path(
        "channels/<str:twitch_id>/history/",
        views.channel_history_view,
        name="channel_history",
    ),
    # /twitch/channels/<twitch_id>/history/tab/
    path(
        "channels/<str:twitch_id>/history/tab/",
        views.channel_history_tab_view,
        name="channel_history_tab",
    ),
    # /twitch/emotes/
    path("emotes/", views.emote_gallery_view, name="emote_gallery"),
    # /twitch/games/
    path("games/", views.GamesGridView.as_view(), name="games_grid"),
    # /twitch/games/list/
    path("games/list/", views.GamesListView.as_view(), name="games_list"),
    # /twitch/games/<twitch_id>/
    path("games/<str:twitch_id>/", views.GameDetailView.as_view(), name="game_detail"),
    # /twitch/games/<twitch_id>/history/
    path(
        "games/<str:twitch_id>/history/",
        views.game_history_view,
        name="game_history",
    ),
    # /twitch/games/<twitch_id>/history/tab/
    path(
        "games/<str:twitch_id>/history/tab/",
        views.game_history_tab_view,
        name="game_history_tab",
    ),
    # /twitch/organizations/
    path("organizations/", views.org_list_view, name="org_list"),
    # /twitch/organizations/<twitch_id>/
    path(
        "organizations/<str:twitch_id>/",
        views.organization_detail_view,
        name="organization_detail",
    ),
    # /twitch/organizations/<twitch_id>/history/
    path(
        "organizations/<str:twitch_id>/history/",
        views.organization_history_view,
        name="organization_history",
    ),
    # /twitch/organizations/<twitch_id>/history/tab/
    path(
        "organizations/<str:twitch_id>/history/tab/",
        views.organization_history_tab_view,
        name="organization_history_tab",
    ),
    # /twitch/reward-campaigns/
    path(
        "reward-campaigns/",
        views.reward_campaign_list_view,
        name="reward_campaign_list",
    ),
    # /twitch/reward-campaigns/<twitch_id>/
    path(
        "reward-campaigns/<str:twitch_id>/",
        views.reward_campaign_detail_view,
        name="reward_campaign_detail",
    ),
    # /twitch/reward-campaigns/<twitch_id>/history/
    path(
        "reward-campaigns/<str:twitch_id>/history/",
        views.reward_campaign_history_view,
        name="reward_campaign_history",
    ),
    # /twitch/reward-campaigns/<twitch_id>/history/tab/
    path(
        "reward-campaigns/<str:twitch_id>/history/tab/",
        views.reward_campaign_history_tab_view,
        name="reward_campaign_history_tab",
    ),
    # /twitch/sitewide/
    path(
        "sitewide/",
        views.sitewide_rewards_view,
        name="sitewide_rewards",
    ),
    # /twitch/stats/
    path("stats/", views.stats_view, name="stats"),
    # /twitch/reward/<twitch_id>/
    path(
        "reward/<str:twitch_id>/",
        views.reward_detail_view,
        name="reward_detail",
    ),
    # /twitch/rewards/no-game/
    path(
        "rewards/no-game/",
        views.game_less_rewards_view,
        name="game_less_rewards",
    ),
    # /twitch/export/campaigns/csv/
    path(
        "export/campaigns/csv/",
        views.export_campaigns_csv,
        name="export_campaigns_csv",
    ),
    # /twitch/export/campaigns/json/
    path(
        "export/campaigns/json/",
        views.export_campaigns_json,
        name="export_campaigns_json",
    ),
    # /twitch/export/games/csv/
    path("export/games/csv/", views.export_games_csv, name="export_games_csv"),
    # /twitch/export/games/json/
    path("export/games/json/", views.export_games_json, name="export_games_json"),
    # /twitch/export/organizations/csv/
    path(
        "export/organizations/csv/",
        views.export_organizations_csv,
        name="export_organizations_csv",
    ),
    # /twitch/export/organizations/json/
    path(
        "export/organizations/json/",
        views.export_organizations_json,
        name="export_organizations_json",
    ),
]
