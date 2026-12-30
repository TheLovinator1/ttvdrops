"""Tests for the import_twitch_drops_api management command."""

from __future__ import annotations

import json
import subprocess  # ruff:ignore[suspicious-subprocess-import]
from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING
from typing import LiteralString
from typing import Self
from unittest.mock import MagicMock
from unittest.mock import patch

import httpx
import pytest
from django.core.management.base import CommandError
from django.test import TestCase

from twitch.management.commands.import_twitch_drops_api import Command
from twitch.models import Channel
from twitch.models import ChatBadge
from twitch.models import ChatBadgeSet
from twitch.models import DropBenefit
from twitch.models import DropBenefitEdge
from twitch.models import DropCampaign
from twitch.models import DropCampaignAllowedChannel
from twitch.models import Game
from twitch.models import Organization
from twitch.models import Reward
from twitch.models import RewardCampaign
from twitch.models import RewardCampaignGroup
from twitch.models import TimeBasedDrop
from twitch.schemas import SunkwiBotDropCampaignACLSchema

if TYPE_CHECKING:
    from types import TracebackType

# ---------------------------------------------------------------------------
# Sample data matching the SunkwiBOT/twitch-drops-api JSON formats
# ---------------------------------------------------------------------------

SAMPLE_DROPS_JSON: list[dict] = [
    {
        "endAt": "2026-06-21T10:59:00Z",
        "gameBoxArtURL": "https://static-cdn.jtvnw.net/ttv-boxart/515025_IGDB-285x380.jpg",
        "gameDisplayName": "Overwatch 2",
        "gameId": "515025",
        "rewards": [
            {
                "id": "reward-campaign-1",
                "self": None,
                "allow": {
                    "channels": [
                        {
                            "id": "123456789",
                            "displayName": "SomeStreamer",
                            "name": "somestreamer",
                        },
                    ],
                    "isEnabled": True,
                },
                "accountLinkURL": "https://www.twitch.tv/drops/campaigns",
                "description": "Earn Overwatch 2 drops by watching!",
                "detailsURL": "https://www.twitch.tv/drops/campaigns/reward-campaign-1",
                "endAt": "2026-06-21T10:59:00Z",
                "eventBasedDrops": [],
                "game": {
                    "id": "515025",
                    "slug": "overwatch-2",
                    "displayName": "Overwatch 2",
                },
                "imageURL": "https://example.com/campaign.png",
                "name": "Overwatch 2 x Twitch Drops",
                "owner": {
                    "id": "org-blizzard",
                    "name": "Blizzard Entertainment",
                },
                "startAt": "2026-06-12T15:00:00Z",
                "status": "ACTIVE",
                "timeBasedDrops": [
                    {
                        "id": "time-drop-1",
                        "requiredSubs": 0,
                        "benefitEdges": [
                            {
                                "benefit": {
                                    "id": "benefit-1",
                                    "createdAt": "2026-06-10T12:00:00Z",
                                    "entitlementLimit": 1,
                                    "game": {
                                        "id": "515025",
                                        "name": "Overwatch 2",
                                    },
                                    "imageAssetURL": "https://example.com/reward.png",
                                    "isIosAvailable": True,
                                    "name": "Ana's Cybermedic Skin",
                                    "ownerOrganization": {
                                        "id": "org-blizzard",
                                        "name": "Blizzard Entertainment",
                                    },
                                    "distributionType": "MANUAL",
                                },
                                "entitlementLimit": 1,
                            },
                        ],
                        "endAt": "2026-06-21T10:59:00Z",
                        "name": "Watch 2 hours",
                        "preconditionDrops": None,
                        "requiredMinutesWatched": 120,
                        "startAt": "2026-06-12T15:00:00Z",
                    },
                ],
            },
        ],
        "startAt": "2026-06-12T15:00:00Z",
    },
]

SAMPLE_REWARDS_JSON: list[dict] = [
    {
        "aboutURL": "https://example.com/redeem",
        "brand": "Mojang",
        "endsAt": "2026-06-15T05:59:59.999Z",
        "externalURL": "https://example.com/redeem",
        "game": {
            "displayName": "Minecraft",
            "id": "27471",
            "slug": "minecraft",
        },
        "id": "reward-campaign-2",
        "image": {
            "image1xURL": "https://example.com/reward-campaign.png",
        },
        "instructions": "",
        "isSitewide": False,
        "name": "Tubbo's WatchTime",
        "rewards": [
            {
                "id": "reward-1",
                "name": "Test Cape",
                "bannerImage": {
                    "image1xURL": "https://example.com/banner.png",
                },
                "thumbnailImage": {
                    "image1xURL": "https://example.com/thumbnail.png",
                },
                "earnableUntil": "2026-06-15T05:59:59.999Z",
                "redemptionInstructions": "Redeem on the Mojang website.",
                "redemptionURL": "https://example.com/redeem/cape",
            },
        ],
        "rewardValueURLParam": "",
        "startsAt": "2026-05-31T16:00:00Z",
        "status": "UNKNOWN",
        "summary": "Watch 5 minutes of Minecraft gameplay!",
        "unlockRequirements": {
            "minuteWatchedGoal": 5,
            "subsGoal": 0,
        },
    },
]


def mock_httpx_get(data: list[dict]) -> MagicMock:
    """Return a mock httpx.Response that returns the given JSON data.

    Args:
        data: The JSON data to return from response.json().

    Returns:
        A MagicMock configured as an httpx response.
    """
    mock_response = MagicMock()
    mock_response.json.return_value = data
    mock_response.raise_for_status.return_value = None
    return mock_response


class MockResponse:
    """Minimal mock for httpx.Response used as a context-manager return."""

    def __init__(self, json_data: list[dict] | dict) -> None:
        """Initialise with JSON data to return from .json().

        Args:
            json_data: The data to return.
        """
        self._json_data = json_data

    def json(self) -> list[dict] | dict:
        """Return the mocked JSON data.

        Returns:
            The JSON data.
        """
        return self._json_data

    def raise_for_status(self) -> None:
        """No-op for mock."""


class MockHttpxClient:
    """Mock for httpx.Client that returns canned data from its get() method."""

    def __init__(
        self,
        drops_data: list[dict] | dict,
        rewards_data: list[dict] | dict,
        badges_data: list[dict] | dict | None = None,
    ) -> None:
        """Initialise with data for each endpoint.

        Args:
            drops_data: Data to return for the drops URL.
            rewards_data: Data to return for the rewards URL.
            badges_data: Data to return for the badges URL.
        """
        self.drops_data = drops_data
        self.rewards_data = rewards_data
        self.badges_data = badges_data

    def get(self, url: str) -> MockResponse:
        """Return canned data based on the URL.

        Args:
            url: The request URL.

        Returns:
            A MockResponse with the appropriate data.

        Raises:
            ValueError: If the URL is not recognised.
        """
        if "drops.json" in url:
            return MockResponse(self.drops_data)
        if "rewards.json" in url:
            return MockResponse(self.rewards_data)
        if "badges.json" in url:
            return MockResponse(
                self.badges_data if self.badges_data is not None else [],
            )
        msg = f"Unexpected URL: {url}"
        raise ValueError(msg)

    def __enter__(self) -> Self:
        """Support context manager usage.

        Returns:
            self.
        """
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc_value: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        """No-op for context manager."""


