import json
import re
import xml.etree.ElementTree as ET  # ruff:ignore[suspicious-xml-etree-import]
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any

from django.conf import settings
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from chzzk.models import ChzzkCampaign

if TYPE_CHECKING:
    from datetime import datetime

    from django.test.client import _MonkeyPatchedWSGIResponse


class ChzzkCampaignRewardSummaryTests(TestCase):
    """Tests for ChzzkCampaign.reward_summary."""

    def _make_campaign(self, title: str = "Once Human S5 Drops") -> ChzzkCampaign:
        now = timezone.now()
        return ChzzkCampaign.objects.create(
            campaign_no=8001,
            title=title,
            description="",
            category_type="GAME",
            category_id="once_human",
            category_value="Once Human",
            service_id="chzzk",
            state="ACTIVE",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
            has_ios_based_reward=False,
            drops_campaign_not_started=False,
            source_api="unit-test",
        )

    def _add_reward(self, campaign: ChzzkCampaign, number: int, title: str) -> None:
        campaign.rewards.create(  # pyright: ignore[reportAttributeAccessIssue]
            reward_no=number,
            title=title,
            reward_type="ITEM",
            campaign_reward_type="Standard",
            condition_type="watch",
            condition_for_minutes=30,
            ios_based_reward=False,
            code_remaining_count=10,
        )

    def test_lists_rewards(self) -> None:
        """The summary should name every reward."""
        campaign: ChzzkCampaign = self._make_campaign()
        self._add_reward(campaign, 1, "Wilderness Outlaw Hood")
        self._add_reward(campaign, 2, "Stinger Bulbfly")

        assert campaign.reward_summary == (
            "Once Human S5 Drops campaign gives Wilderness Outlaw Hood "
            "and Stinger Bulbfly"
        )

    def test_returns_empty_string_without_rewards(self) -> None:
        """A campaign without rewards has no summary."""
        assert not self._make_campaign().reward_summary


