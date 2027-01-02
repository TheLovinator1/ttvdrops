import datetime
import json
import re
from copy import deepcopy
from datetime import UTC
from datetime import datetime as dt
from datetime import timedelta
from html import unescape
from io import StringIO
from typing import TYPE_CHECKING
from typing import Any
from unittest.mock import MagicMock
from unittest.mock import patch

import httpx
import pytest
from django.core.management import call_command
from django.db import connection
from django.test import Client
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from pydantic import ValidationError

from kick.feeds import discord_timestamp
from kick.models import KickCategory
from kick.models import KickChannel
from kick.models import KickDropCampaign
from kick.models import KickOrganization
from kick.models import KickReward
from kick.models import KickUser
from kick.schemas import KickDropCampaignSchema
from kick.schemas import KickDropsResponseSchema

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse
    from pytest_django.asserts import QuerySet

    from kick.schemas import KickRewardSchema

# Minimal valid campaign fixture (single campaign, active status)
SINGLE_CAMPAIGN_JSON: dict[str, list[dict[str, Any]] | str] = {
    "data": [
        {
            "id": "01KKBNEM8TZG7ASRG42TK7RKRB",
            "name": "PUBG 9th Anniversary",
            "status": "active",
            "starts_at": "2026-03-11T08:00:00Z",
            "ends_at": "2026-03-31T07:59:00Z",
            "created_at": "2026-03-10T10:42:29.793929Z",
            "updated_at": "2026-03-10T10:42:30.248864Z",
            "connect_url": "https://accounts.krafton.com/auth/kick/callback",
            "url": "https://accounts.krafton.com",
            "category": {
                "id": 53,
                "name": "PUBG: Battlegrounds",
                "slug": "pubg-battlegrounds",
                "image_url": "https://files.kick.com/images/subcategories/53/banner/pubg-battlegrounds.jpg",
            },
            "organization": {
                "id": "01KFF1CP2Q2X6EFDN9M85M3M97",
                "name": "KRAFTON",
                "logo_url": "https://krafton.com/wp-content/uploads/2021/06/logo-krafton-brandcenter.png",
                "url": "https://krafton.com",
                "restricted": False,
                "email_notification": False,
            },
            "channels": [],
            "rewards": [
                {
                    "id": "01KKBM2YDPSBJD437HF7CDPTQT",
                    "name": "9th Anniversary Flamin' Cake",
                    "image_url": "drops/reward-image/01kkbm2ydpsbjd437hf7cdptqt-01kkbm2ydpsbjd437hf8yhrzqm.png",
                    "required_units": 30,
                    "category_id": 53,
                    "organization_id": "01KFF1CP2Q2X6EFDN9M85M3M97",
                    "in_app_reward_type": "emote",
                },
            ],
            "rule": {"id": 1, "name": "Watch to redeem"},
        },
    ],
    "message": "Success",
}

# Campaign with channels fixture
CAMPAIGN_WITH_CHANNELS_JSON: dict[str, list[dict[str, Any]] | str] = {
    "data": [
        {
            "id": "01K8X4WHMVTF4HQNT9RRTGBACK",
            "name": "Team Ricoy MP5",
            "status": "expired",
            "starts_at": "2025-11-13T21:00:00Z",
            "ends_at": "2025-11-23T23:59:00Z",
            "created_at": "2025-10-31T12:46:39.78377Z",
            "updated_at": "2025-11-05T20:42:33.761611Z",
            "connect_url": "https://kick.facepunch.com",
            "url": "https://kick.facepunch.com",
            "category": {
                "id": 13,
                "name": "Rust",
                "slug": "rust",
                "image_url": "https://files.kick.com/images/subcategories/13/banner/77786fd4-4f33-4221-b8ee-2bf3cb4d041e",
            },
            "organization": {
                "id": "01K6WKP5BBMPZJ89G5Y7QK1E9P",
                "name": "Facepunch Studios",
                "logo_url": "https://images.squarespace-cdn.com/content/v1/627cb6fa4355783e5e375440/b47ec50e-bc8b-4801-87cb-dee12da27748/default-light.png?format=1500w",
                "url": "https://kick.facepunch.com",
                "restricted": False,
                "email_notification": False,
            },
            "channels": [
                {
                    "id": 1661881,
                    "slug": "ricoy",
                    "description": "",
                    "banner_picture_url": "https://files.kick.com/images/channel/1661881/banner_image/default-banner-2.jpg",
                    "user": {
                        "id": 1711034,
                        "username": "Ricoy",
                        "profile_picture": "https://files.kick.com/images/user/1711034/profile_image/conversion/101aa7a7-6f75-43d2-a0d3-8fde7aa7f664-medium.webp",
                    },
                },
                {
                    "id": 969446,
                    "slug": "dilanzito",
                    "description": "",
                    "banner_picture_url": "https://files.kick.com/images/channel/969446/banner_image/default-banner-2.jpg",
                    "user": {
                        "id": 1011977,
                        "username": "dilanzito",
                        "profile_picture": "https://files.kick.com/images/user/1011977/profile_image/conversion/32a59b29-c319-4210-b5a0-ac14dd112f13-medium.webp",
                    },
                },
            ],
            "rewards": [
                {
                    "id": "01K8X3P1D3AE2PNEBP1VJCVXAR",
                    "name": "Team Ricoy MP5",
                    "image_url": "drops/reward-image/01k8x3p1d3ae2pnebp1vjcvxar.png",
                    "required_units": 120,
                    "category_id": 13,
                    "organization_id": "01K6WKP5BBMPZJ89G5Y7QK1E9P",
                    "in_app_reward_type": "badge",
                },
            ],
            "rule": {"id": 1, "name": "Watch to redeem"},
        },
    ],
    "message": "Success",
}


# MARK: Schema tests
class KickDropsResponseSchemaTest(TestCase):
    """Tests for Pydantic schema validation of the Kick drops API response."""

    def test_valid_single_campaign(self) -> None:
        """Schema validates a minimal valid campaign without channels."""
        result: KickDropsResponseSchema = KickDropsResponseSchema.model_validate(
            SINGLE_CAMPAIGN_JSON,
        )
        assert result.message == "Success"
        assert len(result.data) == 1
        campaign: KickDropCampaignSchema = result.data[0]
        assert campaign.id == "01KKBNEM8TZG7ASRG42TK7RKRB"
        assert campaign.name == "PUBG 9th Anniversary"
        assert campaign.status == "active"
        assert len(campaign.channels) == 0
        assert len(campaign.rewards) == 1

    def test_campaign_with_channels(self) -> None:
        """Schema validates a campaign that includes channel data."""
        result: KickDropsResponseSchema = KickDropsResponseSchema.model_validate(
            CAMPAIGN_WITH_CHANNELS_JSON,
        )
        campaign: KickDropCampaignSchema = result.data[0]
        assert len(campaign.channels) == 2
        assert campaign.channels[0].slug == "ricoy"
        assert campaign.channels[0].user.username == "Ricoy"

    def test_reward_fields(self) -> None:
        """Reward fields parse correctly including relative image URL."""
        result: KickDropsResponseSchema = KickDropsResponseSchema.model_validate(
            SINGLE_CAMPAIGN_JSON,
        )
        reward: KickRewardSchema = result.data[0].rewards[0]
        assert reward.id == "01KKBM2YDPSBJD437HF7CDPTQT"
        assert reward.required_units == 30
        assert reward.in_app_reward_type == "emote"
        assert "drops/reward-image/" in reward.image_url

    def test_missing_in_app_reward_type_defaults_to_none(self) -> None:
        """Kick responses without in_app_reward_type fall back to "none"."""
        payload: dict[str, Any] = deepcopy(SINGLE_CAMPAIGN_JSON)
        del payload["data"][0]["rewards"][0]["in_app_reward_type"]

        result: KickDropsResponseSchema = KickDropsResponseSchema.model_validate(
            payload,
        )

        assert result.data[0].rewards[0].in_app_reward_type == "none"

    def test_empty_channels_list(self) -> None:
        """Schema accepts an empty channels list."""
        result: KickDropsResponseSchema = KickDropsResponseSchema.model_validate(
            SINGLE_CAMPAIGN_JSON,
        )
        assert result.data[0].channels == []

    def test_missing_campaign_category(self) -> None:
        """Schema accepts campaigns where Kick omits the category object."""
        payload: dict[str, Any] = deepcopy(SINGLE_CAMPAIGN_JSON)
        del payload["data"][0]["category"]

        result: KickDropsResponseSchema = KickDropsResponseSchema.model_validate(
            payload,
        )

        assert result.data[0].category is None

    def test_extra_fields_rejected(self) -> None:
        """Extra fields in the API response cause a ValidationError."""
        bad_payload: dict[str, str | list] = {
            "data": [],
            "message": "Success",
            "unexpected_field": "oops",
        }
        with pytest.raises(ValidationError):
            KickDropsResponseSchema.model_validate(bad_payload)


