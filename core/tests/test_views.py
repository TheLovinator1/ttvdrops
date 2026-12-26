from datetime import UTC
from datetime import datetime as dt
from datetime import timedelta
from typing import TYPE_CHECKING

from django.test import RequestFactory
from django.test import TestCase
from django.test.utils import override_settings
from django.urls import reverse
from django.utils import timezone

from core.views import _build_base_url
from kick.models import KickCategory
from kick.models import KickDropCampaign
from kick.models import KickOrganization
from twitch.models import DropCampaign
from twitch.models import Game
from twitch.models import Reward
from twitch.models import RewardCampaign

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse


@override_settings(ALLOWED_HOSTS=["example.com"])
class TestBuildBaseUrl(TestCase):
    """Test cases for the _build_base_url utility function."""

    def setUp(self) -> None:
        """Set up the test case with a request factory."""
        self.factory = RequestFactory()

    def test_valid_base_url(self) -> None:
        """Test that the base URL is built correctly."""
        base_url: str = _build_base_url()
        assert base_url == "https://ttvdrops.org"


class TestSitemapViews(TestCase):
    """Test cases for sitemap views."""

    def test_sitemap_twitch_channels_view(self) -> None:
        """Test that the Twitch channels sitemap view returns a valid XML response."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("sitemap-twitch-channels"),
        )
        assert response.status_code == 200
        assert "<urlset" in response.content.decode()

    def test_sitemap_twitch_drops_view(self) -> None:
        """Test that the Twitch drops sitemap view returns a valid XML response."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("sitemap-twitch-drops"),
        )
        assert response.status_code == 200
        assert "<urlset" in response.content.decode()


class TestCoreDashboardKickSection(TestCase):
    """Tests for the Kick campaigns section within the core dashboard."""

    def _make_org(self, kick_id: str, name: str) -> KickOrganization:
        return KickOrganization.objects.create(kick_id=kick_id, name=name)

    def _make_category(self, kick_id: int, name: str) -> KickCategory:
        return KickCategory.objects.create(
            kick_id=kick_id,
            name=name,
            slug=name.lower().replace(" ", "-"),
        )

    def _make_campaign(
        self,
        kick_id: str,
        name: str,
        category: KickCategory | None,
        organization: KickOrganization,
    ) -> KickDropCampaign:
        return KickDropCampaign.objects.create(
            kick_id=kick_id,
            name=name,
            status="active",
            starts_at=dt(2020, 1, 1, tzinfo=UTC),
            ends_at=dt(2099, 12, 31, tzinfo=UTC),
            organization=organization,
            category=category,
            rule_id=1,
            rule_name="Watch to redeem",
            is_fully_imported=True,
        )

    def test_shows_organization_under_game_heading(self) -> None:
        """Organization name should appear under the game heading, not per-campaign."""
        org: KickOrganization = self._make_org("org-test-1", "Test Studio")
        cat: KickCategory = self._make_category(999, "Test Game")
        self._make_campaign("camp-test-1", "Test Campaign", cat, org)

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:dashboard"),
        )
        content: str = response.content.decode()

        assert response.status_code == 200
        # Organization should be near the game heading
        assert "Test Studio" in content
        # Game name should appear
        assert "Test Game" in content

    def test_dashboard_uses_representative_kick_image(self) -> None:
        """Homepage social metadata should use relevant artwork when available."""
        org: KickOrganization = self._make_org("org-img-dash", "Image Dashboard Org")
        cat: KickCategory = self._make_category(997, "Image Dashboard Game")
        cat.image_url = "https://example.com/dashboard-game.png"
        cat.save(update_fields=["image_url"])
        self._make_campaign("camp-img-dash", "Image Dashboard Campaign", cat, org)

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:dashboard"),
        )

        assert response.status_code == 200
        assert (
            response.context["page_image"] == "https://example.com/dashboard-game.png"
        )
        assert "https://example.com/dashboard-game.png" in response.content.decode()

    def test_table_of_contents_links_to_campaign_card(self) -> None:
        """The dashboard table of contents should link to each campaign card."""
        org: KickOrganization = self._make_org("org-toc-1", "TOC Studio")
        cat: KickCategory = self._make_category(998, "TOC Game")
        campaign: KickDropCampaign = self._make_campaign(
            "camp-toc-1",
            "TOC Campaign",
            cat,
            org,
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:dashboard"),
        )
        content: str = response.content.decode()

        assert response.status_code == 200
        assert 'aria-label="Drops table of contents"' in content
        assert f'href="#kick-campaign-{campaign.kick_id}"' in content
        assert f'id="kick-campaign-{campaign.kick_id}"' in content

    def test_unknown_category_shows_org_link_in_heading(self) -> None:
        """Campaigns without a category should show org name as the heading."""
        org: KickOrganization = self._make_org("org-uncat-1", "Uncategorized Org")
        campaign: KickDropCampaign = self._make_campaign(
            "camp-uncat-1",
            "No Category Campaign",
            None,
            org,
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:dashboard"),
        )
        content: str = response.content.decode()

        assert response.status_code == 200
        assert campaign.name in content
        # Org name should appear as a link to the org detail page
        org_url: str = reverse("kick:organization_detail", args=[org.kick_id])
        assert org_url in content
        assert "Unknown Category" not in content