class ChzzkDashboardViewTests(TestCase):
    """Test cases for the dashboard view of the chzzk app."""

    def test_dashboard_view_no_n_plus_one_on_rewards(self) -> None:
        """Test that the dashboard view does not trigger an N+1 query for rewards."""
        now = timezone.now()
        base_kwargs = {
            "category_type": "game",
            "category_id": "1",
            "category_value": "TestGame",
            "service_id": "chzzk",
            "state": "ACTIVE",
            "start_date": now - timedelta(days=1),
            "end_date": now + timedelta(days=1),
            "has_ios_based_reward": False,
            "drops_campaign_not_started": False,
            "source_api": "unit-test",
        }
        reward_kwargs = {
            "reward_type": "ITEM",
            "campaign_reward_type": "Standard",
            "condition_type": "watch",
            "ios_based_reward": False,
            "code_remaining_count": 100,
        }

        campaign1 = ChzzkCampaign.objects.create(
            campaign_no=9001,
            title="C1",
            **base_kwargs,
        )
        campaign1.rewards.create(  # pyright: ignore[reportAttributeAccessIssue]
            reward_no=901,
            title="R1",
            condition_for_minutes=10,
            **reward_kwargs,
        )  # pyright: ignore[reportAttributeAccessIssue]
        campaign2 = ChzzkCampaign.objects.create(
            campaign_no=9002,
            title="C2",
            **base_kwargs,
        )
        campaign2.rewards.create(  # pyright: ignore[reportAttributeAccessIssue]
            reward_no=902,
            title="R2",
            condition_for_minutes=20,
            **reward_kwargs,
        )  # pyright: ignore[reportAttributeAccessIssue]

        with CaptureQueriesContext(connection) as one_campaign_ctx:
            self.client.get(reverse("chzzk:dashboard"))
        query_count_two = len(one_campaign_ctx)

        campaign3 = ChzzkCampaign.objects.create(
            campaign_no=9003,
            title="C3",
            **base_kwargs,
        )
        campaign3.rewards.create(  # pyright: ignore[reportAttributeAccessIssue]
            reward_no=903,
            title="R3",
            condition_for_minutes=30,
            **reward_kwargs,
        )  # pyright: ignore[reportAttributeAccessIssue]

        with CaptureQueriesContext(connection) as three_campaign_ctx:
            self.client.get(reverse("chzzk:dashboard"))
        query_count_three = len(three_campaign_ctx)

        # With prefetch_related, adding more campaigns should not add extra queries per campaign.
        assert query_count_two == query_count_three

    def test_dashboard_view_excludes_testing_state_campaigns(self) -> None:
        """Test that the dashboard view excludes campaigns in the TESTING state."""
        now: datetime = timezone.now()

        ChzzkCampaign.objects.create(
            campaign_no=1001,
            title="Testing campaign",
            description="Should be excluded",
            category_type="game",
            category_id="1",
            category_value="TestGame",
            service_id="chzzk",
            state="TESTING",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
            has_ios_based_reward=False,
            drops_campaign_not_started=False,
            source_api="unit-test",
        )

        included: ChzzkCampaign = ChzzkCampaign.objects.create(
            campaign_no=1002,
            title="Active campaign",
            description="Should be included",
            category_type="game",
            category_id="1",
            category_value="TestGame",
            service_id="chzzk",
            state="ACTIVE",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
            has_ios_based_reward=False,
            drops_campaign_not_started=False,
            source_api="unit-test",
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("chzzk:dashboard"),
        )
        assert response.status_code == 200
        campaigns: list[ChzzkCampaign] = list(response.context["active_campaigns"])

        assert included in campaigns
        assert all(c.state != "TESTING" for c in campaigns)

    def test_embed_buttons_only_link_to_chzzk(self) -> None:
        """Chzzk embeds should not cross-link to Twitch or Kick."""
        for route_name in ("chzzk:dashboard", "chzzk:campaign_list"):
            response: _MonkeyPatchedWSGIResponse = self.client.get(
                reverse(route_name),
            )
            buttons: list[dict[str, str]] = response.context["discord_embed_buttons"]

            assert [button["label"] for button in buttons] == [
                "Chzzk Drops",
                "Campaigns",
            ]
            assert all(
                button["url"] == "https://chzzk.naver.com/"
                or button["url"].startswith(f"{settings.BASE_URL}/chzzk/")
                for button in buttons
            )

    def test_campaign_detail_view_renders_chzzk_campaign_and_rewards(self) -> None:
        """Test that the campaign detail view correctly renders the details of a chzzk campaign and its rewards."""
        now: datetime = timezone.now()

        campaign: ChzzkCampaign = ChzzkCampaign.objects.create(
            campaign_no=2001,
            title="Campaign Detail Test",
            description="Detailed campaign description",
            category_type="game",
            category_id="1",
            category_value="TestGame",
            service_id="chzzk",
            state="ACTIVE",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
            has_ios_based_reward=False,
            drops_campaign_not_started=False,
            source_api="unit-test",
        )

        campaign.rewards.create(  # pyright: ignore[reportAttributeAccessIssue]
            reward_no=10,
            title="Reward A",
            reward_type="ITEM",
            campaign_reward_type="Standard",
            condition_type="watch",
            condition_for_minutes=15,
            ios_based_reward=False,
            code_remaining_count=100,
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("chzzk:campaign_detail", args=[campaign.campaign_no]),
        )
        assert response.status_code == 200

        content: str = response.content.decode()
        assert campaign.title in content
        assert "Reward A" in content
        assert "watch" in content
        assert "100" in content
        assert "No" in content  # ios_based_reward=False

    def test_campaign_detail_view_fetches_rewards_once(self) -> None:
        """Rendering a campaign detail page should query rewards only once."""
        now: datetime = timezone.now()
        campaign: ChzzkCampaign = ChzzkCampaign.objects.create(
            campaign_no=2002,
            title="Campaign Detail Query Test",
            description="",
            category_type="game",
            category_id="1",
            category_value="TestGame",
            service_id="chzzk",
            state="ACTIVE",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
            has_ios_based_reward=False,
            drops_campaign_not_started=False,
            source_api="unit-test",
        )
        campaign.rewards.create(  # pyright: ignore[reportAttributeAccessIssue]
            reward_no=11,
            title="Reward B",
            reward_type="ITEM",
            campaign_reward_type="Standard",
            condition_type="watch",
            condition_for_minutes=15,
            ios_based_reward=False,
            code_remaining_count=100,
        )

        with CaptureQueriesContext(connection) as queries:
            response: _MonkeyPatchedWSGIResponse = self.client.get(
                reverse("chzzk:campaign_detail", args=[campaign.campaign_no]),
            )

        assert response.status_code == 200
        reward_queries: list[str] = [
            query["sql"] for query in queries if "chzzk_chzzkreward" in query["sql"]
        ]
        assert len(reward_queries) == 1

    def test_campaign_detail_exposes_image_metadata(self) -> None:
        """Chzzk detail schema should expose an attributed preferred image."""
        now: datetime = timezone.now()
        campaign: ChzzkCampaign = ChzzkCampaign.objects.create(
            campaign_no=2004,
            title="Chzzk Image Campaign",
            image_url="https://example.com/chzzk-campaign.png",
            description="",
            category_type="GAME",
            category_id="image-game",
            category_value="Image Game",
            service_id="chzzk",
            state="ACTIVE",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
            has_ios_based_reward=False,
            drops_campaign_not_started=False,
            source_api="unit-test",
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("chzzk:campaign_detail", args=[campaign.campaign_no]),
        )

        assert response.status_code == 200
        assert (
            response.context["page_image"] == "https://example.com/chzzk-campaign.png"
        )
        schema: dict[str, Any] = json.loads(response.context["schema_data"])
        assert schema["image"]["@type"] == "ImageObject"
        assert schema["image"]["contentUrl"] == "https://example.com/chzzk-campaign.png"
        assert schema["image"]["creditText"] == campaign.category_display
        assert schema["mainEntityOfPage"]["primaryImageOfPage"] == schema["image"]

    def test_campaign_detail_tabs_are_server_rendered_for_no_javascript(
        self,
    ) -> None:
        """JSON tab should be a real link and its panel should render server-side."""
        now: datetime = timezone.now()
        campaign: ChzzkCampaign = ChzzkCampaign.objects.create(
            campaign_no=2003,
            title="Campaign Tab Test",
            description="",
            category_type="game",
            category_id="1",
            category_value="TestGame",
            service_id="chzzk",
            state="ACTIVE",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
            has_ios_based_reward=False,
            drops_campaign_not_started=False,
            source_api="unit-test",
        )
        url: str = reverse("chzzk:campaign_detail", args=[campaign.campaign_no])

        response: _MonkeyPatchedWSGIResponse = self.client.get(f"{url}?tab=json")

        assert response.status_code == 200
        content: str = response.content.decode()
        assert 'href="?tab=json"' in content
        campaign_markup: str = content.split('id="campaign-panel"', 1)[1].split(
            ">",
            1,
        )[0]
        json_markup: str = content.split('id="json-panel"', 1)[1].split(">", 1)[0]
        assert "hidden" in campaign_markup
        assert "hidden" not in json_markup

    def test_campaign_feed_only_includes_campaigns_with_raw_json(self) -> None:
        """Test that the RSS feed only includes campaigns with raw JSON data."""
        now: datetime = timezone.now()

        excluded: ChzzkCampaign = ChzzkCampaign.objects.create(
            campaign_no=3001,
            title="No JSON campaign",
            description="Excluded because no raw JSON",
            category_type="game",
            category_id="1",
            category_value="TestGame",
            service_id="chzzk",
            state="ACTIVE",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
            has_ios_based_reward=False,
            drops_campaign_not_started=False,
            source_api="unit-test",
        )

        included_v1: ChzzkCampaign = ChzzkCampaign.objects.create(
            campaign_no=3002,
            title="JSON v1 campaign",
            description="Included because raw_json_v1 is present",
            category_type="game",
            category_id="1",
            category_value="TestGame",
            service_id="chzzk",
            state="ACTIVE",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
            has_ios_based_reward=False,
            drops_campaign_not_started=False,
            source_api="unit-test",
            raw_json_v1={"foo": "bar"},
        )

        included_v2: ChzzkCampaign = ChzzkCampaign.objects.create(
            campaign_no=3003,
            title="JSON v2 campaign",
            description="Included because raw_json_v2 is present",
            category_type="game",
            category_id="1",
            category_value="TestGame",
            service_id="chzzk",
            state="ACTIVE",
            start_date=now - timedelta(days=2),
            end_date=now + timedelta(days=2),
            has_ios_based_reward=False,
            drops_campaign_not_started=False,
            source_api="unit-test",
            raw_json_v2={"foo": "bar"},
        )

        limited = self.client.get(reverse("chzzk:campaign_feed"), {"limit": 1})
        assert included_v2.title not in limited.content.decode()

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("chzzk:campaign_feed"),
        )
        assert response.status_code == 200

        content: str = response.content.decode()
        assert included_v1.title in content
        assert included_v2.title in content
        assert excluded.title not in content

    def test_all_chzzk_feed_routes_keep_legacy_ids_and_use_new_links(self) -> None:
        """Every Chzzk feed route keeps legacy GUIDs and uses new-domain links."""
        now: datetime = timezone.now()
        campaign: ChzzkCampaign = ChzzkCampaign.objects.create(
            campaign_no=3004,
            title="Feed ID campaign",
            description="Included because raw_json_v1 is present",
            category_type="game",
            category_id="1",
            category_value="TestGame",
            service_id="chzzk",
            state="ACTIVE",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
            has_ios_based_reward=False,
            drops_campaign_not_started=False,
            source_api="unit-test",
            raw_json_v1={"foo": "bar"},
        )
        testing: ChzzkCampaign = ChzzkCampaign.objects.create(
            campaign_no=549,
            title="Testing campaign",
            description="Hidden from feeds",
            category_type="game",
            category_id="1",
            category_value="TestGame",
            service_id="chzzk",
            state="TESTING",
            start_date=now,
            end_date=now + timedelta(days=1),
            has_ios_based_reward=False,
            drops_campaign_not_started=False,
            source_api="unit-test",
            raw_json_v1={"foo": "bar"},
        )

        for url_name in (
            "chzzk:campaign_feed",
            "chzzk:campaign_feed_atom",
            "chzzk:campaign_feed_discord",
        ):
            response: _MonkeyPatchedWSGIResponse = self.client.get(
                reverse(url_name),
                {"limit": 1},
            )
            assert response.status_code == 200, url_name
            content: str = response.content.decode()
            assert testing.title not in content
            assert campaign.title in content

            guids: list[str] = re.findall(r"<guid[^>]*>([^<]+)</guid>", content)
            assert guids, f"Expected GUIDs in {url_name}"
            assert all(
                guid.startswith("https://ttvdrops.lovinator.space/") for guid in guids
            ), f"Expected legacy GUIDs in {url_name}, got: {guids}"
            expected_guid: str = (
                "https://ttvdrops.lovinator.space"
                f"{reverse('chzzk:campaign_detail', args=[campaign.pk])}"
            )
            assert expected_guid in content, url_name

            links: list[str] = re.findall(r"<link>([^<]+)</link>", content)
            assert links, f"Expected links in {url_name}"
            assert all(link.startswith("https://ttvdrops.org/") for link in links), (
                f"Expected new-domain links in {url_name}, got: {links}"
            )
            detail_url = reverse("chzzk:campaign_detail", args=[campaign.campaign_no])
            assert f"https://ttvdrops.org{detail_url}" in links
            assert self.client.get(detail_url).status_code == 200