# MARK: Model tests
class KickRewardFullImageUrlTest(TestCase):
    """Tests for KickReward.full_image_url property."""

    def _make_reward(
        self,
        image_url: str,
        in_app_reward_type: str = "none",
    ) -> KickReward:
        org: KickOrganization = KickOrganization.objects.create(
            kick_id="org-1",
            name="Org",
        )
        cat: KickCategory = KickCategory.objects.create(
            kick_id=99,
            name="Cat",
            slug="cat",
        )
        campaign: KickDropCampaign = KickDropCampaign.objects.create(
            kick_id="camp-1",
            name="Test Campaign",
            organization=org,
            category=cat,
            rule_id=1,
            rule_name="Watch to redeem",
        )
        return KickReward.objects.create(
            kick_id="reward-1",
            name="Reward",
            image_url=image_url,
            required_units=60,
            campaign=campaign,
            category=cat,
            organization=org,
            in_app_reward_type=in_app_reward_type,
        )

    def test_relative_image_url_gets_base_prefix(self) -> None:
        """If image_url is relative, full_image_url should prepend the Kick files base URL."""
        reward: KickReward = self._make_reward("drops/reward-image/abc.png")
        assert (
            reward.full_image_url
            == "https://ext.cdn.kick.com/drops/reward-image/abc.png"
        )

    def test_kick_cdn_avif_images_keep_original_url(self) -> None:
        """Kick CDN AVIF reward images should keep the original URL."""
        reward: KickReward = self._make_reward("drops/reward-image/abc.avif")
        assert (
            reward.full_image_url
            == "https://ext.cdn.kick.com/drops/reward-image/abc.avif"
        )
        assert reward.image_best_url == reward.full_image_url

    def test_image_best_url_prefers_local_file(self) -> None:
        """A cached local reward image should be used instead of the API URL."""
        reward: KickReward = self._make_reward("drops/reward-image/abc.avif")
        reward.image_file.name = "kick/rewards/images/abc.png"

        assert reward.image_best_url.endswith("/kick/rewards/images/abc.png")

    def test_absolute_image_url_unchanged(self) -> None:
        """If image_url is already absolute, full_image_url should return it unchanged."""
        reward: KickReward = self._make_reward("https://example.com/image.png")
        assert reward.full_image_url == "https://example.com/image.png"

    def test_empty_image_url_returns_empty(self) -> None:
        """If image_url is empty, full_image_url should also be empty."""
        reward: KickReward = self._make_reward("")
        assert not reward.full_image_url

    def test_in_app_reward_type_label_blank_for_none(self) -> None:
        """The "none" in-app reward type has no visible label."""
        reward: KickReward = self._make_reward("", in_app_reward_type="none")
        assert not reward.in_app_reward_type_label

    def test_in_app_reward_type_label_is_title_cased(self) -> None:
        """Non-"none" in-app reward types render as a readable label."""
        reward: KickReward = self._make_reward("", in_app_reward_type="badge")
        assert reward.in_app_reward_type_label == "Badge"


class KickChannelUrlTest(TestCase):
    """Tests for KickChannel.channel_url property."""

    def test_url_with_slug(self) -> None:
        """If slug is present, channel_url should return the full Kick channel URL."""
        user: KickUser = KickUser.objects.create(kick_id=1, username="testuser")
        channel: KickChannel = KickChannel.objects.create(
            kick_id=100,
            slug="testuser",
            user=user,
        )
        assert channel.channel_url == "https://kick.com/testuser"

    def test_url_without_slug(self) -> None:
        """If slug is empty, channel_url should return an empty string."""
        channel: KickChannel = KickChannel.objects.create(kick_id=101, slug="")
        assert not channel.channel_url


class KickExternalSiteLinksTest(TestCase):
    """Tests for links to external Kick drops trackers."""

    def test_category_links_include_kick_alerts(self) -> None:
        """Categories should link to the kick-alerts category page."""
        cat = KickCategory.objects.create(
            kick_id=901,
            name="Rust",
            slug="rust",
        )

        assert cat.external_site_links == [
            {
                "name": "kick-alerts",
                "url": "https://kick-alerts.com/en/drops/rust",
            },
        ]

    def test_campaign_links_include_kick_alerts_campaign_anchor(self) -> None:
        """Campaigns should anchor to the campaign on kick-alerts."""
        org = KickOrganization.objects.create(
            kick_id="org-kick-alerts",
            name="Facepunch Studios",
        )
        cat = KickCategory.objects.create(
            kick_id=902,
            name="Rust",
            slug="rust",
        )
        campaign = KickDropCampaign.objects.create(
            kick_id="01M9XNPQMCG988YK7G7R974AQZ",
            name="Rustmas 2026",
            organization=org,
            category=cat,
            rule_id=1,
            rule_name="Watch to redeem",
        )

        assert campaign.external_site_links == [
            {
                "name": "kick-alerts",
                "url": (
                    "https://kick-alerts.com/en/drops/rust"
                    "#campaign-01M9XNPQMCG988YK7G7R974AQZ"
                ),
            },
        ]


class KickDropCampaignIsActiveTest(TestCase):
    """Tests for KickDropCampaign.is_active property."""

    def _make_campaign(
        self,
        starts_at: dt | None,
        ends_at: dt | None,
    ) -> KickDropCampaign:
        org: KickOrganization = KickOrganization.objects.create(
            kick_id="org-active",
            name="Org",
        )
        cat: KickCategory = KickCategory.objects.create(
            kick_id=1,
            name="Cat",
            slug="cat",
        )
        return KickDropCampaign.objects.create(
            kick_id="camp-active",
            name="Active Campaign",
            starts_at=starts_at,
            ends_at=ends_at,
            organization=org,
            category=cat,
            rule_id=1,
            rule_name="Watch to redeem",
        )

    def test_no_dates_is_not_active(self) -> None:
        """If starts_at and ends_at are None, is_active should return False."""
        campaign: KickDropCampaign = self._make_campaign(None, None)
        assert not campaign.is_active

    def test_expired_campaign_is_not_active(self) -> None:
        """If current date is past ends_at, is_active should return False."""
        campaign: KickDropCampaign = self._make_campaign(
            dt(2020, 1, 1, tzinfo=UTC),
            dt(2020, 12, 31, tzinfo=UTC),
        )
        assert not campaign.is_active

    def test_future_campaign_is_not_active(self) -> None:
        """If current date is before starts_at, is_active should return False."""
        campaign: KickDropCampaign = self._make_campaign(
            dt(2099, 1, 1, tzinfo=UTC),
            dt(2099, 12, 31, tzinfo=UTC),
        )
        assert not campaign.is_active


class KickDropCampaignRewardSummaryTest(TestCase):
    """Tests for KickDropCampaign.reward_summary."""

    def _make_campaign(self, name: str = "Rust Isles") -> KickDropCampaign:
        return KickDropCampaign.objects.create(
            kick_id="camp-summary",
            name=name,
            rule_id=1,
            rule_name="Watch to redeem",
        )

    def test_lists_rewards_in_order(self) -> None:
        """The summary should name every reward in watch-time order."""
        campaign: KickDropCampaign = self._make_campaign()
        for index, name in enumerate(["Kick Beanie", "Kick Eye Patch"], start=1):
            KickReward.objects.create(
                kick_id=f"summary-reward-{index}",
                name=name,
                required_units=index * 60,
                campaign=campaign,
            )

        assert campaign.reward_summary == (
            "Rust Isles campaign gives Kick Beanie and Kick Eye Patch"
        )

    def test_does_not_repeat_the_word_campaign(self) -> None:
        """Campaign names that already end in "campaign" should not double up."""
        campaign: KickDropCampaign = self._make_campaign("Test Campaign")
        KickReward.objects.create(
            kick_id="summary-reward-one",
            name="Kick Beanie",
            required_units=60,
            campaign=campaign,
        )

        assert campaign.reward_summary == "Test Campaign gives Kick Beanie"

    def test_returns_empty_string_without_rewards(self) -> None:
        """A campaign without rewards has no summary."""
        assert not self._make_campaign().reward_summary


class KickDropCampaignMergedRewardsTest(TestCase):
    """Tests for KickDropCampaign.merged_rewards property."""

    def _make_campaign(self) -> KickDropCampaign:
        org: KickOrganization = KickOrganization.objects.create(
            kick_id="org-merge",
            name="Merge Org",
        )
        cat: KickCategory = KickCategory.objects.create(
            kick_id=801,
            name="Merge Cat",
            slug="merge-cat",
        )
        return KickDropCampaign.objects.create(
            kick_id="camp-merge",
            name="Merge Campaign",
            organization=org,
            category=cat,
            rule_id=1,
            rule_name="Watch to redeem",
        )

    def test_merges_reward_with_con_suffix(self) -> None:
        """Rewards with and without '(Con)' should be treated as one entry."""
        campaign: KickDropCampaign = self._make_campaign()
        KickReward.objects.create(
            kick_id="reward-base",
            name="Anniversary Cake",
            image_url="drops/reward-image/base.png",
            required_units=30,
            campaign=campaign,
            category=campaign.category,
            organization=campaign.organization,
        )
        KickReward.objects.create(
            kick_id="reward-con",
            name="Anniversary Cake (Con)",
            image_url="drops/reward-image/con.png",
            required_units=30,
            campaign=campaign,
            category=campaign.category,
            organization=campaign.organization,
        )

        merged: list[KickReward] = campaign.merged_rewards
        assert len(merged) == 1
        assert merged[0].name == "Anniversary Cake"

    def test_keeps_con_name_when_only_variant_available(self) -> None:
        """If only '(Con)' exists, it should still appear in merged rewards."""
        campaign: KickDropCampaign = self._make_campaign()
        KickReward.objects.create(
            kick_id="reward-only-con",
            name="Anniversary Cake(Con)",
            image_url="drops/reward-image/con-only.png",
            required_units=30,
            campaign=campaign,
            category=campaign.category,
            organization=campaign.organization,
        )

        merged: list[KickReward] = campaign.merged_rewards
        assert len(merged) == 1
        assert merged[0].name == "Anniversary Cake(Con)"

    def test_merges_rewards_with_ampersand_spacing_difference(self) -> None:
        """Rewards that only differ by ampersand spacing should be treated as one entry."""
        campaign: KickDropCampaign = self._make_campaign()
        KickReward.objects.create(
            kick_id="reward-anniversary-base",
            name="9th Anniversary Cake & Confetti",
            image_url="drops/reward-image/cake-confetti-base.png",
            required_units=60,
            campaign=campaign,
            category=campaign.category,
            organization=campaign.organization,
        )
        KickReward.objects.create(
            kick_id="reward-anniversary-con",
            name="9th Anniversary Cake&Confetti (Con)",
            image_url="drops/reward-image/cake-confetti-con.png",
            required_units=60,
            campaign=campaign,
            category=campaign.category,
            organization=campaign.organization,
        )

        merged: list[KickReward] = campaign.merged_rewards
        assert len(merged) == 1
        assert merged[0].name == "9th Anniversary Cake & Confetti"

    def test_uses_prefetched_rewards_without_extra_queries(self) -> None:
        """When rewards are prefetched, merged_rewards should not hit the database again."""
        campaign: KickDropCampaign = self._make_campaign()
        KickReward.objects.create(
            kick_id="reward-prefetch-a",
            name="Alpha Reward",
            image_url="drops/reward-image/alpha.png",
            required_units=10,
            campaign=campaign,
            category=campaign.category,
            organization=campaign.organization,
        )
        KickReward.objects.create(
            kick_id="reward-prefetch-b",
            name="Alpha Reward (Con)",
            image_url="drops/reward-image/alpha-con.png",
            required_units=10,
            campaign=campaign,
            category=campaign.category,
            organization=campaign.organization,
        )

        campaign = KickDropCampaign.objects.prefetch_related("rewards").get(
            pk=campaign.pk,
        )
        with self.assertNumQueries(0):
            merged: list[KickReward] = campaign.merged_rewards

        assert len(merged) == 1
        assert merged[0].name == "Alpha Reward"