@pytest.mark.no_zeal
class ImportTwitchDropsApiTests(TestCase):
    """Tests for the import_twitch_drops_api management command."""

    drops_url = (
        "https://raw.githubusercontent.com/SunkwiBOT/twitch-drops-api/main/drops.json"
    )
    rewards_url = (
        "https://raw.githubusercontent.com/SunkwiBOT/twitch-drops-api/main/rewards.json"
    )

    def setUp(self) -> None:
        """Set up the command instance for each test."""
        self.command = Command()
        self.command._org_cache = {}
        self.command._game_cache = {}
        self.command._channel_cache = {}
        self.command._benefit_cache = {}

    # ------------------------------------------------------------------
    # drops.json import tests
    # ------------------------------------------------------------------

    @patch("httpx.Client")
    def test_import_drops_creates_campaign(self, mock_client: MagicMock) -> None:
        """Verify a basic drops.json import creates a DropCampaign with correct data."""
        mock_client.return_value = MockHttpxClient(
            drops_data=SAMPLE_DROPS_JSON,
            rewards_data=[],
        )

        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=True,
            rewards_only=False,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )

        # Game
        game = Game.objects.get(twitch_id="515025")
        assert game.display_name == "Overwatch 2"

        # Organization
        org = Organization.objects.get(twitch_id="org-blizzard")
        assert org.name == "Blizzard Entertainment"

        # DropCampaign
        campaign = DropCampaign.objects.get(twitch_id="reward-campaign-1")
        assert campaign.name == "Overwatch 2 x Twitch Drops"
        assert campaign.data_source == "SunkwiBOT/twitch-drops-api"
        assert campaign.operation_names == ["SunkwiBOT/twitch-drops-api"]
        assert campaign.is_fully_imported is True

        # TimeBasedDrop
        tbd = TimeBasedDrop.objects.get(twitch_id="time-drop-1")
        assert tbd.name == "Watch 2 hours"
        assert tbd.required_minutes_watched == 120

        # DropBenefit
        benefit = DropBenefit.objects.get(twitch_id="benefit-1")
        assert benefit.name == "Ana's Cybermedic Skin"
        assert benefit.distribution_type == "MANUAL"

        # DropBenefitEdge
        edge = DropBenefitEdge.objects.get(drop=tbd, benefit=benefit)
        assert edge.entitlement_limit == 1

    @patch("httpx.Client")
    def test_import_drops_appends_operation_names(self, mock_client: MagicMock) -> None:
        """Repeated imports should accumulate operation/source names."""
        mock_client.return_value = MockHttpxClient(
            drops_data=SAMPLE_DROPS_JSON,
            rewards_data=[],
        )

        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=True,
            rewards_only=False,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )
        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=True,
            rewards_only=False,
            source="CustomSource",
            verbose=False,
            crash_on_error=True,
        )

        campaign = DropCampaign.objects.get(twitch_id="reward-campaign-1")
        assert campaign.operation_names == [
            "SunkwiBOT/twitch-drops-api",
            "CustomSource",
        ]

    @patch("httpx.Client")
    def test_import_drops_new_wrapped_format(self, mock_client: MagicMock) -> None:
        """Verify the newer {"games": [...]} drops.json format is imported."""
        mock_client.return_value = MockHttpxClient(
            drops_data={"games": SAMPLE_DROPS_JSON},
            rewards_data=[],
        )

        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=True,
            rewards_only=False,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )

        campaign = DropCampaign.objects.get(twitch_id="reward-campaign-1")
        assert campaign.name == "Overwatch 2 x Twitch Drops"
        assert Game.objects.filter(twitch_id="515025").exists()

    @patch("httpx.Client")
    def test_import_rewards_new_wrapped_format(self, mock_client: MagicMock) -> None:
        """Verify the newer {"campaigns": [...]} rewards.json format is imported."""
        Game.objects.create(
            twitch_id="27471",
            display_name="Minecraft",
            name="Minecraft",
        )
        mock_client.return_value = MockHttpxClient(
            drops_data=[],
            rewards_data={"campaigns": SAMPLE_REWARDS_JSON},
        )

        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=False,
            rewards_only=True,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )

        campaign = RewardCampaign.objects.get(twitch_id="reward-campaign-2")
        assert campaign.name == "Tubbo's WatchTime"

    @patch("httpx.Client")
    def test_import_drops_idempotent(self, mock_client: MagicMock) -> None:
        """Verify running the import twice doesn't create duplicates."""
        mock_client.return_value = MockHttpxClient(
            drops_data=SAMPLE_DROPS_JSON,
            rewards_data=[],
        )

        # First run
        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=True,
            rewards_only=False,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )

        # Second run
        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=True,
            rewards_only=False,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )

        assert DropCampaign.objects.count() == 1
        assert Game.objects.count() == 1
        assert Organization.objects.count() == 1
        assert TimeBasedDrop.objects.count() == 1
        assert DropBenefit.objects.count() == 1
        assert DropBenefitEdge.objects.count() == 1

    @patch("httpx.Client")
    def test_import_drops_sets_data_source(self, mock_client: MagicMock) -> None:
        """Verify the --source argument is stored on the DropCampaign."""
        mock_client.return_value = MockHttpxClient(
            drops_data=SAMPLE_DROPS_JSON,
            rewards_data=[],
        )

        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=True,
            rewards_only=False,
            source="CustomSource",
            verbose=False,
            crash_on_error=True,
        )

        campaign = DropCampaign.objects.get(twitch_id="reward-campaign-1")
        assert campaign.data_source == "CustomSource"

    @patch("httpx.Client")
    def test_empty_descriptive_fields_do_not_clear_existing_campaign(
        self,
        mock_client: MagicMock,
    ) -> None:
        """An empty SunkwiBOT snapshot must not erase a richer campaign."""
        game = Game.objects.create(
            twitch_id="515025",
            display_name="Overwatch 2",
            name="Overwatch 2",
        )
        campaign = DropCampaign.objects.create(
            twitch_id="reward-campaign-1",
            name="Overwatch 2 x Twitch Drops",
            description="Full description",
            details_url="https://example.com/details",
            account_link_url="https://example.com/link",
            image_url="https://example.com/image.png",
            api_status="ACTIVE",
            event_based_drops=[{"id": "event-drop-1"}],
            game=game,
            data_source="TwitchDropsMiner",
        )

        partial_data = json.loads(json.dumps(SAMPLE_DROPS_JSON))
        partial_reward = partial_data[0]["rewards"][0]
        partial_reward["description"] = ""
        partial_reward["detailsURL"] = ""
        partial_reward["accountLinkURL"] = ""
        partial_reward["imageURL"] = ""
        partial_reward["status"] = ""
        partial_reward["eventBasedDrops"] = []

        mock_client.return_value = MockHttpxClient(
            drops_data=partial_data,
            rewards_data=[],
        )
        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=True,
            rewards_only=False,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
            update_existing=True,
        )

        campaign.refresh_from_db()
        assert campaign.description == "Full description"
        assert campaign.details_url == "https://example.com/details"
        assert campaign.account_link_url == "https://example.com/link"
        assert campaign.image_url == "https://example.com/image.png"
        assert campaign.api_status == "ACTIVE"
        assert campaign.event_based_drops == [{"id": "event-drop-1"}]

    def test_cached_game_box_art_is_normalized(self) -> None:
        """Cached games must not be updated with thumbnail box art URLs."""
        game = Game.objects.create(
            twitch_id="cached-game",
            display_name="Cached Game",
            name="Cached Game",
            box_art="https://static-cdn.jtvnw.net/ttv-boxart/123_IGDB.jpg",
        )
        command = Command()
        command._game_cache = {"cached-game": game}

        command._get_or_create_game(
            twitch_id="cached-game",
            display_name="Cached Game",
            box_art_url="https://static-cdn.jtvnw.net/ttv-boxart/123_IGDB-120x160.jpg",
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
        )

        game.refresh_from_db()
        assert game.box_art == "https://static-cdn.jtvnw.net/ttv-boxart/123_IGDB.jpg"

    def test_empty_descriptive_fields_do_not_clear_related_records(self) -> None:
        """Empty SunkwiBOT values must not clear benefits or rewards either."""
        command = Command()

        benefit = DropBenefit.objects.create(
            twitch_id="partial-benefit",
            name="Partial Benefit",
            image_asset_url="https://example.com/benefit.png",
            distribution_type="BADGE",
        )
        command._save_benefit_if_changed(
            benefit,
            {"name": "", "image_asset_url": "", "distribution_type": ""},
        )
        benefit.refresh_from_db()
        assert benefit.name == "Partial Benefit"
        assert benefit.image_asset_url == "https://example.com/benefit.png"
        assert benefit.distribution_type == "BADGE"

        campaign = RewardCampaign.objects.create(
            twitch_id="partial-reward-campaign",
            name="Partial Reward Campaign",
            brand="Brand",
            summary="Full summary",
            instructions="Do the thing",
            external_url="https://example.com/redeem",
            about_url="https://example.com/about",
            image_url="https://example.com/image.png",
            status="ACTIVE",
        )
        command._save_reward_campaign_if_changed(
            campaign,
            {
                "name": "",
                "brand": "",
                "summary": "",
                "instructions": "",
                "external_url": "",
                "about_url": "",
                "image_url": "",
                "status": "",
                "game": None,
            },
        )
        campaign.refresh_from_db()
        assert campaign.name == "Partial Reward Campaign"
        assert campaign.brand == "Brand"
        assert campaign.summary == "Full summary"
        assert campaign.instructions == "Do the thing"
        assert campaign.external_url == "https://example.com/redeem"
        assert campaign.about_url == "https://example.com/about"
        assert campaign.image_url == "https://example.com/image.png"
        assert campaign.status == "ACTIVE"
        assert campaign.game is None

        reward = Reward.objects.create(
            twitch_id="partial-reward",
            name="Partial Reward",
            reward_campaign=campaign,
            banner_image_url="https://example.com/banner.png",
            thumbnail_image_url="https://example.com/thumbnail.png",
            redemption_instructions="Redeem it",
            redemption_url="https://example.com/redeem",
        )
        command._save_reward_if_changed(
            reward,
            {
                "name": "",
                "banner_image_url": "",
                "thumbnail_image_url": "",
                "redemption_instructions": "",
                "redemption_url": "",
            },
        )
        reward.refresh_from_db()
        assert reward.name == "Partial Reward"
        assert reward.banner_image_url == "https://example.com/banner.png"
        assert reward.thumbnail_image_url == "https://example.com/thumbnail.png"
        assert reward.redemption_instructions == "Redeem it"
        assert reward.redemption_url == "https://example.com/redeem"

    def test_duplicate_benefit_keeps_earliest_canonical_snapshot(self) -> None:
        """A later duplicate benefit snapshot must not rewind creation/iOS data."""
        command = Command()
        benefit = DropBenefit.objects.create(
            twitch_id="duplicate-benefit",
            name="Dragonfire Chest",
            created_at=datetime(2026, 8, 17, 11, 4, 14, 962000, tzinfo=UTC),
            is_ios_available=True,
        )

        command._save_benefit_if_changed(
            benefit,
            {
                "created_at": datetime(2026, 11, 29, 10, 0, tzinfo=UTC),
                "is_ios_available": False,
            },
        )
        benefit.refresh_from_db()
        assert benefit.created_at == datetime(
            2026,
            8,
            17,
            11,
            4,
            14,
            962000,
            tzinfo=UTC,
        )
        assert benefit.is_ios_available is True

        command._save_benefit_if_changed(
            benefit,
            {
                "created_at": datetime(2026, 8, 1, 9, 0, tzinfo=UTC),
                "is_ios_available": False,
            },
        )
        benefit.refresh_from_db()
        assert benefit.created_at == datetime(2026, 8, 1, 9, 0, tzinfo=UTC)
        assert benefit.is_ios_available is False

    # ------------------------------------------------------------------
    # rewards.json import tests
    # ------------------------------------------------------------------

    @patch("httpx.Client")
    def test_import_rewards_creates_reward_campaign(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Verify a basic rewards.json import creates a RewardCampaign."""
        # Create the game first since rewards.json references existing games
        Game.objects.create(
            twitch_id="27471",
            display_name="Minecraft",
            name="Minecraft",
        )

        mock_client.return_value = MockHttpxClient(
            drops_data=[],
            rewards_data=SAMPLE_REWARDS_JSON,
        )

        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=False,
            rewards_only=True,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )

        reward = RewardCampaign.objects.get(twitch_id="reward-campaign-2")
        assert reward.name == "Tubbo's WatchTime"
        assert reward.brand == "Mojang"
        assert reward.data_source == "SunkwiBOT/twitch-drops-api"
        assert reward.is_sitewide is False
        assert reward.game is not None
        assert reward.game.twitch_id == "27471"

        # Individual rewards inside the campaign are imported too
        individual = Reward.objects.get(twitch_id="reward-1")
        assert individual.reward_campaign == reward
        assert individual.name == "Test Cape"
        assert individual.banner_image_url == "https://example.com/banner.png"
        assert individual.thumbnail_image_url == "https://example.com/thumbnail.png"
        assert individual.earnable_until is not None
        assert individual.redemption_instructions == "Redeem on the Mojang website."
        assert individual.redemption_url == "https://example.com/redeem/cape"

    @patch("httpx.Client")
    def test_import_rewards_sets_data_source(self, mock_client: MagicMock) -> None:
        """Verify the --source argument is stored on the RewardCampaign."""
        mock_client.return_value = MockHttpxClient(
            drops_data=[],
            rewards_data=SAMPLE_REWARDS_JSON,
        )

        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=False,
            rewards_only=True,
            source="CustomSource",
            verbose=False,
            crash_on_error=True,
        )

        reward = RewardCampaign.objects.get(twitch_id="reward-campaign-2")
        assert reward.data_source == "CustomSource"

    @patch("httpx.Client")
    def test_import_rewards_idempotent(self, mock_client: MagicMock) -> None:
        """Verify running the rewards import twice doesn't create duplicates."""
        Game.objects.create(
            twitch_id="27471",
            display_name="Minecraft",
            name="Minecraft",
        )

        mock_client.return_value = MockHttpxClient(
            drops_data=[],
            rewards_data=SAMPLE_REWARDS_JSON,
        )

        # First run
        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=False,
            rewards_only=True,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )

        # Second run
        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=False,
            rewards_only=True,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )

        assert RewardCampaign.objects.count() == 1
        assert Reward.objects.count() == 1

    def test_import_rewards_skips_existing_campaign_but_backfills_rewards(
        self,
    ) -> None:
        """Verify re-importing with the default skip mode still syncs rewards."""
        Game.objects.create(
            twitch_id="27471",
            display_name="Minecraft",
            name="Minecraft",
        )

        campaign = RewardCampaign.objects.create(
            twitch_id="reward-campaign-2",
            name="Tubbo's WatchTime",
            brand="Mojang",
            status="UNKNOWN",
        )

        mock_client = MagicMock()
        mock_client.return_value = MockHttpxClient(
            drops_data=[],
            rewards_data=SAMPLE_REWARDS_JSON,
        )
        with patch("httpx.Client", mock_client):
            self.command.handle(
                drops_url=self.drops_url,
                rewards_url=self.rewards_url,
                drops_only=False,
                rewards_only=True,
                source="SunkwiBOT/twitch-drops-api",
                verbose=False,
                crash_on_error=True,
            )

        # Campaign itself was skipped (name untouched), but rewards were added.
        campaign.refresh_from_db()
        assert campaign.name == "Tubbo's WatchTime"
        assert Reward.objects.count() == 1
        individual = Reward.objects.get(twitch_id="reward-1")
        assert individual.reward_campaign == campaign

    @patch("httpx.Client")
    def test_import_rewards_update_existing_syncs_rewards(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Verify --update-existing updates changed rewards and drops stale ones."""
        Game.objects.create(
            twitch_id="27471",
            display_name="Minecraft",
            name="Minecraft",
        )

        # First import with the current payload
        mock_client.return_value = MockHttpxClient(
            drops_data=[],
            rewards_data=SAMPLE_REWARDS_JSON,
        )
        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=False,
            rewards_only=True,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )
        assert Reward.objects.count() == 1

        # Payload now renames the reward and drops it in favour of a new one
        updated_data = json.loads(json.dumps(SAMPLE_REWARDS_JSON))
        updated_data[0]["rewards"] = [
            {
                "id": "reward-2",
                "name": "New Cape",
                "bannerImage": None,
                "thumbnailImage": None,
                "earnableUntil": "2026-06-20T05:59:59.999Z",
                "redemptionInstructions": "",
                "redemptionURL": "https://example.com/redeem/new-cape",
            },
        ]
        mock_client.return_value = MockHttpxClient(
            drops_data=[],
            rewards_data=updated_data,
        )
        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=False,
            rewards_only=True,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
            update_existing=True,
        )

        # Stale reward removed, new reward imported.
        assert Reward.objects.count() == 1
        assert not Reward.objects.filter(twitch_id="reward-1").exists()
        individual = Reward.objects.get(twitch_id="reward-2")
        assert individual.name == "New Cape"

    # ------------------------------------------------------------------
    # Combined import tests
    # ------------------------------------------------------------------

    @patch("httpx.Client")
    def test_import_both(self, mock_client: MagicMock) -> None:
        """Verify importing both drops.json and rewards.json works together."""
        Game.objects.create(
            twitch_id="27471",
            display_name="Minecraft",
            name="Minecraft",
        )

        mock_client.return_value = MockHttpxClient(
            drops_data=SAMPLE_DROPS_JSON,
            rewards_data=SAMPLE_REWARDS_JSON,
        )

        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=False,
            rewards_only=False,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )

        assert DropCampaign.objects.count() == 1
        assert RewardCampaign.objects.count() == 1
        assert Game.objects.count() == 2  # 515025 + 27471

    # ------------------------------------------------------------------
    # Error handling tests
    # ------------------------------------------------------------------

    @patch("httpx.Client")
    def test_handles_invalid_json(self, mock_client: MagicMock) -> None:
        """Verify the command handles a non-list response gracefully."""
        mock_response = MagicMock()
        mock_response.json.return_value = {"not": "a list"}
        mock_response.raise_for_status.return_value = None
        mock_client.return_value.__enter__.return_value.get.return_value = mock_response

        # The error is caught internally and logged; no data should be imported
        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=True,
            rewards_only=False,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=False,
        )

        assert DropCampaign.objects.count() == 0

    @patch("httpx.Client")
    def test_handles_http_error(self, mock_client: MagicMock) -> None:
        """Verify the command handles HTTP errors gracefully."""
        mock_response = MagicMock()
        mock_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "404 Not Found",
            request=MagicMock(),
            response=MagicMock(),
        )
        mock_client.return_value.__enter__.return_value.get.return_value = mock_response

        # Should not crash when crash_on_error is False
        self.command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=False,
            rewards_only=False,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=False,
        )

        # No data should have been imported
        assert DropCampaign.objects.count() == 0
        assert RewardCampaign.objects.count() == 0


# ---------------------------------------------------------------------------
# _extract_json_items tests
# ---------------------------------------------------------------------------


class ExtractJsonItemsTests(TestCase):
    """Tests for Command._extract_json_items."""

    def test_accepts_old_list_format(self) -> None:
        """Old files are bare arrays."""
        items = [{"id": "1"}]
        assert Command._extract_json_items(items, source="drops.json") == items

    def test_accepts_new_drops_format(self) -> None:
        """New drops.json wraps items under "games"."""
        items = [{"gameId": "1"}]
        data = {"games": items, "refreshedAt": "2026-11-18T22:16:01.397Z"}
        assert Command._extract_json_items(data, source="drops.json") == items

    def test_accepts_new_rewards_format(self) -> None:
        """New rewards.json wraps items under "campaigns"."""
        items = [{"id": "reward-1"}]
        data = {"campaigns": items, "refreshedAt": "2026-11-18T14:28:03.716Z"}
        assert Command._extract_json_items(data, source="rewards.json") == items

    def test_rejects_unknown_object(self) -> None:
        """An object without a known item array is rejected."""
        with pytest.raises(TypeError, match="Expected a JSON array"):
            Command._extract_json_items(
                {"not": "an item array"},
                source="drops.json",
            )


# ---------------------------------------------------------------------------
# _strip_typename tests
# ---------------------------------------------------------------------------


class StripTypenameTests(TestCase):
    """Tests for Command._strip_typename."""

    def test_removes_typename_from_dict(self) -> None:
        """Verify __typename is removed from a flat dict."""
        result = Command._strip_typename({
            "id": "123",
            "__typename": "DropCampaign",
            "name": "Test",
        })
        assert result == {"id": "123", "name": "Test"}

    def test_removes_typename_nested(self) -> None:
        """Verify __typename is removed from nested dicts."""
        result = Command._strip_typename({
            "game": {
                "id": "g1",
                "__typename": "Game",
            },
            "__typename": "DropCampaign",
        })
        assert result == {"game": {"id": "g1"}}

    def test_removes_typename_in_lists(self) -> None:
        """Verify __typename is removed from items inside lists."""
        result = Command._strip_typename({
            "rewards": [
                {"id": "r1", "__typename": "Reward"},
                {"id": "r2", "__typename": "Reward"},
            ],
        })
        assert result == {"rewards": [{"id": "r1"}, {"id": "r2"}]}

    def test_handles_scalars(self) -> None:
        """Verify scalars and None pass through unchanged."""
        assert Command._strip_typename("hello") == "hello"
        assert Command._strip_typename(42) == 42
        assert Command._strip_typename(None) is None
        assert Command._strip_typename([1, 2, 3]) == [1, 2, 3]

    def test_removes_typename_deeply_nested(self) -> None:
        """Verify deeply nested __typename is removed."""
        data = {
            "data": {
                "user": {
                    "id": "u1",
                    "__typename": "User",
                    "campaigns": [
                        {
                            "id": "c1",
                            "__typename": "DropCampaign",
                            "game": {
                                "id": "g1",
                                "__typename": "Game",
                            },
                        },
                    ],
                },
            },
            "__typename": "Response",
        }
        result = Command._strip_typename(data)
        # Should have no __typename anywhere
        raw = str(result)
        assert "__typename" not in raw


# ---------------------------------------------------------------------------
# Channel display name tests
# ---------------------------------------------------------------------------


class ChannelDisplayNameTests(TestCase):
    """Display names must not degrade to lowercase logins."""

    def _campaign(self) -> DropCampaign:
        game: Game = Game.objects.create(
            twitch_id="display-name-game",
            display_name="Display Name Game",
        )
        return DropCampaign.objects.create(
            twitch_id="display-name-campaign",
            name="Display Name Campaign",
            game=game,
        )

    def test_lowercase_login_does_not_replace_capitalized_display_name(self) -> None:
        """A missing displayName fallback must not overwrite capitalization."""
        channel: Channel = Channel.objects.create(
            twitch_id="volcatwitch",
            name="volcatwitch",
            display_name="VolcaTwitch",
        )
        allow_schema: SunkwiBotDropCampaignACLSchema = (
            SunkwiBotDropCampaignACLSchema.model_validate({
                "isEnabled": True,
                "channels": [{"id": "volcatwitch", "name": "volcatwitch"}],
            })
        )

        Command()._process_allow_channels(
            allow_schema=allow_schema,
            campaign_obj=self._campaign(),
            verbose=False,
        )

        channel.refresh_from_db()
        assert channel.display_name == "VolcaTwitch"

    def test_existing_name_list_remains_authoritative(self) -> None:
        """Historical imports must not move the primary name backwards."""
        channel: Channel = Channel.objects.create(
            twitch_id="q8_outlawz",
            name="q8_outlawz",
            display_name="Legacy Name",
            display_names=["Q8_OuTLaWz", "اوتلوز"],
        )
        allow_schema: SunkwiBotDropCampaignACLSchema = (
            SunkwiBotDropCampaignACLSchema.model_validate({
                "isEnabled": True,
                "channels": [{"id": "q8_outlawz", "name": "q8_outlawz"}],
            })
        )

        Command()._process_allow_channels(
            allow_schema=allow_schema,
            campaign_obj=self._campaign(),
            verbose=False,
        )

        channel.refresh_from_db()
        assert channel.display_name == "Q8_OuTLaWz"
        assert channel.display_names == ["Q8_OuTLaWz", "اوتلوز"]

    def test_capitalized_display_name_replaces_lowercase_fallback(self) -> None:
        """An explicit capitalized displayName should upgrade a lowercase row."""
        channel: Channel = Channel.objects.create(
            twitch_id="twynetv",
            name="twynetv",
            display_name="twynetv",
        )
        allow_schema: SunkwiBotDropCampaignACLSchema = (
            SunkwiBotDropCampaignACLSchema.model_validate({
                "isEnabled": True,
                "channels": [
                    {
                        "id": "twynetv",
                        "name": "twynetv",
                        "displayName": "TwyneTV",
                    },
                ],
            })
        )

        Command()._process_allow_channels(
            allow_schema=allow_schema,
            campaign_obj=self._campaign(),
            verbose=False,
        )

        channel.refresh_from_db()
        assert channel.display_name == "TwyneTV"

    def test_non_latin_display_name_is_not_replaced_by_login(self) -> None:
        """Uncased scripts like CJK and Korean must survive login fallbacks."""
        channel: Channel = Channel.objects.create(
            twitch_id="zousenpai",
            name="zousenpai",
            display_name="象先輩",
        )
        allow_schema: SunkwiBotDropCampaignACLSchema = (
            SunkwiBotDropCampaignACLSchema.model_validate({
                "isEnabled": True,
                "channels": [{"id": "zousenpai", "name": "zousenpai"}],
            })
        )

        Command()._process_allow_channels(
            allow_schema=allow_schema,
            campaign_obj=self._campaign(),
            verbose=False,
        )

        channel.refresh_from_db()
        assert channel.display_name == "象先輩"
        assert channel.display_names == ["象先輩", "zousenpai"]


# ---------------------------------------------------------------------------
# Historical import tests
# ---------------------------------------------------------------------------


@pytest.mark.no_zeal
class AllowChannelAdditiveTests(TestCase):
    """SunkwiBOT channel imports must never remove existing channels."""

    def _campaign(self) -> DropCampaign:
        game: Game = Game.objects.create(
            twitch_id="additive-game",
            display_name="Additive Game",
        )
        return DropCampaign.objects.create(
            twitch_id="additive-campaign",
            name="Additive Campaign",
            game=game,
        )

    def test_missing_channel_is_not_removed(self) -> None:
        """A SunkwiBOT response that omits a channel must leave it in place."""
        campaign: DropCampaign = self._campaign()
        dakillzor: Channel = Channel.objects.create(
            twitch_id="dakillzor",
            name="dakillzor",
            display_name="Dakillzor",
        )
        campaign.allow_channels.add(dakillzor)
        assert not DropCampaignAllowedChannel.pgh_event_model.objects.filter(
            pgh_label="channel_removed",
        ).exists()

        allow_schema: SunkwiBotDropCampaignACLSchema = (
            SunkwiBotDropCampaignACLSchema.model_validate({
                "isEnabled": True,
                "channels": [{"id": "someoneelse", "name": "someoneelse"}],
            })
        )
        Command()._process_allow_channels(
            allow_schema=allow_schema,
            campaign_obj=campaign,
            verbose=False,
        )

        assert campaign.allow_channels.filter(pk=dakillzor.pk).exists()
        assert campaign.allow_channels.count() == 2
        assert not DropCampaignAllowedChannel.pgh_event_model.objects.filter(
            pgh_label="channel_removed",
        ).exists()

    def test_empty_channel_list_does_not_clear(self) -> None:
        """An empty SunkwiBOT channel list must not clear the campaign ACL."""
        campaign: DropCampaign = self._campaign()
        channel: Channel = Channel.objects.create(
            twitch_id="kept-channel",
            name="kept_channel",
            display_name="KeptChannel",
        )
        campaign.allow_channels.add(channel)

        allow_schema: SunkwiBotDropCampaignACLSchema = (
            SunkwiBotDropCampaignACLSchema.model_validate({
                "isEnabled": True,
                "channels": [],
            })
        )
        Command()._process_allow_channels(
            allow_schema=allow_schema,
            campaign_obj=campaign,
            verbose=False,
        )

        assert campaign.allow_channels.filter(pk=channel.pk).exists()
        assert not DropCampaignAllowedChannel.pgh_event_model.objects.filter(
            pgh_label="channel_removed",
        ).exists()


@pytest.mark.no_zeal
class HistoricalImportTests(TestCase):
    """Tests for the --historical mode of import_twitch_drops_api."""

    def _init_caches(self, command: Command) -> None:
        """Initialise instance caches needed by import helpers."""
        command._org_cache = {}
        command._game_cache = {}
        command._channel_cache = {}
        command._benefit_cache = {}

    def test_parse_and_import_drops_from_raw(self) -> None:
        """Verify _parse_and_import_drops works with pre-loaded data."""
        command = Command()
        self._init_caches(command)
        count = command._parse_and_import_drops(
            raw_data=SAMPLE_DROPS_JSON,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )
        assert count == 1
        assert DropCampaign.objects.count() == 1
        campaign = DropCampaign.objects.get(twitch_id="reward-campaign-1")
        assert campaign.data_source == "SunkwiBOT/twitch-drops-api"

    def test_parse_and_import_rewards_from_raw(self) -> None:
        """Verify _parse_and_import_rewards works with pre-loaded data."""
        Game.objects.create(twitch_id="27471", display_name="Minecraft")
        command = Command()
        self._init_caches(command)
        count = command._parse_and_import_rewards(
            raw_data=SAMPLE_REWARDS_JSON,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )
        assert count == 1
        assert RewardCampaign.objects.count() == 1
        reward = RewardCampaign.objects.get(twitch_id="reward-campaign-2")
        assert reward.data_source == "SunkwiBOT/twitch-drops-api"

    def test_parse_and_import_drops_handles_typename(self) -> None:
        """Verify _parse_and_import_drops strips __typename before validation."""
        raw = [
            {
                "endAt": "2026-06-21T10:59:00Z",
                "gameBoxArtURL": "https://example.com/art.png",
                "gameDisplayName": "Test Game",
                "gameId": "test-game-1",
                "rewards": [
                    {
                        "id": "hist-campaign-1",
                        "self": None,
                        "allow": {"isEnabled": True},
                        "accountLinkURL": "https://example.com",
                        "description": "Historical",
                        "detailsURL": "https://example.com",
                        "endAt": "2026-06-21T10:59:00Z",
                        "eventBasedDrops": [],
                        "game": {
                            "id": "test-game-1",
                            "slug": "test",
                            "displayName": "Test Game",
                        },
                        "imageURL": "",
                        "name": "Historical Campaign",
                        "owner": {"id": "org-1", "name": "Test Org"},
                        "startAt": "2026-06-12T15:00:00Z",
                        "status": "ACTIVE",
                        "timeBasedDrops": [],
                        "__typename": "DropCampaign",
                    },
                ],
                "startAt": "2026-06-12T15:00:00Z",
                "__typename": "DropGroup",
            },
        ]
        command = Command()
        self._init_caches(command)
        count = command._parse_and_import_drops(
            raw_data=raw,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )
        assert count == 1
        assert DropCampaign.objects.filter(twitch_id="hist-campaign-1").exists()

    def test_parse_and_import_drops_with_null_owner(self) -> None:
        """Verify drops with owner: null validate and import without an org."""
        raw = [
            {
                "endAt": "2026-06-21T10:59:00Z",
                "gameBoxArtURL": "https://example.com/art.png",
                "gameDisplayName": "No Owner Game",
                "gameId": "no-owner-game-1",
                "rewards": [
                    {
                        "id": "no-owner-campaign-1",
                        "self": None,
                        "allow": {"isEnabled": True},
                        "accountLinkURL": "https://example.com",
                        "description": "No owner",
                        "detailsURL": "https://example.com",
                        "endAt": "2026-06-21T10:59:00Z",
                        "eventBasedDrops": [],
                        "game": {
                            "id": "no-owner-game-1",
                            "slug": "no-owner",
                            "displayName": "No Owner Game",
                        },
                        "imageURL": "",
                        "name": "No Owner Campaign",
                        "owner": None,
                        "startAt": "2026-06-12T15:00:00Z",
                        "status": "ACTIVE",
                        "timeBasedDrops": [],
                        "__typename": "DropCampaign",
                    },
                ],
                "startAt": "2026-06-12T15:00:00Z",
                "__typename": "DropGroup",
            },
        ]
        command = Command()
        self._init_caches(command)
        count: int = command._parse_and_import_drops(
            raw_data=raw,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )
        assert count == 1
        campaign: DropCampaign = DropCampaign.objects.get(
            twitch_id="no-owner-campaign-1",
        )
        assert campaign.data_source == "SunkwiBOT/twitch-drops-api"
        game: Game = Game.objects.get(twitch_id="no-owner-game-1")
        assert not game.owners.exists()
        assert Organization.objects.count() == 0

    def test_parse_and_import_drops_with_null_game(self) -> None:
        """Verify drops with rewards[].game: null validate and import."""
        raw = [
            {
                "endAt": "2026-06-21T10:59:00Z",
                "gameBoxArtURL": "https://example.com/art.png",
                "gameDisplayName": "No Game Game",
                "gameId": "no-game-group-1",
                "rewards": [
                    {
                        "id": "no-game-campaign-1",
                        "self": None,
                        "allow": {"isEnabled": True},
                        "accountLinkURL": "https://example.com",
                        "description": "No game",
                        "detailsURL": "https://example.com",
                        "endAt": "2026-06-21T10:59:00Z",
                        "eventBasedDrops": [],
                        "game": None,
                        "imageURL": "",
                        "name": "No Game Campaign",
                        "owner": None,
                        "startAt": "2026-06-12T15:00:00Z",
                        "status": "ACTIVE",
                        "timeBasedDrops": [],
                        "__typename": "DropCampaign",
                    },
                ],
                "startAt": "2026-06-12T15:00:00Z",
                "__typename": "DropGroup",
            },
        ]
        command = Command()
        self._init_caches(command)
        count: int = command._parse_and_import_drops(
            raw_data=raw,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )
        assert count == 1
        campaign: DropCampaign = DropCampaign.objects.get(
            twitch_id="no-game-campaign-1",
        )
        assert campaign.data_source == "SunkwiBOT/twitch-drops-api"
        # Group-level game is still imported
        game: Game = Game.objects.get(twitch_id="no-game-group-1")
        assert game.display_name == "No Game Game"

    def test_historical_events_use_commit_timestamp(self) -> None:
        """Historical pghistory events must use the git commit time."""
        command = Command()
        self._init_caches(command)
        sha: LiteralString = "a" * 40
        commit_timestamp: int = 1700000000
        content: str = json.dumps(SAMPLE_DROPS_JSON)

        def fake_git(
            _git_dir: str,
            *args: str,
            check: bool = True,
        ) -> str:
            if args and args[0] == "log":
                return f"{sha} {commit_timestamp}\n"
            if args and args[0] == "show":
                return content
            return ""

        with patch.object(Command, "_git", side_effect=fake_git):
            command._import_historical_file(
                git_dir="repo",
                file_path="drops.json",
                source="SunkwiBOT/twitch-drops-api",
                verbose=False,
                crash_on_error=True,
                skip_latest=False,
                max_commits=0,
                skip_existing=False,
            )

        expected = datetime.fromtimestamp(commit_timestamp, tz=UTC)
        event = DropCampaign.pgh_event_model.objects.get(
            pgh_label="created",
            twitch_id="reward-campaign-1",
        )
        assert event.pgh_created_at == expected
        campaign = DropCampaign.objects.get(twitch_id="reward-campaign-1")
        assert campaign.last_seen_at == expected

    @patch.object(Command, "_process_historical")
    def test_historical_flag_calls_process_historical(
        self,
        mock_process: MagicMock,
    ) -> None:
        """Verify --historical calls _process_historical instead of fetching URLs."""
        mock_process.return_value = (5, 2, [])
        command = Command()
        command.handle(
            historical=True,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=False,
            drops_url="",
            rewards_url="",
            drops_only=False,
            rewards_only=False,
            no_skip_latest=False,
            max_commits=0,
            git_dir="",
        )
        mock_process.assert_called_once()

    def test_start_from_requires_historical(self) -> None:
        """Verify --start-from without --historical raises CommandError."""
        command = Command()
        with pytest.raises(CommandError):
            command.handle(
                historical=False,
                start_from="02dabf1",
                source="SunkwiBOT/twitch-drops-api",
                verbose=False,
                crash_on_error=False,
                drops_url="",
                rewards_url="",
                drops_only=False,
                rewards_only=False,
                no_skip_latest=False,
                max_commits=0,
                git_dir="",
            )

    @patch.object(Command, "_process_historical")
    def test_start_from_forwarded_to_process_historical(
        self,
        mock_process: MagicMock,
    ) -> None:
        """Verify --start-from is forwarded to _process_historical."""
        mock_process.return_value = (0, 0, [])
        command = Command()
        command.handle(
            historical=True,
            start_from="02dabf1",
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=False,
            drops_url="",
            rewards_url="",
            drops_only=False,
            rewards_only=False,
            no_skip_latest=False,
            max_commits=0,
            git_dir="",
        )
        mock_process.assert_called_once()
        assert mock_process.call_args.kwargs["start_from"] == "02dabf1"

    @patch.object(Command, "_process_historical")
    def test_only_flags_forwarded_to_process_historical(
        self,
        mock_process: MagicMock,
    ) -> None:
        """Verify --*-only flags are forwarded to _process_historical."""
        mock_process.return_value = (0, 0, 0, [])
        command = Command()
        command.handle(
            historical=True,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=False,
            drops_url="",
            rewards_url="",
            drops_only=False,
            rewards_only=False,
            badges_only=True,
            no_skip_latest=False,
            max_commits=0,
            git_dir="",
        )
        mock_process.assert_called_once()
        assert mock_process.call_args.kwargs["badges_only"] is True
        assert mock_process.call_args.kwargs["drops_only"] is False
        assert mock_process.call_args.kwargs["rewards_only"] is False

    def test_process_historical_badges_only_skips_other_files(self) -> None:
        """Verify _process_historical with badges_only only imports badges.json."""
        command = Command()
        with (
            patch.object(
                Command,
                "_import_historical_file",
                return_value=0,
            ) as mock_import_file,
        ):
            command._process_historical(
                source="test",
                verbose=False,
                crash_on_error=False,
                skip_latest=False,
                max_commits=0,
                git_dir="repo",
                badges_only=True,
            )
        assert [
            call.kwargs["file_path"] for call in mock_import_file.call_args_list
        ] == [
            "badges.json",
        ]

    def _fake_git_for_from_commit(self) -> MagicMock:
        """Return a mocked _git that resolves 02dabf1 to a full SHA."""
        full_sha: LiteralString = "02dabf1" + "c" * 33

        def fake_git(git_dir: str, *args: str, check: bool = True) -> str:
            if args and args[0] == "rev-parse":
                return f"{full_sha}\n"
            if args and args[0] == "show":
                return "1700000200\n"
            return ""

        return patch.object(Command, "_git", side_effect=fake_git)  # pyright: ignore[reportReturnType]

    def test_filter_from_commit_matches_sha(self) -> None:
        """Verify _filter_from_commit keeps commits at/after the given SHA."""
        command = Command()
        self._init_caches(command)
        lines: list[str] = [
            f"{'a' * 40} 1700000000",
            f"{'b' * 40} 1700000100",
            "02dabf1" + "c" * 33 + " 1700000200",
            f"{'d' * 40} 1700000300",
        ]
        with self._fake_git_for_from_commit():
            kept: list[str] = command._filter_from_commit(
                git_dir="repo",
                lines=lines,
                file_path="drops.json",
                start_from="02dabf1",
            )
        assert kept == lines[2:]

    def test_filter_from_commit_falls_back_to_timestamp(self) -> None:
        """Verify a commit not in a file's history still skips older commits."""
        command = Command()
        self._init_caches(command)
        lines: list[str] = [
            f"{'a' * 40} 1700000000",
            f"{'b' * 40} 1700000100",
            f"{'c' * 40} 1700000200",
            f"{'d' * 40} 1700000300",
        ]
        with self._fake_git_for_from_commit():
            kept = command._filter_from_commit(
                git_dir="repo",
                lines=lines,
                file_path="rewards.json",
                start_from="02dabf1",
            )
        # 02dabf1 never touched rewards.json; fall back to its commit time
        assert kept == lines[2:]

    def test_filter_from_commit_unknown_sha(self) -> None:
        """Verify an unresolvable SHA raises CommandError."""
        command = Command()
        self._init_caches(command)

        def fake_git(git_dir: str, *args: str, check: bool = True) -> str:
            raise subprocess.CalledProcessError(128, "git")

        with (
            patch.object(Command, "_git", side_effect=fake_git),
            pytest.raises(CommandError),
        ):
            command._filter_from_commit(
                git_dir="repo",
                lines=[f"{'a' * 40} 1700000000"],
                file_path="drops.json",
                start_from="deadbeef",
            )

    def test_import_historical_file_start_from(self) -> None:
        """Verify --start-from only imports commits at/after the given SHA."""
        command = Command()
        self._init_caches(command)
        sha_a: LiteralString = "a" * 40
        sha_b: LiteralString = "02dabf1" + "c" * 33
        sha_d: LiteralString = "d" * 40
        lines: list[str] = [
            f"{sha_a} 1700000000",
            f"{sha_b} 1700000200",
            f"{sha_d} 1700000300",
        ]
        contents: dict[str, str] = {
            sha_a: json.dumps([
                {"gameId": "g1", "gameDisplayName": "G1", "rewards": []},
            ]),
            sha_b: json.dumps([
                {"gameId": "g2", "gameDisplayName": "G2", "rewards": []},
            ]),
            sha_d: json.dumps([
                {"gameId": "g3", "gameDisplayName": "G3", "rewards": []},
            ]),
        }

        def fake_git(git_dir: str, *args: str, check: bool = True) -> str:
            if args and args[0] == "log":
                return "\n".join(lines) + "\n"
            if args and args[0] == "rev-parse":
                return f"{sha_b}\n"
            if args and args[0] == "show":
                return (
                    "1700000200\n"
                    if args[1] == "-s"
                    else contents[args[1].split(":")[0]]
                )
            return ""

        with (
            patch.object(Command, "_git", side_effect=fake_git),
            patch.object(
                Command,
                "_parse_and_import_drops",
                return_value=0,
            ) as mock_import,
        ):
            command._import_historical_file(
                git_dir="repo",
                file_path="drops.json",
                source="test",
                verbose=False,
                crash_on_error=False,
                skip_latest=False,
                max_commits=0,
                skip_existing=False,
                start_from="02dabf1",
            )

        labels = [call.kwargs["label"] for call in mock_import.call_args_list]
        assert labels == ["drops@02dabf1", "drops@ddddddd"]


@pytest.mark.no_zeal
class NewRewardsFormatTests(TestCase):
    """Tests for importing the newer flat rewards.json schema."""

    drops_url = (
        "https://raw.githubusercontent.com/SunkwiBOT/twitch-drops-api/main/drops.json"
    )
    rewards_url = (
        "https://raw.githubusercontent.com/SunkwiBOT/twitch-drops-api/main/rewards.json"
    )

    @patch("httpx.Client")
    def test_import_new_rewards_format(self, mock_client: MagicMock) -> None:
        """New camelCase Url fields and flat reward image URLs import correctly."""
        Game.objects.create(
            twitch_id="27471",
            display_name="Minecraft",
            name="Minecraft",
        )
        new_rewards = [
            {
                "aboutUrl": "https://example.com/redeem",
                "brand": "Mojang",
                "changedAt": "2026-12-01T17:00:01.454Z",
                "endAt": "2026-12-15T05:59:59.999Z",
                "externalUrl": "https://example.com/redeem",
                "firstSeenAt": "2026-12-01T17:00:01.454Z",
                "game": {"id": "27471", "name": "Minecraft", "slug": "minecraft"},
                "groups": [
                    {
                        "categories": [
                            {
                                "boxArtUrl": "https://static-cdn.jtvnw.net/ttv-boxart/27471-120x160.jpg",
                                "id": "27471",
                                "name": "Minecraft",
                                "slug": "minecraft",
                            },
                            {
                                "boxArtUrl": "https://static-cdn.jtvnw.net/ttv-boxart/999-120x160.jpg",
                                "id": "999",
                                "name": "New Category",
                                "slug": "new-category",
                            },
                        ],
                        "id": "group-1",
                        "requirement": {"requiredMinutes": 5, "requiredSubs": 0},
                        "rewardIds": ["reward-new-1"],
                    },
                ],
                "id": "reward-campaign-new",
                "imageUrl": "https://example.com/reward-campaign.png",
                "instructions": "",
                "isSitewide": False,
                "name": "Tubbo's WatchTime",
                "redemptionUrlParam": "",
                "requirement": {
                    "requiredEvents": None,
                    "requiredMinutes": 5,
                    "requiredSubs": 0,
                    "requiredTurboSubs": None,
                },
                "rewards": [
                    {
                        "bannerUrl": "https://example.com/banner.png",
                        "earnableUntil": "2026-12-15T05:59:59.999Z",
                        "id": "reward-new-1",
                        "name": "Test Cape",
                        "redemptionInstructions": "Redeem on the Mojang website.",
                        "redemptionUrl": "https://example.com/redeem/cape",
                        "thumbnailUrl": "https://example.com/thumbnail.png",
                    },
                ],
                "startAt": "2026-12-01T17:00:00.000Z",
                "status": "ACTIVE",
                "summary": "Watch 5 minutes of Minecraft gameplay!",
                "version": 1,
                "webUrl": "https://example.com/campaign",
            },
        ]
        mock_client.return_value = MockHttpxClient(
            drops_data=[],
            rewards_data={
                "campaigns": new_rewards,
                "refreshedAt": "2026-12-27T00:00:00Z",
            },
        )

        command = Command()
        command._org_cache = {}
        command._game_cache = {}
        command._channel_cache = {}
        command._benefit_cache = {}
        command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=False,
            rewards_only=True,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )

        campaign = RewardCampaign.objects.get(twitch_id="reward-campaign-new")
        assert campaign.name == "Tubbo's WatchTime"
        assert campaign.starts_at is not None
        assert campaign.ends_at is not None
        assert campaign.changed_at is not None
        assert campaign.first_seen_at is not None
        assert campaign.version == 1
        assert campaign.web_url == "https://example.com/campaign"
        assert campaign.unlock_required_minutes == 5
        assert campaign.unlock_required_subs == 0
        group = RewardCampaignGroup.objects.get(twitch_id="group-1")
        assert group.reward_campaign == campaign
        assert group.required_minutes == 5
        assert group.required_subs == 0
        assert set(
            group.categories.values_list("twitch_id", flat=True),
        ) == {"27471", "999"}
        assert list(
            group.rewards.values_list("twitch_id", flat=True),
        ) == ["reward-new-1"]
        assert campaign.image_url == "https://example.com/reward-campaign.png"
        assert campaign.game is not None
        assert campaign.game.twitch_id == "27471"
        assert campaign.game.slug == "minecraft"

        category_game = Game.objects.get(twitch_id="999")
        assert category_game.display_name == "New Category"
        assert category_game.slug == "new-category"
        assert (
            category_game.box_art == "https://static-cdn.jtvnw.net/ttv-boxart/999.jpg"
        )

        reward = Reward.objects.get(twitch_id="reward-new-1")
        assert reward.reward_campaign == campaign
        assert reward.banner_image_url == "https://example.com/banner.png"
        assert reward.thumbnail_image_url == "https://example.com/thumbnail.png"
        assert reward.redemption_url == "https://example.com/redeem/cape"
        assert reward.earnable_until is not None


