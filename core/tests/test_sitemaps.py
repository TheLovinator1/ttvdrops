import xml.etree.ElementTree as ET  # ruff:ignore[suspicious-xml-etree-import]
from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from chzzk.models import ChzzkCampaign
from kick.models import KickCategory
from kick.models import KickDropCampaign
from kick.models import KickOrganization
from kick.models import KickReward
from twitch.models import DropBenefit
from twitch.models import DropCampaign
from twitch.models import Game

if TYPE_CHECKING:
    from django.test.client import Client
    from pytest_django.fixtures import SettingsWrapper


def _extract_locs(xml_bytes: bytes) -> list[str]:
    root = ET.fromstring(xml_bytes)  # ruff:ignore[suspicious-xml-element-tree-usage]
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    return [el.text for el in root.findall(".//s:loc", ns) if el.text]


def test_sitemap_static_contains_expected_links(
    client: Client,
    settings: SettingsWrapper,
) -> None:
    """Ensure the static sitemap contains the main site links across apps.

    This test checks a representative set of URLs from core, twitch, kick, and
    youtube apps as well as some misc static files like /robots.txt.
    """
    # Ensure deterministic BASE_URL
    settings.BASE_URL = "https://ttvdrops.org"  # pyright: ignore[reportAttributeAccessIssue]

    response = client.get(reverse("sitemap-static"))
    assert response.status_code == 200
    assert response["Content-Type"] == "application/xml"

    locs = _extract_locs(response.content)

    base = settings.BASE_URL.rstrip("/")  # pyright: ignore[reportAttributeAccessIssue]

    expected_paths = [
        reverse("core:dashboard"),
        reverse("core:search"),
        reverse("core:dataset_backups"),
        reverse("core:docs_rss"),
        reverse("core:docs_mcp"),
        reverse("core:privacy"),
        reverse("core:terms"),
        reverse("core:campaign_feed"),
        reverse("core:game_feed"),
        reverse("core:organization_feed"),
        reverse("core:reward_campaign_feed"),
        reverse("core:campaign_feed_atom"),
        reverse("core:campaign_feed_discord"),
        reverse("twitch:dashboard"),
        reverse("twitch:campaign_list"),
        reverse("twitch:games_grid"),
        reverse("twitch:games_list"),
        reverse("twitch:channel_list"),
        reverse("twitch:badge_list"),
        reverse("twitch:emote_gallery"),
        reverse("twitch:org_list"),
        reverse("twitch:reward_campaign_list"),
        reverse("twitch:export_campaigns_csv"),
        reverse("kick:dashboard"),
        reverse("kick:campaign_list"),
        reverse("kick:game_list"),
        reverse("kick:organization_list"),
        reverse("kick:campaign_feed"),
        reverse("kick:game_feed"),
        reverse("kick:organization_feed"),
        reverse("chzzk:dashboard"),
        reverse("facepunch:list"),
        reverse("chzzk:campaign_list"),
        reverse("chzzk:game_list"),
        reverse("chzzk:game_list_table"),
        reverse("chzzk:campaign_feed"),
        reverse("chzzk:campaign_feed_atom"),
        reverse("chzzk:campaign_feed_discord"),
        reverse("youtube:index"),
        "/about/",
        "/robots.txt",
    ]

    assert not any("/overwatch/" in url or "/publishers/" in url for url in locs)

    expected: set[str] = {base + p for p in expected_paths}

    for url in expected:
        assert url in locs, f"Expected {url} in sitemap, found {len(locs)} entries"