# MARK: Management command tests
class ImportKickDropsCommandTest(TestCase):
    """Tests for the import_kick_drops management command."""

    def _run_command(self, json_payload: dict, **options: Any) -> tuple[str, str]:  # ruff:ignore[any-type]

        mock_response = MagicMock()
        mock_response.json.return_value = json_payload
        mock_response.raise_for_status.return_value = None

        stdout = StringIO()
        stderr = StringIO()
        with (
            patch(
                "kick.management.commands.import_kick_drops.httpx.get",
                return_value=mock_response,
            ),
            patch("kick.tasks.download_all_kick_images.delay"),
        ):
            call_command("import_kick_drops", stdout=stdout, stderr=stderr, **options)
        return stdout.getvalue(), stderr.getvalue()

    def test_imports_single_campaign(self) -> None:
        """Command creates campaign and related objects from valid API response."""
        self._run_command(SINGLE_CAMPAIGN_JSON)
        assert KickDropCampaign.objects.count() == 1
        assert KickOrganization.objects.count() == 1
        assert KickCategory.objects.count() == 1
        assert KickReward.objects.count() == 1

        campaign: KickDropCampaign = KickDropCampaign.objects.get()
        assert campaign.name == "PUBG 9th Anniversary"
        assert campaign.status == "active"
        assert campaign.organization is not None
        assert campaign.category is not None
        assert campaign.organization.name == "KRAFTON"
        assert campaign.category.name == "PUBG: Battlegrounds"

        reward: KickReward = KickReward.objects.get()
        assert reward.in_app_reward_type == "emote"

    def test_imports_campaign_with_channels(self) -> None:
        """Command creates channels and links them to the campaign."""
        self._run_command(CAMPAIGN_WITH_CHANNELS_JSON)
        campaign: KickDropCampaign = KickDropCampaign.objects.get()
        assert campaign.channels.count() == 2
        assert KickUser.objects.count() == 2
        assert KickChannel.objects.count() == 2
        slugs: set[str] = set(campaign.channels.values_list("slug", flat=True))
        assert slugs == {"ricoy", "dilanzito"}

    def test_imports_campaign_without_category(self) -> None:
        """Command imports campaigns where Kick omits the category object."""
        payload: dict[str, Any] = deepcopy(SINGLE_CAMPAIGN_JSON)
        del payload["data"][0]["category"]

        self._run_command(payload)

        campaign: KickDropCampaign = KickDropCampaign.objects.get()
        reward: KickReward = KickReward.objects.get()
        assert campaign.category is None
        assert reward.category is not None
        assert reward.category.kick_id == 53

    def test_imports_campaign_without_category_and_zero_reward_category(self) -> None:
        """Command treats reward category_id=0 as no category."""
        payload: dict[str, Any] = deepcopy(SINGLE_CAMPAIGN_JSON)
        del payload["data"][0]["category"]
        payload["data"][0]["rewards"][0]["category_id"] = 0

        self._run_command(payload)

        campaign: KickDropCampaign = KickDropCampaign.objects.get()
        reward: KickReward = KickReward.objects.get()
        assert campaign.category is None
        assert reward.category is None
        assert KickCategory.objects.count() == 0

    def test_import_is_idempotent(self) -> None:
        """Running the import twice does not duplicate records."""
        self._run_command(SINGLE_CAMPAIGN_JSON)
        self._run_command(SINGLE_CAMPAIGN_JSON)
        assert KickDropCampaign.objects.count() == 1
        assert KickOrganization.objects.count() == 1
        assert KickReward.objects.count() == 1

    def test_reimport_clears_existing_kick_data_before_import(self) -> None:
        """Reimport mode clears existing Kick records before importing."""
        org: KickOrganization = KickOrganization.objects.create(
            kick_id="old-org",
            name="Old Org",
        )
        category: KickCategory = KickCategory.objects.create(
            kick_id=0,
            name="",
        )
        user: KickUser = KickUser.objects.create(
            kick_id=999,
            username="olduser",
        )
        channel: KickChannel = KickChannel.objects.create(
            kick_id=999,
            slug="oldchannel",
            user=user,
        )
        campaign: KickDropCampaign = KickDropCampaign.objects.create(
            kick_id="old-campaign",
            name="Old Campaign",
            organization=org,
            category=category,
            rule_id=1,
            rule_name="Watch to redeem",
        )
        campaign.channels.add(channel)
        KickReward.objects.create(
            kick_id="old-reward",
            name="Old Reward",
            campaign=campaign,
            category=category,
            organization=org,
        )

        stdout, _ = self._run_command(SINGLE_CAMPAIGN_JSON, reimport=True)

        assert "Reimport requested" in stdout
        assert set(KickDropCampaign.objects.values_list("kick_id", flat=True)) == {
            "01KKBNEM8TZG7ASRG42TK7RKRB",
        }
        assert set(KickCategory.objects.values_list("kick_id", flat=True)) == {53}
        assert not KickOrganization.objects.filter(kick_id="old-org").exists()
        assert not KickUser.objects.filter(kick_id=999).exists()
        assert not KickChannel.objects.filter(kick_id=999).exists()
        assert not KickReward.objects.filter(kick_id="old-reward").exists()

    def test_reimport_does_not_clear_existing_data_when_validation_fails(self) -> None:
        """Reimport mode validates the fetched response before deleting records."""
        KickOrganization.objects.create(
            kick_id="kept-org",
            name="Kept Org",
        )

        stdout, stderr = self._run_command({"totally": "wrong"}, reimport=True)

        assert "Reimport requested" not in stdout
        assert "validation failed" in stderr
        assert KickOrganization.objects.filter(kick_id="kept-org").exists()

    def test_http_error_is_handled_gracefully(self) -> None:
        """HTTP error during fetch writes to stderr and does not crash."""
        stdout = StringIO()
        stderr = StringIO()
        with patch(
            "kick.management.commands.import_kick_drops.httpx.get",
            side_effect=httpx.HTTPError("connection refused"),
        ):
            call_command("import_kick_drops", stdout=stdout, stderr=stderr)

        assert "HTTP error" in stderr.getvalue()
        assert KickDropCampaign.objects.count() == 0

    def test_validation_error_is_handled_gracefully(self) -> None:
        """Invalid JSON structure writes to stderr and does not crash."""
        mock_response = MagicMock()
        mock_response.json.return_value = {"totally": "wrong"}
        mock_response.raise_for_status.return_value = None

        stdout = StringIO()
        stderr = StringIO()
        with patch(
            "kick.management.commands.import_kick_drops.httpx.get",
            return_value=mock_response,
        ):
            call_command("import_kick_drops", stdout=stdout, stderr=stderr)

        assert "validation failed" in stderr.getvalue()
        assert KickDropCampaign.objects.count() == 0

    def test_success_message_printed(self) -> None:
        """Success output should report the number of campaigns imported."""
        stdout, _ = self._run_command(SINGLE_CAMPAIGN_JSON)
        assert "1/1" in stdout

    def test_import_queues_image_download(self) -> None:
        """Successful imports should queue missing Kick image downloads."""
        mock_response = MagicMock()
        mock_response.json.return_value = SINGLE_CAMPAIGN_JSON
        mock_response.raise_for_status.return_value = None

        with (
            patch(
                "kick.management.commands.import_kick_drops.httpx.get",
                return_value=mock_response,
            ),
            patch("kick.tasks.download_all_kick_images.delay") as delay_mock,
        ):
            call_command(
                "import_kick_drops",
                stdout=StringIO(),
                stderr=StringIO(),
            )

        delay_mock.assert_called_once_with(force=False)

    def test_import_can_skip_image_download(self) -> None:
        """--skip-image-download should not queue Kick image downloads."""
        mock_response = MagicMock()
        mock_response.json.return_value = SINGLE_CAMPAIGN_JSON
        mock_response.raise_for_status.return_value = None

        with (
            patch(
                "kick.management.commands.import_kick_drops.httpx.get",
                return_value=mock_response,
            ),
            patch("kick.tasks.download_all_kick_images.delay") as delay_mock,
        ):
            call_command(
                "import_kick_drops",
                skip_image_download=True,
                stdout=StringIO(),
                stderr=StringIO(),
            )

        delay_mock.assert_not_called()