@pytest.mark.no_zeal
class NewDropsFormatTests(TestCase):
    """Tests for importing the newer flat drops.json schema."""

    drops_url = (
        "https://raw.githubusercontent.com/SunkwiBOT/twitch-drops-api/main/drops.json"
    )
    rewards_url = (
        "https://raw.githubusercontent.com/SunkwiBOT/twitch-drops-api/main/rewards.json"
    )

    @patch("httpx.Client")
    def test_import_new_drops_format(  # ruff:ignore[too-many-statements]
        self,
        mock_client: MagicMock,
    ) -> None:
        """New flat campaigns with nested drops/benefits import correctly."""
        new_drops = [
            {
                "accountLinkUrl": "https://example.com/link",
                "channels": {
                    "allowed": [
                        {
                            "displayName": "SomeStreamer",
                            "id": "123456789",
                            "login": "somestreamer",
                        },
                    ],
                    "isRestricted": True,
                },
                "changedAt": "2026-12-13T20:00:02.026Z",
                "description": "Watch Minecraft streams to earn rewards.",
                "detailsUrl": "https://example.com/details",
                "drops": [
                    {
                        "endAt": "2026-12-27T19:59:59.999Z",
                        "eventTriggered": False,
                        "id": "drop-new-1",
                        "name": "Watch 30 Minutes",
                        "repeat": None,
                        "requiredMinutes": 30,
                        "requiredSubs": 0,
                        "requiresDropIds": ["prereq-drop-1"],
                        "rewards": [
                            {
                                "claimLimit": 1,
                                "distributionType": "DIRECT_ENTITLEMENT",
                                "game": {"id": "27471", "name": "Minecraft"},
                                "id": "benefit-new-1",
                                "imageUrl": "https://example.com/benefit.png",
                                "isIosAvailable": False,
                                "kind": "COSMETIC",
                                "name": "Test Cape",
                                "owner": {
                                    "id": "org-mojang",
                                    "name": "Mojang",
                                },
                            },
                        ],
                        "startAt": "2026-12-13T20:00:00.000Z",
                    },
                    {
                        "endAt": "2026-12-27T19:59:59.999Z",
                        "eventTriggered": False,
                        "id": "drop-new-2",
                        "name": "Gift a Sub",
                        "repeat": None,
                        "requiredMinutes": 0,
                        "requiredSubs": 1,
                        "requiresDropIds": [],
                        "rewards": [
                            {
                                "claimLimit": 1,
                                "game": {"id": "27471", "name": "Minecraft"},
                                "id": "benefit-new-2",
                                "imageUrl": "https://example.com/benefit2.png",
                                "isIosAvailable": True,
                                "kind": "BADGE",
                                "name": "Test Badge",
                                "owner": {
                                    "id": "org-mojang",
                                    "name": "Mojang",
                                },
                            },
                        ],
                        "startAt": "2026-12-13T20:00:00.000Z",
                    },
                ],
                "endAt": "2026-12-27T19:59:59.999Z",
                "firstSeenAt": "2026-12-13T12:04:02.378Z",
                "game": {
                    "boxArtUrl": "https://static-cdn.jtvnw.net/ttv-boxart/27471_IGDB-120x160.jpg",
                    "id": "27471",
                    "name": "Minecraft",
                    "slug": "minecraft",
                },
                "id": "campaign-new-1",
                "imageUrl": "https://example.com/campaign.png",
                "name": "Minecraft Drops",
                "owner": {"id": "org-mojang", "name": "Mojang"},
                "startAt": "2026-12-13T20:00:00.000Z",
                "status": "ACTIVE",
                "version": 2,
                "webUrl": "https://example.com/campaign",
            },
        ]

        mock_client.return_value = MockHttpxClient(
            drops_data={"campaigns": new_drops, "refreshedAt": "2026-12-27T00:00:00Z"},
            rewards_data=[],
        )

        command = Command()
        command._org_cache = {}
        command._game_cache = {}
        command._channel_cache = {}
        command._benefit_cache = {}
        command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=True,
            rewards_only=False,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )

        game = Game.objects.get(twitch_id="27471")
        assert game.display_name == "Minecraft"
        assert game.slug == "minecraft"
        assert game.box_art == "https://static-cdn.jtvnw.net/ttv-boxart/27471_IGDB.jpg"

        campaign = DropCampaign.objects.get(twitch_id="campaign-new-1")
        assert campaign.name == "Minecraft Drops"
        assert campaign.description == "Watch Minecraft streams to earn rewards."
        assert campaign.details_url == "https://example.com/details"
        assert campaign.account_link_url == "https://example.com/link"
        assert campaign.image_url == "https://example.com/campaign.png"
        assert campaign.api_status == "ACTIVE"
        assert campaign.changed_at is not None
        assert campaign.first_seen_at is not None
        assert campaign.version == 2
        assert campaign.web_url == "https://example.com/campaign"
        assert campaign.game == game
        assert campaign.owner is not None
        assert campaign.owner.twitch_id == "org-mojang"
        assert campaign.allow_is_enabled is True
        assert list(campaign.allow_channels.values_list("twitch_id", flat=True)) == [
            "123456789",
        ]
        channel = Channel.objects.get(twitch_id="123456789")
        assert channel.name == "somestreamer"

        drop = TimeBasedDrop.objects.get(twitch_id="drop-new-1")
        assert drop.campaign == campaign
        assert drop.name == "Watch 30 Minutes"
        assert drop.required_minutes_watched == 30
        assert drop.required_subs == 0
        assert drop.requires_drop_ids == ["prereq-drop-1"]
        assert drop.event_triggered is False

        sub_drop = TimeBasedDrop.objects.get(twitch_id="drop-new-2")
        assert sub_drop.required_subs == 1

        benefit = DropBenefit.objects.get(twitch_id="benefit-new-1")
        assert benefit.name == "Test Cape"
        assert benefit.image_asset_url == "https://example.com/benefit.png"
        assert benefit.entitlement_limit == 1
        assert benefit.distribution_type == "DIRECT_ENTITLEMENT"
        assert benefit.kind == "COSMETIC"
        assert benefit.is_ios_available is False
        assert benefit.game == game
        assert benefit.owner_organization == campaign.owner
        assert DropBenefitEdge.objects.filter(drop=drop, benefit=benefit).exists()

        badge = DropBenefit.objects.get(twitch_id="benefit-new-2")
        assert badge.is_ios_available is True
        assert badge.distribution_type == "BADGE"

    @patch("httpx.Client")
    def test_new_drops_unrestricted_channels(self, mock_client: MagicMock) -> None:
        """An unrestricted campaign maps to isEnabled=False like old snapshots."""
        new_drops = [
            {
                "accountLinkUrl": "",
                "channels": {"allowed": [], "isRestricted": False},
                "description": "",
                "detailsUrl": "",
                "drops": [],
                "endAt": "2026-12-27T19:59:59.999Z",
                "firstSeenAt": "2026-12-13T12:04:02.378Z",
                "game": {
                    "boxArtUrl": "https://static-cdn.jtvnw.net/ttv-boxart/27471_IGDB-120x160.jpg",
                    "id": "27471",
                    "name": "Minecraft",
                    "slug": "minecraft",
                },
                "id": "campaign-new-2",
                "imageUrl": "https://example.com/campaign.png",
                "name": "Open Campaign",
                "owner": {"id": "org-mojang", "name": "Mojang"},
                "startAt": "2026-12-13T20:00:00.000Z",
                "status": "ACTIVE",
                "version": 1,
                "webUrl": None,
            },
        ]
        mock_client.return_value = MockHttpxClient(
            drops_data={"campaigns": new_drops},
            rewards_data=[],
        )

        command = Command()
        command._org_cache = {}
        command._game_cache = {}
        command._channel_cache = {}
        command._benefit_cache = {}
        command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=True,
            rewards_only=False,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )

        campaign = DropCampaign.objects.get(twitch_id="campaign-new-2")
        assert campaign.allow_is_enabled is False
        assert campaign.allow_channels.count() == 0