class ChzzkCategoryViewTests(TestCase):
    """Tests for Chzzk game and category detail pages."""

    def _make_campaign(
        self,
        campaign_no: int,
        *,
        category_type: str = "GAME",
        category_id: str = "dokkaebi",
        category_value: str = "Dokkaebi",
        title: str = "Category Campaign",
    ) -> ChzzkCampaign:
        now = timezone.now()
        return ChzzkCampaign.objects.create(
            campaign_no=campaign_no,
            title=title,
            description="Category campaign description",
            category_type=category_type,
            category_id=category_id,
            category_value=category_value,
            service_id="chzzk",
            state="ACTIVE",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
            has_ios_based_reward=False,
            drops_campaign_not_started=False,
            source_api="unit-test",
        )

    def test_game_detail_lists_all_campaigns_for_category(self) -> None:
        """The game page should list every campaign in the category."""
        first = self._make_campaign(8101, title="First Category Campaign")
        second = self._make_campaign(8102, title="Second Category Campaign")
        self._make_campaign(
            8103,
            category_id="other-game",
            category_value="Other Game",
            title="Other Campaign",
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("chzzk:game_detail", args=[first.category_id]),
        )

        assert response.status_code == 200
        content = response.content.decode()
        assert first.title in content
        assert second.title in content
        assert "Other Campaign" not in content
        assert (
            f'href="{reverse("chzzk:game_detail", args=[first.category_id])}"'
            not in content
        )

    def test_category_detail_images_tab_shows_campaign_reward_images(self) -> None:
        """Images tab should show rewards earned from campaigns."""
        campaign = self._make_campaign(8250, title="Images Tab Campaign")
        reward = campaign.rewards.create(  # pyright: ignore[reportAttributeAccessIssue]
            reward_no=9501,
            title="Images Tab Reward",
            reward_type="ITEM",
            campaign_reward_type="",
            condition_type="watch",
            condition_for_minutes=30,
            ios_based_reward=False,
            code_remaining_count=10,
            image_url="https://example.com/chzzk-reward.png",
        )
        url = reverse("chzzk:game_detail", args=[campaign.category_id])

        response: _MonkeyPatchedWSGIResponse = self.client.get(f"{url}?tab=images")

        assert response.status_code == 200
        content = response.content.decode()
        assert 'data-tab-name="images"' in content
        images_panel: str = content.split('id="images-panel"', 1)[1]
        reward_url: str = (
            reverse("chzzk:campaign_detail", args=[campaign.campaign_no])
            + f"#reward-{reward.reward_no}"
        )
        assert reward_url in images_panel
        assert "Images Tab Reward" in images_panel

    def test_category_detail_lists_non_game_campaigns(self) -> None:
        """Non-game categories should render through the generic route."""
        campaign = self._make_campaign(
            8201,
            category_type="ETC",
            category_id="sci_tech",
            category_value="Science & Tech",
            title="Science Category Campaign",
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse(
                "chzzk:category_detail",
                args=[campaign.category_type, campaign.category_id],
            ),
        )

        assert response.status_code == 200
        content = response.content.decode()
        assert campaign.title in content
        assert "Science &amp; Tech" in content
        assert "ETC" in content

    def test_unknown_category_returns_404(self) -> None:
        """Unknown categories should return 404."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("chzzk:game_detail", args=["does-not-exist"]),
        )

        assert response.status_code == 404

    def test_category_status_tabs(self) -> None:
        """Status tabs should filter the active, upcoming, and past sections."""
        now = timezone.now()
        active = self._make_campaign(9401, title="Active Tab Campaign")
        expired = self._make_campaign(9402, title="Past Tab Campaign")
        ChzzkCampaign.objects.filter(pk=active.pk).update(
            start_date=now - timedelta(hours=1),
            end_date=now + timedelta(hours=1),
        )
        ChzzkCampaign.objects.filter(pk=expired.pk).update(
            start_date=now - timedelta(days=3),
            end_date=now - timedelta(days=2),
        )
        url = reverse("chzzk:game_detail", args=[active.category_id])

        active_response: _MonkeyPatchedWSGIResponse = self.client.get(
            f"{url}?status=active",
        )
        active_content = active_response.content.decode()
        assert active_response.status_code == 200
        assert 'id="active-campaigns-heading"' in active_content
        assert 'id="expired-campaigns-heading"' not in active_content

        upcoming_response: _MonkeyPatchedWSGIResponse = self.client.get(
            f"{url}?status=upcoming",
        )
        upcoming_content = upcoming_response.content.decode()
        assert upcoming_response.status_code == 200
        assert 'id="empty-status-message"' in upcoming_content
        assert "No upcoming campaigns" in upcoming_content


class ChzzkCampaignListFilterTests(TestCase):
    """Tests for Chzzk campaign list status tabs."""

    def _make_campaign(
        self,
        campaign_no: int,
        *,
        title: str,
        start_date: datetime,
        end_date: datetime,
        is_ios: bool = False,
        state: str = "ACTIVE",
    ) -> ChzzkCampaign:
        return ChzzkCampaign.objects.create(
            campaign_no=campaign_no,
            title=title,
            description="",
            category_type="GAME",
            category_id="test-game",
            category_value="Test Game",
            service_id="chzzk",
            state=state,
            start_date=start_date,
            end_date=end_date,
            has_ios_based_reward=is_ios,
            drops_campaign_not_started=False,
            source_api="unit-test",
        )

    def test_status_tabs_filter_campaigns(self) -> None:
        """Status tabs should only show campaigns in the selected state."""
        now = timezone.now()
        active = self._make_campaign(
            9101,
            title="Active Filter Campaign",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
        )
        expired = self._make_campaign(
            9102,
            title="Expired Filter Campaign",
            start_date=now - timedelta(days=3),
            end_date=now - timedelta(days=2),
        )
        upcoming = self._make_campaign(
            9103,
            title="Upcoming Filter Campaign",
            start_date=now + timedelta(days=1),
            end_date=now + timedelta(days=2),
        )

        for status, included, excluded in (
            ("active", active, expired),
            ("expired", expired, upcoming),
            ("upcoming", upcoming, active),
        ):
            response: _MonkeyPatchedWSGIResponse = self.client.get(
                reverse("chzzk:campaign_list"),
                {"status": status},
            )
            content = response.content.decode()
            assert response.status_code == 200
            assert included.title in content
            assert excluded.title not in content
            assert response.context["selected_status"] == status

    def test_ios_only_tab_filters_ios_rewards(self) -> None:
        """The iOS available tab should show campaigns with iOS-based rewards."""
        now = timezone.now()
        ios_campaign = self._make_campaign(
            9201,
            title="iOS Campaign",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
            is_ios=True,
        )
        other_campaign = self._make_campaign(
            9202,
            title="Non iOS Campaign",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("chzzk:campaign_list"),
            {"status": "ios"},
        )
        content = response.content.decode()

        assert response.status_code == 200
        assert ios_campaign.title in content
        assert other_campaign.title not in content
        assert "iOS available" in content

    def test_testing_campaigns_are_hidden_by_default(self) -> None:
        """Testing campaigns should not appear unless explicitly requested."""
        now = timezone.now()
        visible = self._make_campaign(
            9301,
            title="Visible Campaign",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
        )
        testing = self._make_campaign(
            9302,
            title="Testing Campaign",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
            state="TESTING",
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("chzzk:campaign_list"),
        )
        content = response.content.decode()

        assert response.status_code == 200
        assert visible.title in content
        assert testing.title not in content
        assert "Show testing campaigns" in content

    def test_testing_campaigns_can_be_shown(self) -> None:
        """The hide-testing toggle can reveal testing campaigns."""
        now = timezone.now()
        testing = self._make_campaign(
            9303,
            title="Visible Testing Campaign",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
            state="TESTING",
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("chzzk:campaign_list"),
            {"show_testing": "1"},
        )
        content = response.content.decode()

        assert response.status_code == 200
        assert testing.title in content
        assert "Show testing campaigns" in content
        assert 'name="show_testing"' in content

    def test_toggle_preserves_current_page(self) -> None:
        """Toggling testing visibility should not reset the current page."""
        now = timezone.now()
        for index in range(26):
            self._make_campaign(
                9600 + index,
                title=f"Paged Campaign {index}",
                start_date=now - timedelta(days=1),
                end_date=now + timedelta(days=1),
            )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("chzzk:campaign_list"),
            {"show_testing": "1", "page": "2"},
        )
        content = response.content.decode()

        assert response.status_code == 200
        assert 'name="page" value="2"' in content
        assert response.context["page_url"] == (
            "https://ttvdrops.org/chzzk/campaigns/?show_testing=1&page=2"
        )


class ChzzkGameListViewTests(TestCase):
    """Tests for the Chzzk games grid and list pages."""

    def _make_campaign(
        self,
        campaign_no: int,
        category_id: str,
        name: str,
    ) -> ChzzkCampaign:
        now = timezone.now()
        return ChzzkCampaign.objects.create(
            campaign_no=campaign_no,
            title="Game List Campaign",
            description="",
            category_type="GAME",
            category_id=category_id,
            category_value=name,
            service_id="chzzk",
            state="ACTIVE",
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
            has_ios_based_reward=False,
            drops_campaign_not_started=False,
            source_api="unit-test",
        )

    def test_game_list_grid_renders_categories(self) -> None:
        """The games grid should show categories and a list view link."""
        campaign = self._make_campaign(9301, "dokkaebi", "Dokkaebi")

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("chzzk:game_list"),
        )
        content = response.content.decode()

        assert response.status_code == 200
        assert campaign.category_value in content
        assert reverse("chzzk:game_list_table") in content

    def test_game_list_table_renders_categories(self) -> None:
        """The games table should show categories and a grid view link."""
        campaign = self._make_campaign(9302, "dokkaebi", "Dokkaebi")

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("chzzk:game_list_table"),
        )
        content = response.content.decode()

        assert response.status_code == 200
        assert campaign.category_value in content
        assert reverse("chzzk:game_list") in content


class ChzzkSitemapViewTests(TestCase):
    """Tests for the Chzzk sitemap."""

    def _make_campaign(
        self,
        campaign_no: int,
        *,
        category_type: str = "GAME",
        category_id: str = "dokkaebi",
        state: str = "ACTIVE",
    ) -> ChzzkCampaign:
        now = timezone.now()
        return ChzzkCampaign.objects.create(
            campaign_no=campaign_no,
            title="Sitemap Campaign",
            description="",
            category_type=category_type,
            category_id=category_id,
            category_value="Dokkaebi",
            service_id="chzzk",
            state=state,
            start_date=now - timedelta(days=1),
            end_date=now + timedelta(days=1),
            has_ios_based_reward=False,
            drops_campaign_not_started=False,
            source_api="unit-test",
        )

    def _get_locs(self) -> list[str]:
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("sitemap-chzzk"),
        )
        assert response.status_code == 200
        assert response["Content-Type"] == "application/xml"

        root = ET.fromstring(  # ruff:ignore[suspicious-xml-element-tree-usage]
            response.content,
        )
        ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
        return [el.text for el in root.findall(".//s:loc", ns) if el.text]

    def test_sitemap_contains_campaign_game_and_category_links(self) -> None:
        """Detail pages for every non-testing campaign and category are listed."""
        game = self._make_campaign(9401)
        category = self._make_campaign(
            9402,
            category_type="ETC",
            category_id="sci_tech",
        )

        locs = self._get_locs()

        assert any(
            page.endswith(
                reverse("chzzk:campaign_detail", args=[game.campaign_no]),
            )
            for page in locs
        )
        assert any(
            page.endswith(
                reverse("chzzk:campaign_detail", args=[category.campaign_no]),
            )
            for page in locs
        )
        assert any(
            page.endswith(
                reverse("chzzk:game_detail", args=[game.category_id]),
            )
            for page in locs
        )
        assert any(
            page.endswith(
                reverse(
                    "chzzk:category_detail",
                    args=[category.category_type, category.category_id],
                ),
            )
            for page in locs
        )

    def test_sitemap_excludes_testing_campaigns(self) -> None:
        """Campaigns in the TESTING state are not advertised to crawlers."""
        hidden = self._make_campaign(9501, state="TESTING")

        locs = self._get_locs()

        hidden_path: str = reverse(
            "chzzk:campaign_detail",
            args=[hidden.campaign_no],
        )
        assert not any(page.endswith(hidden_path) for page in locs)