# MARK: View tests
class KickDashboardViewTest(TestCase):
    """Tests for the kick dashboard view."""

    def _make_active_campaign(self) -> KickDropCampaign:
        org: KickOrganization = KickOrganization.objects.create(
            kick_id="org-view-1",
            name="Org View",
        )
        cat: KickCategory = KickCategory.objects.create(
            kick_id=200,
            name="View Cat",
            slug="view-cat",
        )
        return KickDropCampaign.objects.create(
            kick_id="camp-view-1",
            name="Active View Campaign",
            status="active",
            starts_at=dt(2020, 1, 1, tzinfo=UTC),
            ends_at=dt(2099, 12, 31, tzinfo=UTC),
            organization=org,
            category=cat,
            rule_id=1,
            rule_name="Watch to redeem",
            is_fully_imported=True,
        )

    def test_dashboard_returns_200(self) -> None:
        """Dashboard view should return HTTP 200 status code."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:dashboard"),
        )
        assert response.status_code == 200

    def test_dashboard_shows_active_campaigns(self) -> None:
        """Active campaigns should be displayed on the dashboard."""
        campaign: KickDropCampaign = self._make_active_campaign()
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:dashboard"),
        )
        assert campaign.name in response.content.decode()

    def test_dashboard_handles_campaign_without_category(self) -> None:
        """Dashboard should render active campaigns with no category."""
        org: KickOrganization = KickOrganization.objects.create(
            kick_id="org-view-no-category",
            name="Org No Category",
        )
        campaign: KickDropCampaign = KickDropCampaign.objects.create(
            kick_id="camp-view-no-category",
            name="Active No Category Campaign",
            status="active",
            starts_at=dt(2020, 1, 1, tzinfo=UTC),
            ends_at=dt(2099, 12, 31, tzinfo=UTC),
            organization=org,
            category=None,
            rule_id=1,
            rule_name="Watch to redeem",
            is_fully_imported=True,
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:dashboard"),
        )

        content: str = response.content.decode()
        assert response.status_code == 200
        assert campaign.name in content
        assert "Unknown game" in content

    def test_dashboard_query_count_stays_flat_with_more_campaigns(self) -> None:
        """Dashboard SELECT query count should stay flat as active campaign count grows."""

        def _create_active_campaign(index: int) -> KickDropCampaign:
            org: KickOrganization = KickOrganization.objects.create(
                kick_id=f"org-qc-{index}",
                name=f"Org QC {index}",
            )
            cat: KickCategory = KickCategory.objects.create(
                kick_id=10000 + index,
                name=f"Cat QC {index}",
                slug=f"cat-qc-{index}",
            )
            campaign: KickDropCampaign = KickDropCampaign.objects.create(
                kick_id=f"camp-qc-{index}",
                name=f"Campaign QC {index}",
                status="active",
                starts_at=dt(2020, 1, 1, tzinfo=UTC),
                ends_at=dt(2099, 12, 31, tzinfo=UTC),
                organization=org,
                category=cat,
                rule_id=1,
                rule_name="Watch to redeem",
                is_fully_imported=True,
            )

            user: KickUser = KickUser.objects.create(
                kick_id=3000000 + index,
                username=f"qcuser{index}",
            )
            channel: KickChannel = KickChannel.objects.create(
                kick_id=2000000 + index,
                slug=f"qc-channel-{index}",
                user=user,
            )
            campaign.channels.add(channel)

            KickReward.objects.create(
                kick_id=f"reward-qc-{index}-a",
                name="Alpha Reward",
                image_url="drops/reward-image/alpha.png",
                required_units=30,
                campaign=campaign,
                category=cat,
                organization=org,
            )
            KickReward.objects.create(
                kick_id=f"reward-qc-{index}-b",
                name="Alpha Reward (Con)",
                image_url="drops/reward-image/alpha-con.png",
                required_units=30,
                campaign=campaign,
                category=cat,
                organization=org,
            )

            return campaign

        def _capture_dashboard_select_count() -> int:
            with CaptureQueriesContext(connection) as queries:
                response: _MonkeyPatchedWSGIResponse = self.client.get(
                    reverse("kick:dashboard"),
                )
                assert response.status_code == 200

            select_queries: list[str] = [
                query_info["sql"]
                for query_info in queries.captured_queries
                if query_info["sql"].lstrip().upper().startswith("SELECT")
            ]
            return len(select_queries)

        _create_active_campaign(1)
        baseline_select_count: int = _capture_dashboard_select_count()

        for i in range(2, 12):
            _create_active_campaign(i)

        scaled_select_count: int = _capture_dashboard_select_count()

        assert scaled_select_count <= baseline_select_count + 2, (
            "Kick dashboard SELECT query count grew with campaign volume; "
            f"possible N+1 regression. baseline={baseline_select_count}, "
            f"scaled={scaled_select_count}"
        )


class KickCampaignListViewTest(TestCase):
    """Tests for the kick campaign list view."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Set up shared test data for campaign list view tests."""
        cls.org: KickOrganization = KickOrganization.objects.create(
            kick_id="org-list",
            name="List Org",
        )
        cls.cat: KickCategory = KickCategory.objects.create(
            kick_id=300,
            name="List Cat",
            slug="list-cat",
        )

    def _make_campaign(
        self,
        kick_id: str,
        name: str,
        status: str = "active",
        *,
        category: KickCategory | None = None,
        organization: KickOrganization | None = None,
    ) -> KickDropCampaign:
        # Set dates so the active/expired filter works correctly
        if status == "active":
            starts_at = dt(2020, 1, 1, tzinfo=UTC)
            ends_at = dt(2099, 12, 31, tzinfo=UTC)
        else:
            starts_at = dt(2020, 1, 1, tzinfo=UTC)
            ends_at = dt(2020, 12, 31, tzinfo=UTC)
        return KickDropCampaign.objects.create(
            kick_id=kick_id,
            name=name,
            status=status,
            starts_at=starts_at,
            ends_at=ends_at,
            organization=organization or self.org,
            category=category or self.cat,
            rule_id=1,
            rule_name="Watch to redeem",
            is_fully_imported=True,
        )

    def test_campaign_list_returns_200(self) -> None:
        """Campaign list view should return HTTP 200 status code."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:campaign_list"),
        )
        assert response.status_code == 200

    def test_campaign_list_page_two_canonical_is_self_referencing(self) -> None:
        """Page 2 should canonicalize to itself instead of page 1."""
        for index in range(101):
            self._make_campaign(
                f"camp-list-page-{index}",
                f"Paged Campaign {index}",
            )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:campaign_list") + "?page=2",
        )

        assert response.status_code == 200
        assert response.context["page_url"] == (
            "https://ttvdrops.org/kick/campaigns/?page=2"
        )

    def test_campaign_list_uses_campaign_image_for_social_preview(self) -> None:
        """List pages should use relevant artwork instead of the generic site logo."""
        KickReward.objects.create(
            kick_id="reward-list-image",
            name="List Image Reward",
            campaign=self._make_campaign("camp-list-image", "List Image Campaign"),
            image_url="https://example.com/kick-list-image.png",
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:campaign_list"),
        )

        assert response.status_code == 200
        assert (
            response.context["page_image"] == "https://example.com/kick-list-image.png"
        )
        schema: dict[str, Any] = json.loads(response.context["schema_data"])
        assert schema["image"]["@type"] == "ImageObject"
        assert schema["primaryImageOfPage"] == schema["image"]

    def test_campaign_list_shows_campaigns(self) -> None:
        """Campaigns should be displayed in the campaign list view."""
        campaign: KickDropCampaign = self._make_campaign("camp-list-1", "List Campaign")
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:campaign_list"),
        )
        assert campaign.name in response.content.decode()

    def test_campaign_list_handles_campaign_without_category(self) -> None:
        """Campaign list should render campaigns with no category."""
        campaign: KickDropCampaign = KickDropCampaign.objects.create(
            kick_id="camp-list-no-category",
            name="List No Category Campaign",
            status="active",
            starts_at=dt(2020, 1, 1, tzinfo=UTC),
            ends_at=dt(2099, 12, 31, tzinfo=UTC),
            organization=self.org,
            category=None,
            rule_id=1,
            rule_name="Watch to redeem",
            is_fully_imported=True,
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:campaign_list"),
        )

        content: str = response.content.decode()
        assert response.status_code == 200
        assert campaign.name in content
        assert "Unknown game" in content

    def test_campaign_list_status_filter(self) -> None:
        """Filtering by status should show only campaigns with that status."""
        active: KickDropCampaign = self._make_campaign(
            "camp-list-a",
            "Active Camp",
            status="active",
        )
        expired: KickDropCampaign = self._make_campaign(
            "camp-list-e",
            "Expired Camp",
            status="expired",
        )
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:campaign_list") + "?status=active",
        )
        content: str = response.content.decode()
        assert active.name in content
        assert expired.name not in content

    def test_campaign_list_search(self) -> None:
        """Searching should match campaign, game, and organization names."""
        searchable_category: KickCategory = KickCategory.objects.create(
            kick_id=301,
            name="Searchable Game",
            slug="searchable-game",
        )
        searchable_org: KickOrganization = KickOrganization.objects.create(
            kick_id="org-searchable",
            name="Searchable Org",
        )
        name_match: KickDropCampaign = self._make_campaign(
            "camp-list-search-name",
            "Searchable Campaign",
        )
        game_match: KickDropCampaign = self._make_campaign(
            "camp-list-search-game",
            "Game Match Campaign",
            category=searchable_category,
        )
        owner_match: KickDropCampaign = self._make_campaign(
            "camp-list-search-owner",
            "Owner Match Campaign",
            organization=searchable_org,
        )
        other: KickDropCampaign = self._make_campaign(
            "camp-list-search-other",
            "Unrelated Campaign",
        )
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:campaign_list") + "?q=Searchable",
        )
        content: str = response.content.decode()
        assert name_match.name in content
        assert game_match.name in content
        assert owner_match.name in content
        assert other.name not in content

    def test_campaign_list_ignores_non_numeric_game_filter(self) -> None:
        """A malformed game filter should be ignored rather than raising."""
        campaign: KickDropCampaign = self._make_campaign(
            "camp-list-invalid-game",
            "Invalid Game Filter Campaign",
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:campaign_list") + "?game=11238)**",
        )

        assert response.status_code == 200
        assert campaign.name in response.content.decode()
        assert not response.context["selected_game"]

    def test_campaign_list_game_filter(self) -> None:
        """A numeric game filter should show only campaigns for that game."""
        matching_category: KickCategory = KickCategory.objects.create(
            kick_id=302,
            name="Matching Game",
            slug="matching-game",
        )
        other_category: KickCategory = KickCategory.objects.create(
            kick_id=303,
            name="Other Game",
            slug="other-game",
        )
        matching: KickDropCampaign = self._make_campaign(
            "camp-list-game-match",
            "Matching Game Campaign",
            category=matching_category,
        )
        other: KickDropCampaign = self._make_campaign(
            "camp-list-game-other",
            "Other Game Campaign",
            category=other_category,
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:campaign_list") + f"?game={matching_category.kick_id}",
        )

        content: str = response.content.decode()
        assert response.status_code == 200
        assert matching.name in content
        assert other.name not in content
        assert response.context["selected_game"] == str(matching_category.kick_id)


class KickCampaignDetailViewTest(TestCase):
    """Tests for the kick campaign detail view."""

    def _make_campaign(self) -> KickDropCampaign:
        """Helper method to create a campaign with related org and category for detail view tests.

        Returns:
            KickDropCampaign: The created campaign instance.
        """
        org: KickOrganization = KickOrganization.objects.create(
            kick_id="org-det-1",
            name="Detail Org",
        )
        cat: KickCategory = KickCategory.objects.create(
            kick_id=400,
            name="Detail Cat",
            slug="detail-cat",
        )
        return KickDropCampaign.objects.create(
            kick_id="camp-det-1",
            name="Detail Campaign",
            organization=org,
            category=cat,
            rule_id=1,
            rule_name="Watch to redeem",
        )

    def test_campaign_detail_returns_200(self) -> None:
        """Campaign detail view should return HTTP 200 status code for existing campaign."""
        campaign: KickDropCampaign = self._make_campaign()
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:campaign_detail", kwargs={"kick_id": campaign.kick_id}),
        )
        assert response.status_code == 200

    def test_campaign_detail_shows_name(self) -> None:
        """Campaign detail view should display the campaign name."""
        campaign: KickDropCampaign = self._make_campaign()
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:campaign_detail", kwargs={"kick_id": campaign.kick_id}),
        )
        assert campaign.name in response.content.decode()

    def test_campaign_detail_handles_campaign_without_category(self) -> None:
        """Campaign detail should render campaigns with no category."""
        org: KickOrganization = KickOrganization.objects.create(
            kick_id="org-det-no-category",
            name="Detail Org No Category",
        )
        campaign: KickDropCampaign = KickDropCampaign.objects.create(
            kick_id="camp-det-no-category",
            name="Detail No Category Campaign",
            organization=org,
            category=None,
            rule_id=1,
            rule_name="Watch to redeem",
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:campaign_detail", kwargs={"kick_id": campaign.kick_id}),
        )

        assert response.status_code == 200
        assert campaign.name in response.content.decode()

    def test_campaign_detail_has_image_metadata(self) -> None:
        """Kick detail schema should expose an attributed preferred image."""
        campaign: KickDropCampaign = self._make_campaign()
        KickReward.objects.create(
            kick_id="reward-image-1",
            name="Image Reward",
            campaign=campaign,
            image_url="https://example.com/kick-reward.png",
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:campaign_detail", kwargs={"kick_id": campaign.kick_id}),
        )

        assert response.status_code == 200
        assert response.context["page_image"] == "https://example.com/kick-reward.png"
        schema: dict[str, Any] = json.loads(response.context["schema_data"])
        assert schema["image"]["@type"] == "ImageObject"
        assert schema["image"]["contentUrl"] == "https://example.com/kick-reward.png"
        assert schema["image"]["creditText"] == "Detail Org"
        assert schema["mainEntityOfPage"]["primaryImageOfPage"] == schema["image"]

    def test_campaign_detail_has_rich_seo(self) -> None:
        """Campaign detail SEO should name the rewards, organizer and dates."""
        campaign: KickDropCampaign = self._make_campaign()
        campaign.starts_at = timezone.now() - timedelta(days=1)
        campaign.ends_at = timezone.now() + timedelta(days=10)
        campaign.save(update_fields=["starts_at", "ends_at"])
        KickReward.objects.create(
            kick_id="reward-seo-1",
            name="Kick Beanie",
            campaign=campaign,
            required_units=120,
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:campaign_detail", kwargs={"kick_id": campaign.kick_id}),
        )

        description: str = response.context["page_description"]
        assert "Kick Beanie" in description
        assert "Detail Org" in description
        assert 120 <= len(description) <= 160
        assert campaign.name in response.context["page_title"]
        assert response.context["page_url"].endswith(
            f"/kick/campaigns/{campaign.kick_id}/",
        )
        assert '"@type": "Event"' in response.context["schema_data"]
        assert response.context["feed_links"]

    def test_campaign_detail_404_for_unknown(self) -> None:
        """Campaign detail view should return HTTP 404 status code for unknown campaign."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:campaign_detail", kwargs={"kick_id": "nonexistent-id"}),
        )
        assert response.status_code == 404

    def test_campaign_detail_shows_kick_alerts_link(self) -> None:
        """Campaign detail should link to the anchored campaign on kick-alerts."""
        campaign: KickDropCampaign = self._make_campaign()
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:campaign_detail", kwargs={"kick_id": campaign.kick_id}),
        )

        assert response.status_code == 200
        content: str = response.content.decode()
        assert '<div class="detail-links-title">Also on</div>' in content
        assert (
            'href="https://kick-alerts.com/en/drops/detail-cat#campaign-camp-det-1"'
            in content
        )
        assert "[kick-alerts]" in content

    def test_campaign_detail_tabs_are_server_rendered_for_no_javascript(
        self,
    ) -> None:
        """JSON tab should be a real link and its panel should render server-side."""
        campaign: KickDropCampaign = self._make_campaign()
        url: str = reverse(
            "kick:campaign_detail",
            kwargs={"kick_id": campaign.kick_id},
        )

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