@pytest.mark.no_zeal
class MergeBackfillTests(TestCase):
    """Tests for fill-empty merge behavior across schema versions."""

    drops_url = (
        "https://raw.githubusercontent.com/SunkwiBOT/twitch-drops-api/main/drops.json"
    )
    rewards_url = (
        "https://raw.githubusercontent.com/SunkwiBOT/twitch-drops-api/main/rewards.json"
    )

    @patch("httpx.Client")
    def test_merge_backfills_reward_campaign_game(self, mock_client: MagicMock) -> None:
        """--merge should fill a missing game link from the newer rewards format."""
        game = Game.objects.create(
            twitch_id="27471",
            display_name="Minecraft",
            name="Minecraft",
        )
        campaign = RewardCampaign.objects.create(
            twitch_id="reward-campaign-game",
            name="Tubbo's WatchTime",
            brand="Mojang",
            summary="Existing summary",
        )
        assert campaign.game is None

        new_rewards = [
            {
                "aboutUrl": "https://example.com/redeem",
                "brand": "Mojang",
                "endAt": "2026-12-15T05:59:59.999Z",
                "externalUrl": "https://example.com/redeem",
                "game": {"id": "27471", "name": "Minecraft"},
                "groups": [],
                "id": "reward-campaign-game",
                "imageUrl": "https://example.com/reward-campaign.png",
                "instructions": "",
                "isSitewide": False,
                "name": "Tubbo's WatchTime",
                "redemptionUrlParam": "",
                "requirement": None,
                "rewards": [],
                "startAt": "2026-12-01T17:00:00.000Z",
                "status": "ACTIVE",
                "summary": "Existing summary",
                "version": 1,
                "webUrl": None,
            },
        ]
        mock_client.return_value = MockHttpxClient(
            drops_data=[],
            rewards_data={"campaigns": new_rewards},
        )

        command = Command()
        command._org_cache = {}
        command._game_cache = {}
        command._channel_cache = {}
        command._benefit_cache = {}
        command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=False,
            rewards_only=True,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
            merge=True,
        )

        campaign.refresh_from_db()
        assert campaign.game == game
        assert campaign.summary == "Existing summary"