class TestCoreDashboardRewardCampaigns(TestCase):
    """Tests for the reward campaign section within the core dashboard."""

    def test_core_dashboard_renders_reward_campaign_rewards(self) -> None:
        """Core dashboard reward cards should list their individual rewards."""
        now = timezone.now()
        campaign: RewardCampaign = RewardCampaign.objects.create(
            twitch_id="core-dashboard-reward",
            name="Core Dashboard Reward",
            brand="Core Brand",
            starts_at=now - timedelta(hours=1),
            ends_at=now + timedelta(hours=1),
            status="ACTIVE",
        )
        Reward.objects.create(
            reward_campaign=campaign,
            twitch_id="core-dashboard-reward-item-1",
            name="Core Dashboard Reward Item",
            thumbnail_image_url="https://example.com/reward-thumbnail.png",
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:dashboard"),
        )
        content: str = response.content.decode()

        assert response.status_code == 200
        assert "Core Dashboard Reward Item" in content
        assert "https://example.com/reward-thumbnail.png" in content


class TestCoreDashboardLatestCampaign(TestCase):
    """Tests for the "Last updated" line on the core dashboard."""

    def test_shows_most_recently_added_campaign(self) -> None:
        """The dashboard should show when the newest campaign was added."""
        org: KickOrganization = KickOrganization.objects.create(
            kick_id="org-latest-1",
            name="Latest Org",
        )
        campaign: KickDropCampaign = KickDropCampaign.objects.create(
            kick_id="camp-latest-1",
            name="Latest Campaign",
            status="active",
            starts_at=dt(2020, 1, 1, tzinfo=UTC),
            ends_at=dt(2099, 12, 31, tzinfo=UTC),
            organization=org,
            rule_id=1,
            rule_name="Watch to redeem",
            is_fully_imported=True,
        )
        added_at = dt(2020, 1, 2, 3, 4, 5, tzinfo=UTC)
        KickDropCampaign.objects.filter(pk=campaign.pk).update(added_at=added_at)

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:dashboard"),
        )
        content: str = response.content.decode()

        assert response.status_code == 200
        assert "Last updated" in content
        assert 'datetime="2020-01-02T03:04:05+00:00"' in content

    def test_shows_empty_state_without_campaigns(self) -> None:
        """The dashboard should handle having no campaigns gracefully."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:dashboard"),
        )
        content: str = response.content.decode()

        assert response.status_code == 200
        assert "No campaigns have been added yet." in content


class TestCoreDashboardPagination(TestCase):
    """Tests for no-JS pagination and the fetch/htmx campaign fragment."""

    def _create_active_campaigns(self, count: int) -> list[DropCampaign]:
        now = timezone.now()
        campaigns: list[DropCampaign] = []
        for index in range(count):
            game: Game = Game.objects.create(
                twitch_id=f"pagination-game-{index}",
                name=f"Pagination Game {index + 1:02d}",
                display_name=f"Pagination Game {index + 1:02d}",
                slug=f"pagination-game-{index}",
            )
            campaigns.append(
                DropCampaign.objects.create(
                    twitch_id=f"pagination-campaign-{index}",
                    name=f"Pagination Campaign {index + 1:02d}",
                    game=game,
                    start_at=now - timedelta(minutes=index + 1),
                    end_at=now + timedelta(hours=1),
                ),
            )
        return campaigns

    def test_dashboard_paginates_games_with_working_links(self) -> None:
        """Page 1 links to page 2, and page 2 renders through normal requests."""
        self._create_active_campaigns(13)

        first_response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:dashboard"),
        )
        first_content: str = first_response.content.decode()

        assert first_response.status_code == 200
        assert "Pagination Game 01" in first_content
        assert "Pagination Game 13" not in first_content
        assert 'href="/?page=2"' in first_content
        assert "data-dashboard-next" in first_content
        assert "data-dashboard-prev" not in first_content

        second_response: _MonkeyPatchedWSGIResponse = self.client.get(
            f"{reverse('core:dashboard')}?page=2",
        )
        second_content: str = second_response.content.decode()

        assert second_response.status_code == 200
        assert "Pagination Game 13" in second_content
        assert "Pagination Game 01" not in second_content
        assert 'href="/?page=1"' in second_content
        assert "data-dashboard-prev" in second_content

    def test_partial_fragment_contains_only_next_page(self) -> None:
        """The fetch fragment returns campaign markup and pagination metadata."""
        self._create_active_campaigns(13)

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:dashboard_twitch_campaigns_partial"),
            {"page": 2},
        )
        content: str = response.content.decode()

        assert response.status_code == 200
        assert "Pagination Game 13" in content
        assert "Pagination Game 01" not in content
        assert "<html" not in content
        assert "data-dashboard-games" in content
        assert "data-dashboard-pagination" in content
        assert "data-dashboard-toc-items" in content
        assert "data-dashboard-prev" not in content