class KickCategoryListViewTest(TestCase):
    """Tests for the kick category list view."""

    def test_category_list_returns_200(self) -> None:
        """Category list view should return HTTP 200 status code."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:game_list"),
        )
        assert response.status_code == 200

    def test_category_list_shows_categories(self) -> None:
        """Category list view should display the categories."""
        cat: KickCategory = KickCategory.objects.create(
            kick_id=500,
            name="Category View",
            slug="category-view",
        )
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:game_list"),
        )
        assert cat.name in response.content.decode()

    def test_category_list_table_returns_200(self) -> None:
        """List view should render Kick games."""
        cat: KickCategory = KickCategory.objects.create(
            kick_id=501,
            name="Category Table View",
            slug="category-table-view",
        )
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:game_list_table"),
        )

        assert response.status_code == 200
        assert cat.name in response.content.decode()
        assert reverse("kick:game_list") in response.content.decode()


class KickCategoryDetailViewTest(TestCase):
    """Tests for the kick category detail view."""

    def _make_category(self) -> KickCategory:
        org: KickOrganization = KickOrganization.objects.create(
            kick_id="org-catdet-1",
            name="Catdet Org",
        )
        cat: KickCategory = KickCategory.objects.create(
            kick_id=600,
            name="Catdet Cat",
            slug="catdet-cat",
        )
        KickDropCampaign.objects.create(
            kick_id="camp-catdet-1",
            name="Catdet Campaign",
            organization=org,
            category=cat,
            rule_id=1,
            rule_name="Watch to redeem",
        )
        return cat

    def test_category_detail_returns_200(self) -> None:
        """Category detail view should return HTTP 200 status code for existing category."""
        cat: KickCategory = self._make_category()
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:game_detail", kwargs={"kick_id": cat.kick_id}),
        )
        assert response.status_code == 200

    def test_category_detail_shows_name(self) -> None:
        """Category detail view should display the category name."""
        cat: KickCategory = self._make_category()
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:game_detail", kwargs={"kick_id": cat.kick_id}),
        )
        assert cat.name in response.content.decode()

    def test_category_detail_404_for_unknown(self) -> None:
        """Category detail view should return HTTP 404 status code for unknown category."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:game_detail", kwargs={"kick_id": 99999}),
        )
        assert response.status_code == 404

    def test_category_detail_shows_kick_alerts_link(self) -> None:
        """Category detail should show the kick-alerts link under Also on."""
        cat: KickCategory = self._make_category()
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:game_detail", kwargs={"kick_id": cat.kick_id}),
        )

        assert response.status_code == 200
        content: str = response.content.decode()
        assert '<div class="detail-links-title">Also on</div>' in content
        assert 'href="https://kick-alerts.com/en/drops/catdet-cat"' in content
        assert "[kick-alerts]" in content

    def test_category_detail_status_tabs(self) -> None:
        """Status tabs should filter the active, upcoming, and past sections."""
        cat: KickCategory = self._make_category()
        now = timezone.now()
        org = KickOrganization.objects.get(kick_id="org-catdet-1")
        KickDropCampaign.objects.create(
            kick_id="catdet-active",
            name="Active Category Campaign",
            organization=org,
            category=cat,
            starts_at=now - timedelta(hours=1),
            ends_at=now + timedelta(hours=1),
            rule_id=1,
            rule_name="Watch to redeem",
        )
        KickDropCampaign.objects.create(
            kick_id="catdet-expired",
            name="Past Category Campaign",
            organization=org,
            category=cat,
            starts_at=now - timedelta(days=3),
            ends_at=now - timedelta(days=2),
            rule_id=1,
            rule_name="Watch to redeem",
        )
        url = reverse("kick:game_detail", kwargs={"kick_id": cat.kick_id})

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

    def test_category_detail_images_tab_shows_campaign_reward_images(self) -> None:
        """Images tab should show rewards earned from campaigns, not campaign art."""
        cat: KickCategory = self._make_category()
        campaign: KickDropCampaign = KickDropCampaign.objects.get(
            kick_id="camp-catdet-1",
        )
        reward: KickReward = KickReward.objects.create(
            kick_id="reward-catdet-images",
            name="Catdet Reward",
            campaign=campaign,
            image_url="drops/reward-image/catdet.png",
            in_app_reward_type="badge",
        )
        url: str = reverse("kick:game_detail", kwargs={"kick_id": cat.kick_id})

        response: _MonkeyPatchedWSGIResponse = self.client.get(f"{url}?tab=images")

        assert response.status_code == 200
        content: str = response.content.decode()
        assert 'data-tab-name="images"' in content
        assert 'id="images-panel"' in content
        assert "hidden" not in content.split('id="images-panel"', 1)[1].split(">", 1)[0]
        images_panel: str = content.split('id="images-panel"', 1)[1].split(
            'id="json-panel"',
            1,
        )[0]
        reward_url: str = (
            reverse("kick:campaign_detail", args=[campaign.kick_id])
            + f"#reward-{reward.kick_id}"
        )
        assert reward_url in images_panel
        assert "Catdet Reward" in images_panel
        assert "Badge" in images_panel

    def test_category_detail_tabs_are_server_rendered_for_no_javascript(
        self,
    ) -> None:
        """JSON tab should be a real link and its panel should render server-side."""
        cat: KickCategory = self._make_category()
        url: str = reverse("kick:game_detail", kwargs={"kick_id": cat.kick_id})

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