@pytest.mark.no_zeal
class EmptyValuePreservationTests(TestCase):
    """Tests that empty/None incoming values never erase existing data."""

    drops_url = (
        "https://raw.githubusercontent.com/SunkwiBOT/twitch-drops-api/main/drops.json"
    )
    rewards_url = (
        "https://raw.githubusercontent.com/SunkwiBOT/twitch-drops-api/main/rewards.json"
    )

    @patch("httpx.Client")
    def test_sparse_new_drops_preserves_existing_data(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Missing/empty fields in new drops data must not clear old values."""
        game = Game.objects.create(
            twitch_id="27471",
            display_name="Minecraft",
            name="Minecraft",
            box_art="https://example.com/old-boxart.png",
        )
        org = Organization.objects.create(twitch_id="org-mojang", name="Mojang")
        start = datetime(2026, 12, 1, tzinfo=UTC)
        end = datetime(2026, 12, 31, tzinfo=UTC)
        campaign = DropCampaign.objects.create(
            twitch_id="campaign-sparse",
            name="Old Campaign",
            description="Old description",
            details_url="https://old/details",
            account_link_url="https://old/link",
            image_url="https://old/campaign.png",
            api_status="ACTIVE",
            event_based_drops=[{"id": "old-event"}],
            allow_is_enabled=True,
            owner=org,
            game=game,
            start_at=start,
            end_at=end,
        )
        drop = TimeBasedDrop.objects.create(
            twitch_id="drop-sparse",
            campaign=campaign,
            name="Old Drop",
            required_minutes_watched=60,
            required_subs=3,
            precondition_drops=["old-prereq"],
            event_triggered=True,
            requires_drop_ids=["old-requires"],
            repeat=True,
            start_at=start,
            end_at=end,
        )
        benefit = DropBenefit.objects.create(
            twitch_id="benefit-sparse",
            name="Old Benefit",
            image_asset_url="https://old/benefit.png",
            entitlement_limit=5,
            is_ios_available=True,
            distribution_type="EMOTE",
            game=game,
            owner_organization=org,
        )
        edge = DropBenefitEdge.objects.create(
            drop=drop,
            benefit=benefit,
            entitlement_limit=4,
        )

        sparse_drops = [
            {
                "accountLinkUrl": "",
                "description": "",
                "detailsUrl": "",
                "drops": [
                    {
                        "endAt": "2026-12-31T00:00:00.000Z",
                        "id": "drop-sparse",
                        "name": "",
                        "repeat": None,
                        "requiredMinutes": None,
                        "requiredSubs": None,
                        "requiresDropIds": [],
                        "rewards": [
                            {
                                "id": "benefit-sparse",
                                "imageUrl": "",
                                "isIosAvailable": None,
                                "kind": "UNKNOWN",
                                "name": "",
                            },
                        ],
                        "startAt": "2026-12-01T00:00:00.000Z",
                    },
                ],
                "endAt": "2026-12-31T00:00:00.000Z",
                "game": {
                    "boxArtUrl": "",
                    "id": "27471",
                    "name": "Minecraft",
                    "slug": "minecraft",
                },
                "id": "campaign-sparse",
                "imageUrl": "",
                "name": "Old Campaign",
                "startAt": "2026-12-01T00:00:00.000Z",
                "status": "ACTIVE",
            },
        ]
        mock_client.return_value = MockHttpxClient(
            drops_data={"campaigns": sparse_drops},
            rewards_data=[],
        )

        command = Command()
        command._org_cache = {}
        command._game_cache = {}
        command._channel_cache = {}
        command._benefit_cache = {}
        command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=True,
            rewards_only=False,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
            merge=True,
        )

        game.refresh_from_db()
        campaign.refresh_from_db()
        drop.refresh_from_db()
        benefit.refresh_from_db()
        edge.refresh_from_db()

        assert game.box_art == "https://example.com/old-boxart.png"
        assert campaign.description == "Old description"
        assert campaign.details_url == "https://old/details"
        assert campaign.account_link_url == "https://old/link"
        assert campaign.image_url == "https://old/campaign.png"
        assert campaign.event_based_drops == [{"id": "old-event"}]
        assert campaign.allow_is_enabled is True
        assert campaign.owner == org
        assert drop.name == "Old Drop"
        assert drop.required_minutes_watched == 60
        assert drop.required_subs == 3
        assert drop.precondition_drops == ["old-prereq"]
        assert drop.requires_drop_ids == ["old-requires"]
        assert drop.repeat is True
        assert benefit.name == "Old Benefit"
        assert benefit.image_asset_url == "https://old/benefit.png"
        assert benefit.entitlement_limit == 5
        assert benefit.is_ios_available is True
        assert benefit.distribution_type == "EMOTE"
        assert benefit.game == game
        assert benefit.owner_organization == org
        assert edge.entitlement_limit == 4

    @patch("httpx.Client")
    def test_sparse_new_rewards_preserves_existing_data(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Missing/empty fields in new rewards data must not clear old values."""
        game = Game.objects.create(
            twitch_id="27471",
            display_name="Minecraft",
            name="Minecraft",
        )
        campaign = RewardCampaign.objects.create(
            twitch_id="reward-sparse",
            name="Old Reward Campaign",
            brand="Mojang",
            summary="Old summary",
            instructions="Old instructions",
            about_url="https://old/about",
            external_url="https://old/external",
            image_url="https://old/image.png",
            reward_value_url_param="old-param",
            status="ACTIVE",
            is_sitewide=True,
            game=game,
        )
        reward = Reward.objects.create(
            twitch_id="reward-item-sparse",
            reward_campaign=campaign,
            name="Old Reward",
            banner_image_url="https://old/banner.png",
            thumbnail_image_url="https://old/thumb.png",
            redemption_instructions="Old redeem instructions",
            redemption_url="https://old/redeem",
            earnable_until=datetime(2026, 12, 31, tzinfo=UTC),
        )

        sparse_rewards = [
            {
                "aboutUrl": "",
                "brand": "Mojang",
                "endAt": "2026-12-31T00:00:00.000Z",
                "externalUrl": "",
                "game": None,
                "id": "reward-sparse",
                "imageUrl": "",
                "instructions": "",
                "isSitewide": True,
                "name": "Old Reward Campaign",
                "redemptionUrlParam": "",
                "requirement": None,
                "rewards": [
                    {
                        "earnableUntil": None,
                        "id": "reward-item-sparse",
                        "name": "",
                        "redemptionInstructions": "",
                        "redemptionUrl": "",
                    },
                ],
                "startAt": "2026-12-01T00:00:00.000Z",
                "status": "ACTIVE",
                "summary": "",
                "version": 1,
            },
        ]
        mock_client.return_value = MockHttpxClient(
            drops_data=[],
            rewards_data={"campaigns": sparse_rewards},
        )

        command = Command()
        command._org_cache = {}
        command._game_cache = {}
        command._channel_cache = {}
        command._benefit_cache = {}
        command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=False,
            rewards_only=True,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
            merge=True,
        )

        campaign.refresh_from_db()
        reward.refresh_from_db()

        assert campaign.summary == "Old summary"
        assert campaign.instructions == "Old instructions"
        assert campaign.about_url == "https://old/about"
        assert campaign.external_url == "https://old/external"
        assert campaign.image_url == "https://old/image.png"
        assert campaign.reward_value_url_param == "old-param"
        assert campaign.game == game
        assert reward.name == "Old Reward"
        assert reward.banner_image_url == "https://old/banner.png"
        assert reward.thumbnail_image_url == "https://old/thumb.png"
        assert reward.redemption_instructions == "Old redeem instructions"
        assert reward.redemption_url == "https://old/redeem"
        assert reward.earnable_until == datetime(2026, 12, 31, tzinfo=UTC)

    @patch("httpx.Client")
    def test_merge_does_not_overwrite_existing_child_records(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Merge mode should fill empties, not replace populated drop/benefit data."""
        game = Game.objects.create(
            twitch_id="merge-child-game",
            display_name="Current Game Name",
            name="Current Game Name",
            slug="current-slug",
            box_art="https://example.com/current-boxart.png",
        )
        campaign = DropCampaign.objects.create(
            twitch_id="merge-child-campaign",
            name="Current Campaign",
            description="Current description",
            game=game,
            operation_names=["DropCampaignDetails"],
        )
        drop = TimeBasedDrop.objects.create(
            twitch_id="merge-child-drop",
            campaign=campaign,
            name="Current Drop",
            required_minutes_watched=90,
            required_subs=2,
            event_triggered=True,
            requires_drop_ids=["current-prereq"],
        )
        benefit = DropBenefit.objects.create(
            twitch_id="merge-child-benefit",
            name="Current Benefit",
            image_asset_url="https://example.com/current-benefit.png",
            entitlement_limit=3,
            is_ios_available=True,
            distribution_type="BADGE",
            kind="BADGE",
        )
        edge = DropBenefitEdge.objects.create(
            drop=drop,
            benefit=benefit,
            entitlement_limit=3,
        )
        new_drops = [
            {
                "accountLinkUrl": "https://new/link",
                "description": "New description",
                "detailsUrl": "https://new/details",
                "drops": [
                    {
                        "endAt": "2026-12-31T00:00:00.000Z",
                        "eventTriggered": False,
                        "id": "merge-child-drop",
                        "name": "New Drop",
                        "repeat": None,
                        "requiredMinutes": 15,
                        "requiredSubs": 0,
                        "requiresDropIds": ["new-prereq"],
                        "rewards": [
                            {
                                "claimLimit": 1,
                                "id": "merge-child-benefit",
                                "imageUrl": "https://example.com/new-benefit.png",
                                "isIosAvailable": False,
                                "kind": "UNKNOWN",
                                "name": "New Benefit",
                            },
                        ],
                        "startAt": "2026-12-01T00:00:00.000Z",
                    },
                ],
                "endAt": "2026-12-31T00:00:00.000Z",
                "game": {
                    "boxArtUrl": "https://static-cdn.jtvnw.net/ttv-boxart/merge-child-game-120x160.jpg",
                    "id": "merge-child-game",
                    "name": "New Game Name",
                    "slug": "new-slug",
                },
                "id": "merge-child-campaign",
                "imageUrl": "https://example.com/new-campaign.png",
                "name": "New Campaign",
                "startAt": "2026-12-01T00:00:00.000Z",
                "status": "ACTIVE",
            },
        ]
        mock_client.return_value = MockHttpxClient(
            drops_data={"campaigns": new_drops},
            rewards_data=[],
        )
        command = Command()
        command._org_cache = {}
        command._game_cache = {}
        command._channel_cache = {}
        command._benefit_cache = {}
        command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            drops_only=True,
            rewards_only=False,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
            merge=True,
        )
        game.refresh_from_db()
        campaign.refresh_from_db()
        drop.refresh_from_db()
        benefit.refresh_from_db()
        edge.refresh_from_db()
        assert game.display_name == "Current Game Name"
        assert game.slug == "current-slug"
        assert game.box_art == "https://example.com/current-boxart.png"
        assert campaign.description == "Current description"
        assert drop.name == "Current Drop"
        assert drop.required_minutes_watched == 90
        assert drop.required_subs == 2
        assert drop.event_triggered is True
        assert drop.requires_drop_ids == ["current-prereq"]
        assert benefit.name == "Current Benefit"
        assert benefit.image_asset_url == "https://example.com/current-benefit.png"
        assert benefit.entitlement_limit == 3
        assert benefit.is_ios_available is True
        assert benefit.distribution_type == "BADGE"
        assert benefit.kind == "BADGE"
        assert edge.entitlement_limit == 3


@pytest.mark.no_zeal
class BadgesFormatTests(TestCase):
    """Tests for importing SunkwiBOT badges.json data."""

    drops_url = (
        "https://raw.githubusercontent.com/SunkwiBOT/twitch-drops-api/main/drops.json"
    )
    rewards_url = (
        "https://raw.githubusercontent.com/SunkwiBOT/twitch-drops-api/main/rewards.json"
    )
    badges_url = (
        "https://raw.githubusercontent.com/SunkwiBOT/twitch-drops-api/main/badges.json"
    )

    @patch("httpx.Client")
    def test_import_badges_archives_all_fields(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Badges.json import should create badges with all structured fields."""
        badges = [
            {
                "availability": {
                    "cost": "FREE",
                    "endAt": "2027-01-02T16:59:59.999Z",
                    "event": {"title": "Pokemon Holiday Collection"},
                    "evolvesFrom": {"setId": "pikachu", "versionId": "1"},
                    "objectives": ["Watch 20 minutes across 3 days"],
                    "rarity": {
                        "tier": "RARE",
                        "rank": 12,
                        "percentile": 3.4,
                        "activeWearers": 5678,
                    },
                    "removedAt": None,
                    "startAt": "2026-12-10T18:00:00.000Z",
                    "status": "ACTIVE",
                    "watch": {"days": 3, "minutes": 20},
                },
                "changedAt": "2026-12-10T18:00:01.811Z",
                "clickAction": "visit_url",
                "clickUrl": "https://example.com/click",
                "description": "A holiday badge.",
                "firstSeenAt": "2026-12-10T18:00:00.000Z",
                "imageUrl1x": "https://static-cdn.jtvnw.net/badges/v1/test/1",
                "imageUrl2x": "https://static-cdn.jtvnw.net/badges/v1/test/2",
                "imageUrl4x": "https://static-cdn.jtvnw.net/badges/v1/test/3",
                "requirement": {
                    "campaignId": "campaign-1",
                    "campaignImageUrl": "https://example.com/campaign.png",
                    "campaignName": "Pokemon Holiday Collection",
                    "categories": [
                        {
                            "boxArtUrl": "https://static-cdn.jtvnw.net/ttv-boxart/13332-120x160.jpg",
                            "id": "13332",
                            "name": "Pokemon FireRed/LeafGreen",
                        },
                    ],
                    "channelCount": 2,
                    "channels": ["streamer_one", "streamer_two"],
                    "collection": {"chestSize": 3, "completeAll": True},
                    "endAt": "2027-03-02T06:00:00.000Z",
                    "evolvesFrom": {"setId": "pichu", "versionId": "1"},
                    "gameId": "13332",
                    "gameName": "Pokemon FireRed/LeafGreen",
                    "repeat": {"everyHours": 24, "times": 3},
                    "requiredMinutes": 20,
                    "requiredSubs": 2,
                    "source": "DROPS",
                    "startAt": "2026-12-10T18:00:00.000Z",
                    "watchTimeOnly": False,
                },
                "setId": "holiday-badge",
                "title": "Holiday Badge",
                "version": 4,
                "versionId": "1",
                "webUrl": "https://ttv-alerts.com/badges/holiday-badge",
            },
        ]
        mock_client.return_value = MockHttpxClient(
            drops_data=[],
            rewards_data=[],
            badges_data={"badges": badges, "upcoming": []},
        )

        command = Command()
        command._org_cache = {}
        command._game_cache = {}
        command._channel_cache = {}
        command._benefit_cache = {}
        command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            badges_url=self.badges_url,
            drops_only=False,
            rewards_only=False,
            badges_only=True,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )

        badge_set = ChatBadgeSet.objects.get(set_id="holiday-badge")
        badge = ChatBadge.objects.get(badge_set=badge_set, badge_id="1")
        assert badge.title == "Holiday Badge"
        assert badge.description == "A holiday badge."
        assert badge.click_action == "visit_url"
        assert badge.click_url == "https://example.com/click"
        assert badge.web_url == "https://ttv-alerts.com/badges/holiday-badge"
        assert badge.version == 4
        assert badge.first_seen_at is not None
        assert badge.changed_at is not None
        assert badge.availability_cost == "FREE"
        assert badge.availability_status == "ACTIVE"
        assert badge.availability_start_at is not None
        assert badge.availability_end_at is not None
        assert badge.availability_event_title == "Pokemon Holiday Collection"
        assert badge.availability_objectives == ["Watch 20 minutes across 3 days"]
        assert badge.availability_rarity == {
            "tier": "RARE",
            "rank": 12,
            "percentile": 3.4,
            "activeWearers": 5678,
        }
        assert badge.availability_watch_days == 3
        assert badge.availability_watch_minutes == 20
        assert badge.availability_evolves_from_set_id == "pikachu"
        assert badge.availability_evolves_from_version_id == "1"
        assert badge.requirement_campaign_id == "campaign-1"
        assert badge.requirement_campaign_name == "Pokemon Holiday Collection"
        assert badge.requirement_campaign_image_url == (
            "https://example.com/campaign.png"
        )
        assert badge.requirement_channel_count == 2
        assert badge.requirement_channels == ["streamer_one", "streamer_two"]
        assert badge.requirement_collection_chest_size == 3
        assert badge.requirement_collection_complete_all is True
        assert badge.requirement_evolves_from_set_id == "pichu"
        assert badge.requirement_evolves_from_version_id == "1"
        assert badge.requirement_game_id == "13332"
        assert badge.requirement_game_name == "Pokemon FireRed/LeafGreen"
        assert badge.requirement_repeat_every_hours == 24
        assert badge.requirement_repeat_times == 3
        assert badge.requirement_required_minutes == 20
        assert badge.requirement_required_subs == 2
        assert badge.requirement_source == "DROPS"
        assert badge.requirement_watch_time_only is False
        assert badge.requirement_categories == [
            {
                "id": "13332",
                "name": "Pokemon FireRed/LeafGreen",
                "boxArtUrl": "https://static-cdn.jtvnw.net/ttv-boxart/13332-120x160.jpg",
            },
        ]
        # Badge requirement metadata is stored on the badge but must not create
        # placeholder Game rows without any campaigns.
        assert not Game.objects.filter(twitch_id="13332").exists()

    @patch("httpx.Client")
    def test_import_badges_updates_existing_instead_of_duplicating(
        self,
        mock_client: MagicMock,
    ) -> None:
        """Existing ChatBadge rows should be updated in place, not duplicated."""
        existing_set = ChatBadgeSet.objects.create(set_id="bits")
        existing_badge = ChatBadge.objects.create(
            badge_set=existing_set,
            badge_id="10000",
            image_url_1x="https://example.com/old-1x.png",
            image_url_2x="https://example.com/old-2x.png",
            image_url_4x="https://example.com/old-4x.png",
            title="Old Bits Badge",
            description="Old description",
            click_action="visit_url",
            click_url="https://old.example.com/click",
            availability_rarity={
                "tier": "RARE",
                "rank": 12,
                "percentile": 3.4,
                "activeWearers": 5678,
            },
        )
        badges = [
            {
                "availability": {
                    "cost": "FREE",
                    "endAt": None,
                    "event": None,
                    "evolvesFrom": None,
                    "objectives": [],
                    "rarity": None,
                    "removedAt": None,
                    "startAt": None,
                    "status": "ACTIVE",
                    "watch": None,
                },
                "changedAt": "2026-12-10T18:00:01.811Z",
                "clickAction": None,
                "clickUrl": None,
                "description": "New description",
                "firstSeenAt": None,
                "imageUrl1x": "https://example.com/old-1x.png",
                "imageUrl2x": "https://example.com/old-2x.png",
                "imageUrl4x": "https://example.com/old-4x.png",
                "requirement": None,
                "setId": "bits",
                "title": "New Bits Badge",
                "version": 2,
                "versionId": "10000",
                "webUrl": "https://ttv-alerts.com/badges/bits-10000",
            },
        ]
        mock_client.return_value = MockHttpxClient(
            drops_data=[],
            rewards_data=[],
            badges_data={"badges": badges, "upcoming": []},
        )

        command = Command()
        command._org_cache = {}
        command._game_cache = {}
        command._channel_cache = {}
        command._benefit_cache = {}
        command.handle(
            drops_url=self.drops_url,
            rewards_url=self.rewards_url,
            badges_url=self.badges_url,
            drops_only=False,
            rewards_only=False,
            badges_only=True,
            source="SunkwiBOT/twitch-drops-api",
            verbose=False,
            crash_on_error=True,
        )

        assert ChatBadgeSet.objects.filter(set_id="bits").count() == 1
        assert ChatBadge.objects.count() == 1
        existing_badge.refresh_from_db()
        assert existing_badge.title == "New Bits Badge"
        assert existing_badge.description == "New description"
        assert existing_badge.web_url == "https://ttv-alerts.com/badges/bits-10000"
        assert existing_badge.click_action == "visit_url"
        assert existing_badge.click_url == "https://old.example.com/click"
        assert existing_badge.availability_rarity == {
            "tier": "RARE",
            "rank": 12,
            "percentile": 3.4,
            "activeWearers": 5678,
        }