class TestSitemapImageExtensions(TestCase):
    """Sitemap URLs should advertise images for Google Images discovery."""

    def test_twitch_campaign_image_is_included(self) -> None:
        game = Game.objects.create(
            twitch_id="sitemap-game",
            name="sitemap_game",
            display_name="Sitemap Game",
        )
        DropCampaign.objects.create(
            twitch_id="sitemap-campaign",
            name="Sitemap Campaign",
            description="Campaign description",
            game=game,
            image_url="https://example.com/twitch-campaign.png",
            operation_names=["DropCampaignDetails"],
            is_fully_imported=True,
        )

        response = self.client.get("/sitemap-twitch-drops.xml")
        content: str = response.content.decode()

        assert response.status_code == 200
        assert (
            'xmlns:image="http://www.google.com/schemas/sitemap-image/1.1"' in content
        )
        assert (
            "<image:loc>https://example.com/twitch-campaign.png</image:loc>" in content
        )
        assert (
            "<image:title>Sitemap Campaign Twitch drop campaign</image:title>"
            in content
        )

    def test_kick_campaign_and_reward_images_are_included(self) -> None:
        org = KickOrganization.objects.create(
            kick_id="sitemap-org",
            name="Sitemap Org",
            logo_url="https://example.com/kick-logo.png",
        )
        category = KickCategory.objects.create(
            kick_id=424242,
            name="Sitemap Kick Game",
            slug="sitemap-kick-game",
            image_url="https://example.com/kick-game.png",
        )
        campaign = KickDropCampaign.objects.create(
            kick_id="sitemap-kick-campaign",
            name="Sitemap Kick Campaign",
            status="active",
            starts_at=datetime(2020, 1, 1, tzinfo=UTC),
            ends_at=datetime(2099, 12, 31, tzinfo=UTC),
            organization=org,
            category=category,
            rule_id=1,
            rule_name="Watch to redeem",
            is_fully_imported=True,
        )
        KickReward.objects.create(
            kick_id="sitemap-kick-reward",
            campaign=campaign,
            name="Sitemap Kick Reward",
            image_url="https://example.com/kick-reward.png",
        )

        response = self.client.get("/sitemap-kick.xml")
        content: str = response.content.decode()

        assert response.status_code == 200
        assert "<image:loc>https://example.com/kick-reward.png</image:loc>" in content
        assert "<image:loc>https://example.com/kick-game.png</image:loc>" in content
        assert "<image:loc>https://example.com/kick-logo.png</image:loc>" in content

    def test_chzzk_campaign_image_is_included(self) -> None:
        now = datetime.now(UTC)
        ChzzkCampaign.objects.create(
            campaign_no=987654,
            title="Sitemap Chzzk Campaign",
            image_url="https://example.com/chzzk-campaign.png",
            description="",
            category_type="GAME",
            category_id="sitemap-chzzk-game",
            category_value="Sitemap Chzzk Game",
            service_id="chzzk",
            state="ACTIVE",
            start_date=now,
            end_date=now,
            has_ios_based_reward=False,
            drops_campaign_not_started=False,
            source_api="unit-test",
        )

        response = self.client.get("/sitemap-chzzk.xml")
        content: str = response.content.decode()

        assert response.status_code == 200
        assert (
            "<image:loc>https://example.com/chzzk-campaign.png</image:loc>" in content
        )
        assert (
            "<image:loc>https://example.com/chzzk-campaign.png</image:loc>" in content
        )

    def test_twitch_others_sitemap_does_not_defer_image_dimensions(self) -> None:
        """Sitemap queries should select image dimensions to avoid per-row loads."""
        Game.objects.create(
            twitch_id="sitemap-deferred-game",
            name="sitemap_deferred_game",
            display_name="Sitemap Deferred Game",
            box_art_file="games/box_art/sitemap-deferred-game.jpg",
            box_art_width=600,
            box_art_height=800,
        )
        DropBenefit.objects.create(
            twitch_id="sitemap-deferred-benefit",
            name="Sitemap Deferred Benefit",
            image_file="benefits/images/sitemap-deferred-benefit.png",
            image_width=512,
            image_height=512,
        )

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get("/sitemap-twitch-others.xml")

        assert response.status_code == 200
        deferred_dimension_queries = [
            query["sql"]
            for query in queries.captured_queries
            if (
                'SELECT "twitch_dropbenefit"."id", "twitch_dropbenefit"."image_width"'
                in query["sql"]
                or 'SELECT "twitch_game"."id", "twitch_game"."box_art_width"'
                in query["sql"]
            )
        ]
        assert deferred_dimension_queries == []