class KickOrganizationListViewTest(TestCase):
    """Tests for the kick organization list view."""

    def test_organization_list_returns_200(self) -> None:
        """Organization list view should return HTTP 200 status code."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:organization_list"),
        )
        assert response.status_code == 200

    def test_organization_list_shows_orgs(self) -> None:
        """Organization list view should display the organizations."""
        org: KickOrganization = KickOrganization.objects.create(
            kick_id="org-list-1",
            name="List Org View",
        )
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:organization_list"),
        )
        assert org.name in response.content.decode()

    def test_organization_list_tabs_are_server_rendered_for_no_javascript(
        self,
    ) -> None:
        """List tab should be a real link and its panel should render server-side."""
        KickOrganization.objects.create(
            kick_id="org-list-tab-1",
            name="List Tab Org",
        )
        url: str = reverse("kick:organization_list")

        response: _MonkeyPatchedWSGIResponse = self.client.get(f"{url}?tab=list")

        assert response.status_code == 200
        content: str = response.content.decode()
        assert 'href="?tab=list"' in content
        cards_markup: str = content.split('id="org-cards-panel"', 1)[1].split(
            ">",
            1,
        )[0]
        list_markup: str = content.split('id="org-list-panel"', 1)[1].split(
            ">",
            1,
        )[0]
        assert "hidden" in cards_markup
        assert "hidden" not in list_markup


class KickOrganizationDetailViewTest(TestCase):
    """Tests for the kick organization detail view."""

    def _make_org(self) -> KickOrganization:
        org: KickOrganization = KickOrganization.objects.create(
            kick_id="org-orgdet-1",
            name="Orgdet Org",
        )
        cat: KickCategory = KickCategory.objects.create(
            kick_id=700,
            name="Orgdet Cat",
            slug="orgdet-cat",
        )
        KickDropCampaign.objects.create(
            kick_id="camp-orgdet-1",
            name="Orgdet Campaign",
            organization=org,
            category=cat,
            rule_id=1,
            rule_name="Watch to redeem",
        )
        return org

    def test_organization_detail_returns_200(self) -> None:
        """Organization detail view should return HTTP 200 status code for existing organization."""
        org: KickOrganization = self._make_org()
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:organization_detail", kwargs={"kick_id": org.kick_id}),
        )
        assert response.status_code == 200

    def test_organization_detail_shows_name(self) -> None:
        """Organization detail view should display the organization name."""
        org: KickOrganization = self._make_org()
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:organization_detail", kwargs={"kick_id": org.kick_id}),
        )
        assert org.name in response.content.decode()

    def test_organization_detail_tabs_are_server_rendered_for_no_javascript(
        self,
    ) -> None:
        """JSON tab should be a real link and its panel should render server-side."""
        org: KickOrganization = self._make_org()
        url: str = reverse(
            "kick:organization_detail",
            kwargs={"kick_id": org.kick_id},
        )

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

    def test_organization_detail_has_rich_seo(self) -> None:
        """Organization detail SEO should summarize its campaigns and rewards."""
        org: KickOrganization = self._make_org()
        campaign: KickDropCampaign = KickDropCampaign.objects.get(
            kick_id="camp-orgdet-1",
        )
        campaign.starts_at = timezone.now() - timedelta(days=1)
        campaign.ends_at = timezone.now() + timedelta(days=10)
        campaign.save(update_fields=["starts_at", "ends_at"])
        KickReward.objects.create(
            kick_id="reward-org-seo-1",
            name="Org Reward",
            campaign=campaign,
            required_units=60,
        )

        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:organization_detail", kwargs={"kick_id": org.kick_id}),
        )

        description: str = response.context["page_description"]
        assert org.name in description
        assert "Org Reward" in description
        assert 120 <= len(description) <= 160
        assert response.context["page_url"].endswith(
            f"/kick/organizations/{org.kick_id}/",
        )
        assert '"@type": "ItemList"' in response.context["schema_data"]

    def test_organization_detail_404_for_unknown(self) -> None:
        """Organization detail view should return HTTP 404 status code for unknown organization."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse(
                "kick:organization_detail",
                kwargs={"kick_id": "nonexistent-org-id"},
            ),
        )
        assert response.status_code == 404

    def test_organization_detail_query_count_stays_flat_with_more_campaigns(
        self,
    ) -> None:
        """Organization detail SELECT query count should stay flat as campaign count grows."""
        org: KickOrganization = KickOrganization.objects.create(
            kick_id="org-orgdet-qc",
            name="Orgdet Query Count",
        )

        def _create_org_campaign(index: int) -> None:
            cat: KickCategory = KickCategory.objects.create(
                kick_id=17000 + index,
                name=f"Orgdet QC Cat {index}",
                slug=f"orgdet-qc-cat-{index}",
            )
            campaign: KickDropCampaign = KickDropCampaign.objects.create(
                kick_id=f"camp-orgdet-qc-{index}",
                name=f"Orgdet QC Campaign {index}",
                status="active",
                starts_at=dt(2020, 1, 1, tzinfo=UTC),
                ends_at=dt(2099, 12, 31, tzinfo=UTC),
                organization=org,
                category=cat,
                rule_id=1,
                rule_name="Watch to redeem",
                is_fully_imported=True,
            )

            user: KickUser = KickUser.objects.create(
                kick_id=3700000 + index,
                username=f"orgdetqcuser{index}",
            )
            channel: KickChannel = KickChannel.objects.create(
                kick_id=2700000 + index,
                slug=f"orgdet-qc-channel-{index}",
                user=user,
            )
            campaign.channels.add(channel)

            KickReward.objects.create(
                kick_id=f"reward-orgdet-qc-{index}-a",
                name="Org Reward",
                image_url="drops/reward-image/org.png",
                required_units=30,
                campaign=campaign,
                category=cat,
                organization=org,
            )
            KickReward.objects.create(
                kick_id=f"reward-orgdet-qc-{index}-b",
                name="Org Reward (Con)",
                image_url="drops/reward-image/org-con.png",
                required_units=30,
                campaign=campaign,
                category=cat,
                organization=org,
            )

        def _capture_org_detail_select_count() -> int:
            with CaptureQueriesContext(connection) as queries:
                response: _MonkeyPatchedWSGIResponse = self.client.get(
                    reverse(
                        "kick:organization_detail",
                        kwargs={"kick_id": org.kick_id},
                    ),
                )
                assert response.status_code == 200

            select_queries: list[str] = [
                query_info["sql"]
                for query_info in queries.captured_queries
                if query_info["sql"].lstrip().upper().startswith("SELECT")
            ]
            return len(select_queries)

        _create_org_campaign(1)
        baseline_select_count: int = _capture_org_detail_select_count()

        for i in range(2, 12):
            _create_org_campaign(i)

        scaled_select_count: int = _capture_org_detail_select_count()

        assert scaled_select_count <= baseline_select_count + 2, (
            "Organization detail SELECT query count grew with campaign volume; "
            f"possible N+1 regression. baseline={baseline_select_count}, "
            f"scaled={scaled_select_count}"
        )


class KickFeedsTest(TestCase):
    """Tests for Kick RSS/Atom/Discord feed endpoints."""

    def setUp(self) -> None:
        """Create a minimal active campaign fixture for feed tests."""
        self.org: KickOrganization = KickOrganization.objects.create(
            kick_id="org-feed-1",
            name="Feed Org",
            logo_url="https://example.com/org-logo.png",
            url="https://example.com/org",
        )
        self.category: KickCategory = KickCategory.objects.create(
            kick_id=123,
            name="Feed Category",
            slug="feed-category",
            image_url="https://example.com/category.png",
        )
        self.campaign: KickDropCampaign = KickDropCampaign.objects.create(
            kick_id="camp-feed-1",
            name="Feed Campaign",
            status="active",
            starts_at=timezone.now() - timedelta(hours=1),
            ends_at=timezone.now() + timedelta(days=1),
            organization=self.org,
            category=self.category,
            url="https://example.com/campaign",
            connect_url="https://example.com/connect",
            rule_id=1,
            rule_name="Watch to redeem",
        )
        self.user: KickUser = KickUser.objects.create(
            kick_id=2001,
            username="feeduser",
        )
        self.channel: KickChannel = KickChannel.objects.create(
            kick_id=2002,
            slug="feedchannel",
            user=self.user,
        )
        self.campaign.channels.add(self.channel)
        KickReward.objects.create(
            kick_id="reward-feed-1",
            name="Feed Reward",
            image_url="https://example.com/reward.png",
            required_units=30,
            campaign=self.campaign,
            category=self.category,
            organization=self.org,
        )

    def test_rss_feed_routes_return_200(self) -> None:
        """Kick RSS feeds should return 200 and browser-friendly content type."""
        urls: list[str] = [
            reverse("kick:campaign_feed"),
            reverse("kick:game_feed"),
            reverse("kick:game_campaign_feed", args=[self.category.kick_id]),
            reverse("kick:organization_feed"),
        ]

        for url in urls:
            response: _MonkeyPatchedWSGIResponse = self.client.get(url)
            assert response.status_code == 200
            assert response["Content-Type"] == "application/xml; charset=utf-8"
            assert response["Content-Disposition"] == "inline"

    def test_all_kick_feed_endpoints_keep_legacy_ids_and_use_new_links(self) -> None:
        """Every Kick RSS/Atom/Discord feed keeps legacy IDs and new-domain links."""
        feed_routes: list[tuple[str, dict[str, int]]] = [
            ("kick:campaign_feed", {}),
            ("kick:game_feed", {}),
            ("kick:game_campaign_feed", {"kick_id": self.category.kick_id}),
            ("kick:category_feed", {}),
            ("kick:category_campaign_feed", {"kick_id": self.category.kick_id}),
            ("kick:organization_feed", {}),
            ("kick:campaign_feed_atom", {}),
            ("kick:game_feed_atom", {}),
            ("kick:game_campaign_feed_atom", {"kick_id": self.category.kick_id}),
            ("kick:category_feed_atom", {}),
            (
                "kick:category_campaign_feed_atom",
                {"kick_id": self.category.kick_id},
            ),
            ("kick:organization_feed_atom", {}),
            ("kick:campaign_feed_discord", {}),
            ("kick:game_feed_discord", {}),
            (
                "kick:game_campaign_feed_discord",
                {"kick_id": self.category.kick_id},
            ),
            ("kick:category_feed_discord", {}),
            (
                "kick:category_campaign_feed_discord",
                {"kick_id": self.category.kick_id},
            ),
            ("kick:organization_feed_discord", {}),
        ]

        for url_name, kwargs in feed_routes:
            url = reverse(url_name, kwargs=kwargs or None)
            response: _MonkeyPatchedWSGIResponse = self.client.get(url)
            assert response.status_code == 200, url_name
            content: str = response.content.decode("utf-8")

            if "/atom/" in url or "/discord/" in url:
                ids: list[str] = re.findall(r"<id>([^<]+)</id>", content)
                assert ids, f"Expected IDs in {url_name}"
                assert all(
                    stable_id.startswith("https://ttvdrops.lovinator.space/")
                    for stable_id in ids
                ), f"Expected legacy IDs in {url_name}, got: {ids}"
                self_tags: list[str] = [
                    tag
                    for tag in re.findall(r"<link\b[^>]*>", content)
                    if 'rel="self"' in tag
                ]
                assert self_tags, f"Expected self link in {url_name}"
                self_links: list[str] = [
                    match.group(1)
                    for tag in self_tags
                    if (match := re.search(r'href="([^"]+)"', tag))
                ]
                assert all(
                    link.startswith("https://ttvdrops.org/") for link in self_links
                ), f"Expected new-domain self link in {url_name}, got: {self_links}"
            else:
                guids: list[str] = re.findall(
                    r"<guid[^>]*>([^<]+)</guid>",
                    content,
                )
                assert guids, f"Expected GUIDs in {url_name}"
                assert all(
                    guid.startswith("https://ttvdrops.lovinator.space/")
                    for guid in guids
                ), f"Expected legacy GUIDs in {url_name}, got: {guids}"
                links: list[str] = re.findall(r"<link>([^<]+)</link>", content)
                assert links, f"Expected links in {url_name}"
                assert not any(
                    link.startswith("https://ttvdrops.lovinator.space")
                    for link in links
                ), f"Expected no legacy links in {url_name}, got: {links}"
                assert any(
                    link.startswith("https://ttvdrops.org/") for link in links
                ), f"Expected new-domain links in {url_name}, got: {links}"

    def test_game_feed_item_description_matches_twitch_layout(self) -> None:
        """Kick game feed items should have a banner and inline details links."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:game_feed"),
        )
        content: str = unescape(response.content.decode("utf-8"))
        game_url: str = reverse("kick:game_detail", args=[self.category.kick_id])
        campaign_feed_url: str = reverse(
            "kick:game_campaign_feed",
            args=[self.category.kick_id],
        )
        assert "Feed Category has been added to ttvdrops.org!" in content
        assert "width='600' height='338'" in content
        assert f"<a href='{game_url}'>[Details]</a>" in content
        assert f"<a href='{campaign_feed_url}'>[RSS feed]</a>" in content
        assert f"<a href='{self.category.kick_url}'>[Kick]</a>" in content

    def test_organization_feed_item_description_matches_twitch_layout(self) -> None:
        """Kick organization feed items should link to the organization page."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("kick:organization_feed"),
        )
        content: str = unescape(response.content.decode("utf-8"))
        organization_url: str = reverse(
            "kick:organization_detail",
            args=[self.org.kick_id],
        )
        assert "New Kick organization added to TTVDrops:" in content
        assert f'href="https://ttvdrops.org{organization_url}"' in content
        assert ">Feed Org</a>" in content
        assert "src='https://example.com/org-logo.png'" in content
        assert "href='https://example.com/org'" in content

    def test_atom_feed_routes_return_200(self) -> None:
        """Kick Atom feeds should return 200 and include Atom XML root."""
        urls: list[str] = [
            reverse("kick:campaign_feed_atom"),
            reverse("kick:game_feed_atom"),
            reverse("kick:game_campaign_feed_atom", args=[self.category.kick_id]),
            reverse("kick:organization_feed_atom"),
        ]

        for url in urls:
            response: _MonkeyPatchedWSGIResponse = self.client.get(url)
            assert response.status_code == 200
            assert response["Content-Type"] == "application/xml; charset=utf-8"
            content: str = response.content.decode("utf-8")
            assert "<feed" in content
            assert "http://www.w3.org/2005/Atom" in content

    def test_discord_feed_routes_return_200(self) -> None:
        """Kick Discord feeds should return 200 and include Atom XML root."""
        urls: list[str] = [
            reverse("kick:campaign_feed_discord"),
            reverse("kick:game_feed_discord"),
            reverse(
                "kick:game_campaign_feed_discord",
                args=[self.category.kick_id],
            ),
            reverse("kick:organization_feed_discord"),
        ]

        for url in urls:
            response: _MonkeyPatchedWSGIResponse = self.client.get(url)
            assert response.status_code == 200
            assert response["Content-Type"] == "application/xml; charset=utf-8"
            content: str = response.content.decode("utf-8")
            assert "<feed" in content
            assert "http://www.w3.org/2005/Atom" in content

    def test_campaign_feeds_can_hide_badges(self) -> None:
        """Kick campaign feeds should support ?hide_badges=1 for badge rewards."""
        KickReward.objects.create(
            kick_id="reward-feed-badge",
            name="Feed Badge",
            required_units=15000,
            in_app_reward_type="badge",
            campaign=self.campaign,
            category=self.category,
            organization=self.org,
        )
        badge_only_campaign: KickDropCampaign = KickDropCampaign.objects.create(
            kick_id="camp-feed-badge-only",
            name="Badge Only Campaign",
            status="active",
            starts_at=timezone.now() - timedelta(hours=1),
            ends_at=timezone.now() + timedelta(days=1),
            organization=self.org,
            category=self.category,
            rule_id=1,
            rule_name="Watch to redeem",
        )
        KickReward.objects.create(
            kick_id="reward-feed-badge-only",
            name="Only Badge",
            required_units=60,
            in_app_reward_type="badge",
            campaign=badge_only_campaign,
            category=self.category,
            organization=self.org,
        )

        urls: list[str] = [
            reverse("kick:campaign_feed"),
            reverse("kick:game_campaign_feed", args=[self.category.kick_id]),
            reverse("kick:campaign_feed_atom"),
            reverse("kick:game_campaign_feed_atom", args=[self.category.kick_id]),
            reverse("kick:campaign_feed_discord"),
            reverse(
                "kick:game_campaign_feed_discord",
                args=[self.category.kick_id],
            ),
        ]

        for url in urls:
            hidden_response: _MonkeyPatchedWSGIResponse = self.client.get(
                url,
                {"hide_badges": "1"},
            )
            assert hidden_response.status_code == 200
            hidden_content: str = hidden_response.content.decode("utf-8")
            assert self.campaign.name in hidden_content
            assert "Feed Reward" in hidden_content
            assert "Feed Badge" not in hidden_content
            assert badge_only_campaign.name not in hidden_content

            default_response: _MonkeyPatchedWSGIResponse = self.client.get(url)
            assert default_response.status_code == 200
            default_content: str = default_response.content.decode("utf-8")
            assert "Feed Badge" in default_content
            assert badge_only_campaign.name in default_content

    def test_discord_campaign_feeds_contain_discord_timestamps(self) -> None:
        """Kick Discord campaign feeds should include escaped Discord relative timestamps."""
        urls: list[str] = [
            reverse("kick:campaign_feed_discord"),
            reverse(
                "kick:game_campaign_feed_discord",
                args=[self.category.kick_id],
            ),
        ]

        for url in urls:
            response: _MonkeyPatchedWSGIResponse = self.client.get(url)
            assert response.status_code == 200
            content: str = response.content.decode("utf-8")
            discord_pattern: re.Pattern[str] = re.compile(r"&amp;lt;t:\d+:R&amp;gt;")
            assert discord_pattern.search(content), (
                f"Expected Discord timestamp in feed {url}, got: {content}"
            )

    def test_discord_timestamp_helper(self) -> None:
        """discord_timestamp helper should return escaped Discord token and handle None."""
        sample_dt: dt = dt(2026, 3, 14, 12, 0, 0, tzinfo=UTC)
        result: str = str(discord_timestamp(sample_dt))
        assert result.startswith("&lt;t:")
        assert result.endswith(":R&gt;")
        assert not str(discord_timestamp(None))


class KickEndpointCoverageTest(TestCase):
    """Endpoint smoke coverage for all Kick routes in kick.urls."""

    def setUp(self) -> None:
        """Create shared fixtures used by detail and feed endpoints."""
        self.org: KickOrganization = KickOrganization.objects.create(
            kick_id="org-endpoint-1",
            name="Endpoint Org",
            logo_url="https://example.com/org-endpoint.png",
        )
        self.category: KickCategory = KickCategory.objects.create(
            kick_id=9123,
            name="Endpoint Category",
            slug="endpoint-category",
            image_url="https://example.com/endpoint-category.png",
        )
        self.campaign: KickDropCampaign = KickDropCampaign.objects.create(
            kick_id="camp-endpoint-1",
            name="Endpoint Campaign",
            status="active",
            starts_at=timezone.now() - timedelta(days=1),
            ends_at=timezone.now() + timedelta(days=1),
            organization=self.org,
            category=self.category,
            connect_url="https://example.com/connect",
            url="https://example.com/campaign",
            rule_id=1,
            rule_name="Watch to redeem",
            is_fully_imported=True,
        )

        user: KickUser = KickUser.objects.create(
            kick_id=5551001,
            username="endpointuser",
        )
        channel: KickChannel = KickChannel.objects.create(
            kick_id=5551002,
            slug="endpointchannel",
            user=user,
        )
        self.campaign.channels.add(channel)

        KickReward.objects.create(
            kick_id="reward-endpoint-1",
            name="Endpoint Reward",
            image_url="drops/reward-image/endpoint.png",
            required_units=20,
            campaign=self.campaign,
            category=self.category,
            organization=self.org,
        )

    def test_all_kick_html_endpoints_return_success(self) -> None:
        """All Kick HTML endpoints should render successfully with populated fixtures."""
        html_routes: list[tuple[str, dict[str, str | int]]] = [
            ("kick:dashboard", {}),
            ("kick:campaign_list", {}),
            ("kick:campaign_detail", {"kick_id": self.campaign.kick_id}),
            ("kick:game_list", {}),
            ("kick:game_detail", {"kick_id": self.category.kick_id}),
            ("kick:category_list", {}),
            ("kick:category_detail", {"kick_id": self.category.kick_id}),
            ("kick:organization_list", {}),
            ("kick:organization_detail", {"kick_id": self.org.kick_id}),
        ]

        for route_name, kwargs in html_routes:
            response: _MonkeyPatchedWSGIResponse = self.client.get(
                reverse(route_name, kwargs=kwargs),
            )
            assert response.status_code == 200, route_name

    def test_all_kick_feed_endpoints_return_success(self) -> None:
        """All Kick RSS/Atom/Discord feed endpoints should return XML responses."""
        feed_routes: list[tuple[str, dict[str, int]]] = [
            ("kick:campaign_feed", {}),
            ("kick:game_feed", {}),
            ("kick:game_campaign_feed", {"kick_id": self.category.kick_id}),
            ("kick:category_feed", {}),
            ("kick:category_campaign_feed", {"kick_id": self.category.kick_id}),
            ("kick:organization_feed", {}),
            ("kick:campaign_feed_atom", {}),
            ("kick:game_feed_atom", {}),
            ("kick:game_campaign_feed_atom", {"kick_id": self.category.kick_id}),
            ("kick:category_feed_atom", {}),
            ("kick:category_campaign_feed_atom", {"kick_id": self.category.kick_id}),
            ("kick:organization_feed_atom", {}),
            ("kick:campaign_feed_discord", {}),
            ("kick:game_feed_discord", {}),
            ("kick:game_campaign_feed_discord", {"kick_id": self.category.kick_id}),
            ("kick:category_feed_discord", {}),
            ("kick:category_campaign_feed_discord", {"kick_id": self.category.kick_id}),
            ("kick:organization_feed_discord", {}),
        ]

        for route_name, kwargs in feed_routes:
            response: _MonkeyPatchedWSGIResponse = self.client.get(
                reverse(route_name, kwargs=kwargs),
            )
            assert response.status_code == 200, route_name
            assert response["Content-Type"] == "application/xml; charset=utf-8"


class KickDropCampaignFullyImportedTest(TestCase):
    """Tests for KickDropCampaign.is_fully_imported field and filtering."""

    def setUp(self) -> None:
        """Create common org and category fixtures for campaign import tests."""
        self.org: KickOrganization = KickOrganization.objects.create(
            kick_id="org-fi",
            name="Org",
        )
        self.cat: KickCategory = KickCategory.objects.create(
            kick_id=1,
            name="Cat",
            slug="cat",
        )

    def test_campaign_not_fully_imported_by_default(self) -> None:
        """By default, a newly created campaign should have is_fully_imported set to False."""
        campaign: KickDropCampaign = KickDropCampaign.objects.create(
            kick_id="camp-fi-1",
            name="Not Imported",
            organization=self.org,
            category=self.cat,
            rule_id=1,
            rule_name="Rule",
        )
        assert campaign.is_fully_imported is False

    def test_campaign_fully_imported_flag(self) -> None:
        """When creating a campaign with is_fully_imported=True, the flag should be set correctly."""
        campaign: KickDropCampaign = KickDropCampaign.objects.create(
            kick_id="camp-fi-2",
            name="Imported",
            organization=self.org,
            category=self.cat,
            rule_id=1,
            rule_name="Rule",
            is_fully_imported=True,
        )
        assert campaign.is_fully_imported is True

    def test_queryset_filters_only_fully_imported(self) -> None:
        """Filtering campaigns by is_fully_imported should return only those with the flag set to True."""
        KickDropCampaign.objects.create(
            kick_id="camp-fi-3",
            name="Not Imported",
            organization=self.org,
            category=self.cat,
            rule_id=1,
            rule_name="Rule",
        )
        imported: KickDropCampaign = KickDropCampaign.objects.create(
            kick_id="camp-fi-4",
            name="Imported",
            organization=self.org,
            category=self.cat,
            rule_id=1,
            rule_name="Rule",
            is_fully_imported=True,
        )
        qs: QuerySet[KickDropCampaign, KickDropCampaign] = (
            KickDropCampaign.objects.filter(is_fully_imported=True)
        )
        assert list(qs) == [imported]

    def test_dashboard_view_only_shows_fully_imported(self) -> None:
        """Dashboard view should only show fully imported and active campaigns."""
        now: dt = timezone.now()

        # Not imported, but active
        KickDropCampaign.objects.create(
            kick_id="camp-fi-5",
            name="Not Imported",
            organization=self.org,
            category=self.cat,
            rule_id=1,
            rule_name="Rule",
            starts_at=now - datetime.timedelta(days=1),
            ends_at=now + datetime.timedelta(days=1),
        )

        # Imported and active
        imported: KickDropCampaign = KickDropCampaign.objects.create(
            kick_id="camp-fi-6",
            name="Imported",
            organization=self.org,
            category=self.cat,
            rule_id=1,
            rule_name="Rule",
            is_fully_imported=True,
            starts_at=now - datetime.timedelta(days=1),
            ends_at=now + datetime.timedelta(days=1),
        )

        client = Client()
        response: _MonkeyPatchedWSGIResponse = client.get(reverse("kick:dashboard"))
        assert response.status_code == 200
        campaigns: QuerySet[KickDropCampaign, KickDropCampaign] = response.context[
            "active_campaigns"
        ]
        assert list(campaigns) == [imported]
