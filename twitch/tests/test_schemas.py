"""Tests for Pydantic schemas used in the import process."""

from typing import TYPE_CHECKING

import pytest

from twitch.schemas import GameSchema
from twitch.schemas import GraphQLResponse
from twitch.schemas import SunkwiBotBadgeSchema
from twitch.schemas import SunkwiBotRewardCampaignSchema

if TYPE_CHECKING:
    from core.types import JsonObject
    from twitch.schemas import DropBenefitSchema
    from twitch.schemas import DropCampaignSchema
    from twitch.schemas import TimeBasedDropSchema


def test_inventory_operation_validation() -> None:
    """Test that the Inventory operation format validates correctly.

    The Inventory operation has a different structure than ViewerDropsDashboard:
    - No 'login' field in currentUser
    - No 'dropCampaigns' field in currentUser
    - Has 'inventory.dropCampaignsInProgress' instead
    - Campaign data has extra fields that are now explicitly defined
    - Game uses 'name' instead of 'displayName'
    - Benefits have 'DropBenefit' as __typename instead of 'Benefit'
    """
    # Minimal valid Inventory operation structure
    payload: JsonObject = {
        "data": {
            "currentUser": {
                "id": "17658559",
                "inventory": {
                    "__typename": "Inventory",
                    "dropCampaignsInProgress": [
                        {
                            "id": "campaign-1",
                            "name": "Test Campaign",
                            "game": {
                                "id": "game-1",
                                "name": "Test Game",
                                "boxArtURL": "https://example.com/boxart.jpg",
                                "__typename": "Game",
                            },
                            "status": "ACTIVE",
                            "startAt": "2025-01-01T00:00:00Z",
                            "endAt": "2025-12-31T23:59:59Z",
                            "detailsURL": "https://example.com/details",
                            "accountLinkURL": "https://example.com/link",
                            "self": {
                                "isAccountConnected": True,
                                "__typename": "DropCampaignSelfEdge",
                            },
                            "imageURL": "https://example.com/image.png",
                            "allow": None,
                            "eventBasedDrops": [],
                            "timeBasedDrops": [
                                {
                                    "id": "drop-1",
                                    "name": "Test Drop",
                                    "requiredMinutesWatched": 60,
                                    "requiredSubs": 0,
                                    "startAt": "2025-01-01T00:00:00Z",
                                    "endAt": "2025-12-31T23:59:59Z",
                                    "benefitEdges": [
                                        {
                                            "benefit": {
                                                "id": "benefit-1",
                                                "name": "Test Benefit",
                                                "imageAssetURL": "https://example.com/benefit.png",
                                                "entitlementLimit": 1,
                                                "isIosAvailable": False,
                                                "distributionType": "DIRECT_ENTITLEMENT",
                                                "__typename": "DropBenefit",
                                            },
                                            "entitlementLimit": 1,
                                            "claimCount": 0,
                                            "__typename": "DropBenefitEdge",
                                        },
                                    ],
                                    "preconditionDrops": None,
                                    "self": {},
                                    "campaign": {},
                                    "localizedContent": {},
                                    "__typename": "TimeBasedDrop",
                                },
                            ],
                            "__typename": "DropCampaign",
                        },
                    ],
                    "gameEventDrops": [],
                },
                "__typename": "User",
            },
        },
        "extensions": {"operationName": "Inventory"},
    }

    # This should not raise ValidationError
    response: GraphQLResponse = GraphQLResponse.model_validate(payload)

    # Verify the structure was parsed correctly
    assert response.data.current_user is not None
    assert response.data.current_user.twitch_id == "17658559"

    # Verify drop_campaigns was normalized from inventory
    assert response.data.current_user.drop_campaigns is not None
    assert len(response.data.current_user.drop_campaigns) == 1

    campaign: DropCampaignSchema = response.data.current_user.drop_campaigns[0]
    assert campaign.name == "Test Campaign"
    assert campaign.game.display_name == "Test Game"
    assert len(campaign.time_based_drops) == 1

    # Verify time-based drops
    first_drop: TimeBasedDropSchema = campaign.time_based_drops[0]
    assert first_drop.name == "Test Drop"
    assert first_drop.required_minutes_watched == 60

    # Verify benefits
    assert len(first_drop.benefit_edges) == 1
    assert first_drop.benefit_edges[0].benefit.name == "Test Benefit"


def test_game_schema_normalizes_twitch_box_art_url() -> None:
    """Ensure Twitch box art URLs are normalized for higher quality."""
    schema: GameSchema = GameSchema.model_validate({
        "id": "65654",
        "displayName": "Test Game",
        "boxArtURL": "https://static-cdn.jtvnw.net/ttv-boxart/65654_IGDB-120x160.jpg",
        "__typename": "Game",
    })

    assert (
        schema.box_art_url == "https://static-cdn.jtvnw.net/ttv-boxart/65654_IGDB.jpg"
    )


def test_viewer_drops_dashboard_operation_still_works() -> None:
    """Test that the original ViewerDropsDashboard format still validates.

    This ensures backward compatibility with the existing import data.
    """
    # Minimal valid ViewerDropsDashboard structure
    payload: JsonObject = {
        "data": {
            "currentUser": {
                "id": "12345",
                "login": "testuser",
                "dropCampaigns": [
                    {
                        "id": "campaign-1",
                        "name": "Test Campaign",
                        "owner": {
                            "id": "org-1",
                            "name": "Test Org",
                            "__typename": "Organization",
                        },
                        "game": {
                            "id": "game-1",
                            "displayName": "Test Game",
                            "boxArtURL": "https://example.com/boxart.jpg",
                            "__typename": "Game",
                        },
                        "status": "ACTIVE",
                        "startAt": "2025-01-01T00:00:00Z",
                        "endAt": "2025-12-31T23:59:59Z",
                        "detailsURL": "https://example.com/details",
                        "accountLinkURL": "https://example.com/link",
                        "self": {
                            "isAccountConnected": True,
                            "__typename": "DropCampaignSelfEdge",
                        },
                        "timeBasedDrops": [],
                        "__typename": "DropCampaign",
                    },
                ],
                "__typename": "User",
            },
        },
        "extensions": {"operationName": "ViewerDropsDashboard"},
    }

    # This should not raise ValidationError
    response: GraphQLResponse = GraphQLResponse.model_validate(payload)

    assert response.data.current_user is not None
    assert response.data.current_user.login == "testuser"

    if response.data.current_user.drop_campaigns is not None:
        assert len(response.data.current_user.drop_campaigns) == 1


def test_graphql_response_with_errors() -> None:
    """Test that GraphQL responses with errors field validate correctly.

    Some API responses include partial data with errors (e.g., service timeouts).
    The schema should accept these responses so they can be processed.
    """
    # Real-world example: Inventory operation with service timeout errors
    payload: JsonObject = {
        "errors": [
            {
                "message": "service timeout",
                "path": [
                    "currentUser",
                    "inventory",
                    "dropCampaignsInProgress",
                    7,
                    "allow",
                    "channels",
                ],
            },
            {
                "message": "service timeout",
                "path": [
                    "currentUser",
                    "inventory",
                    "dropCampaignsInProgress",
                    10,
                    "allow",
                    "channels",
                ],
            },
        ],
        "data": {
            "currentUser": {
                "id": "17658559",
                "inventory": {
                    "__typename": "Inventory",
                    "dropCampaignsInProgress": [
                        {
                            "id": "campaign-1",
                            "name": "Test Campaign",
                            "game": {
                                "id": "game-1",
                                "name": "Test Game",
                                "boxArtURL": "https://example.com/boxart.jpg",
                                "__typename": "Game",
                            },
                            "status": "ACTIVE",
                            "startAt": "2025-01-01T00:00:00Z",
                            "endAt": "2025-12-31T23:59:59Z",
                            "detailsURL": "https://example.com/details",
                            "accountLinkURL": "https://example.com/link",
                            "self": {
                                "isAccountConnected": True,
                                "__typename": "DropCampaignSelfEdge",
                            },
                            "imageURL": "https://example.com/image.png",
                            "allow": None,
                            "eventBasedDrops": [],
                            "timeBasedDrops": [],
                            "__typename": "DropCampaign",
                        },
                    ],
                    "gameEventDrops": [],
                },
                "__typename": "User",
            },
        },
        "extensions": {"operationName": "Inventory"},
    }

    # This should not raise ValidationError even with errors field present
    response: GraphQLResponse = GraphQLResponse.model_validate(payload)

    # Verify the errors were captured
    assert response.errors is not None
    assert len(response.errors) == 2
    assert response.errors[0].message == "service timeout"
    assert response.errors[0].path == [
        "currentUser",
        "inventory",
        "dropCampaignsInProgress",
        7,
        "allow",
        "channels",
    ]

    # Verify the data is still accessible and valid
    assert response.data.current_user is not None
    assert response.data.current_user.twitch_id == "17658559"
    assert response.data.current_user.drop_campaigns is not None
    assert len(response.data.current_user.drop_campaigns) == 1


def test_drop_campaign_details_missing_distribution_type() -> None:
    """Test that DropCampaignDetails operation validates when distributionType is missing.

    Some API responses (e.g., from DropCampaignDetails operation) don't include
    the distributionType field in the benefit object. The schema should handle this
    gracefully by making the field optional.

    This is based on a real-world validation error from file 7720168310842708008.json.
    """
    payload: JsonObject = {
        "data": {
            "user": {
                "id": "58162970",
                "dropCampaign": {
                    "id": "1cf86f25-540f-11ef-90d0-0a58a9feac02",
                    "self": {
                        "isAccountConnected": False,
                        "__typename": "DropCampaignSelfEdge",
                    },
                    "allow": {
                        "channels": [
                            {
                                "id": "182565961",
                                "displayName": "WorldofWarships",
                                "name": "worldofwarships",
                                "__typename": "Channel",
                            },
                        ],
                        "isEnabled": True,
                        "__typename": "DropCampaignACL",
                    },
                    "accountLinkURL": "https://wargaming.net/personal/",
                    "description": "New Drops!",
                    "detailsURL": "https://worldofwarships.eu/news/general-news/stream-rewards-137/",
                    "endAt": "2024-08-21T21:59:59.996Z",
                    "eventBasedDrops": [],
                    "game": {
                        "id": "32502",
                        "slug": "world-of-warships",
                        "displayName": "World of Warships",
                        "__typename": "Game",
                    },
                    "imageURL": "https://static-cdn.jtvnw.net/twitch-quests-assets/CAMPAIGN/51ec1931-6792-4b9f-850a-e6b9c454eefc.png",
                    "name": "Official Channel Weekly Drop",
                    "owner": {
                        "id": "6948a129-2c6d-4d88-9444-6b96918a19f8",
                        "name": "Wargaming",
                        "__typename": "Organization",
                    },
                    "startAt": "2024-08-14T22:00:00Z",
                    "status": "ACTIVE",
                    "timeBasedDrops": [
                        {
                            "id": "79a0a4db-5a4d-11ef-91b7-0a58a9feac02",
                            "requiredSubs": 0,
                            "benefitEdges": [
                                {
                                    "benefit": {
                                        "id": "6948a129-2c6d-4d88-9444-6b96918a19f8_CUSTOM_ID_WOWS_TwitchDrops_1307_250ct",
                                        "createdAt": "2024-08-06T16:03:15.89Z",
                                        "entitlementLimit": 1,
                                        "game": {
                                            "id": "32502",
                                            "name": "World of Warships",
                                            "__typename": "Game",
                                        },
                                        "imageAssetURL": "https://static-cdn.jtvnw.net/twitch-quests-assets/REWARD/a049fb1a-ab63-40e5-9a43-bd6b94e52f36.png",
                                        "isIosAvailable": False,
                                        "name": "13.7 Update: 250 CT",
                                        "ownerOrganization": {
                                            "id": "6948a129-2c6d-4d88-9444-6b96918a19f8",
                                            "name": "Wargaming",
                                            "__typename": "Organization",
                                        },
                                        "__typename": "DropBenefit",
                                    },
                                    "entitlementLimit": 1,
                                    "__typename": "DropBenefitEdge",
                                },
                            ],
                            "endAt": "2024-08-21T21:59:59.996Z",
                            "name": "Week 2: 250 Community Tokens",
                            "preconditionDrops": None,
                            "requiredMinutesWatched": 60,
                            "startAt": "2024-08-14T22:00:00Z",
                            "__typename": "TimeBasedDrop",
                        },
                    ],
                    "__typename": "DropCampaign",
                },
                "__typename": "User",
            },
        },
        "extensions": {
            "durationMilliseconds": 75,
            "operationName": "DropCampaignDetails",
            "requestID": "01J5RDFXF7VMMDWVBZKNZ52ED6",
        },
    }

    # This should not raise ValidationError despite missing distributionType
    response: GraphQLResponse = GraphQLResponse.model_validate(payload)

    # Verify the structure was parsed correctly
    assert response.data.current_user is not None
    assert response.data.current_user.twitch_id == "58162970"

    # Verify drop_campaigns was normalized from dropCampaign (singular)
    assert response.data.current_user.drop_campaigns is not None
    assert len(response.data.current_user.drop_campaigns) == 1

    campaign: DropCampaignSchema = response.data.current_user.drop_campaigns[0]
    assert campaign.name == "Official Channel Weekly Drop"
    assert campaign.game.display_name == "World of Warships"
    assert len(campaign.time_based_drops) == 1

    # Verify time-based drops
    first_drop: TimeBasedDropSchema = campaign.time_based_drops[0]
    assert first_drop.name == "Week 2: 250 Community Tokens"
    assert first_drop.required_minutes_watched == 60

    # Verify benefits - distributionType should be None since it was missing
    assert len(first_drop.benefit_edges) == 1
    benefit: DropBenefitSchema = first_drop.benefit_edges[0].benefit
    assert benefit.name == "13.7 Update: 250 CT"
    assert (
        benefit.distribution_type is None
    )  # This field was missing in the API response


def test_reward_campaigns_available_to_user() -> None:
    """Test that rewardCampaignsAvailableToUser field validates correctly.

    The ViewerDropsDashboard operation can include reward campaigns (Quest rewards)
    alongside drop campaigns. This test verifies that the schema properly handles
    this additional data.
    """
    payload: JsonObject = {
        "data": {
            "currentUser": {
                "id": "58162970",
                "login": "lovibot",
                "dropCampaigns": [],
                "__typename": "User",
            },
            "rewardCampaignsAvailableToUser": [
                {
                    "id": "dc4ff0b4-4de0-11ef-9ec3-621fb0811846",
                    "name": "Buy 1 new sub, get 3 months of Apple TV+",
                    "brand": "Apple TV+",
                    "startsAt": "2024-07-30T19:00:00Z",
                    "endsAt": "2024-08-19T19:00:00Z",
                    "status": "UNKNOWN",
                    "summary": "Get 3 months of Apple TV+",
                    "instructions": "",
                    "externalURL": "https://tv.apple.com/includes/commerce/redeem/code-entry",
                    "rewardValueURLParam": "",
                    "aboutURL": "https://blog.twitch.tv/2024/07/26/sub-and-get-apple-tv/",
                    "isSitewide": True,
                    "game": None,
                    "unlockRequirements": {
                        "subsGoal": 1,
                        "minuteWatchedGoal": 0,
                        "__typename": "QuestRewardUnlockRequirements",
                    },
                    "image": {
                        "image1xURL": "https://static-cdn.jtvnw.net/twitch-quests-assets/CAMPAIGN/quests_appletv_q3_2024/apple_150x200.png",
                        "__typename": "RewardCampaignImageSet",
                    },
                    "rewards": [
                        {
                            "id": "dc2e9810-4de0-11ef-9ec3-621fb0811846",
                            "name": "3 months of Apple TV+",
                            "bannerImage": {
                                "image1xURL": "https://static-cdn.jtvnw.net/twitch-quests-assets/CAMPAIGN/quests_appletv_q3_2024/apple_200x200.png",
                                "__typename": "RewardCampaignImageSet",
                            },
                            "thumbnailImage": {
                                "image1xURL": "https://static-cdn.jtvnw.net/twitch-quests-assets/CAMPAIGN/quests_appletv_q3_2024/apple_200x200.png",
                                "__typename": "RewardCampaignImageSet",
                            },
                            "earnableUntil": "2024-08-19T19:00:00Z",
                            "redemptionInstructions": "",
                            "redemptionURL": "https://tv.apple.com/includes/commerce/redeem/code-entry",
                            "__typename": "Reward",
                        },
                    ],
                    "__typename": "RewardCampaign",
                },
            ],
        },
        "extensions": {"operationName": "ViewerDropsDashboard"},
    }

    # This should not raise ValidationError
    response: GraphQLResponse = GraphQLResponse.model_validate(payload)

    # Verify the reward campaigns were parsed correctly
    assert response.data.reward_campaigns_available_to_user is not None
    assert len(response.data.reward_campaigns_available_to_user) == 1

    reward_campaign = response.data.reward_campaigns_available_to_user[0]
    assert reward_campaign.twitch_id == "dc4ff0b4-4de0-11ef-9ec3-621fb0811846"
    assert reward_campaign.name == "Buy 1 new sub, get 3 months of Apple TV+"
    assert reward_campaign.brand == "Apple TV+"
    assert reward_campaign.is_sitewide is True
    assert reward_campaign.game is None

    # Verify unlock requirements
    assert reward_campaign.unlock_requirements is not None
    assert reward_campaign.unlock_requirements.subs_goal == 1
    assert reward_campaign.unlock_requirements.minute_watched_goal == 0

    # Verify image
    assert reward_campaign.image is not None
    assert (
        reward_campaign.image.image1x_url
        == "https://static-cdn.jtvnw.net/twitch-quests-assets/CAMPAIGN/quests_appletv_q3_2024/apple_150x200.png"
    )

    # Verify rewards
    assert len(reward_campaign.rewards) == 1
    reward = reward_campaign.rewards[0]
    assert reward.twitch_id == "dc2e9810-4de0-11ef-9ec3-621fb0811846"
    assert reward.name == "3 months of Apple TV+"
    assert reward.banner_image is not None
    assert reward.thumbnail_image is not None


def test_sunkwibot_reward_campaign_accepts_live_channels() -> None:
    """SunkwiBOT campaigns may include live channel snapshots and their timestamp."""
    campaign = SunkwiBotRewardCampaignSchema.model_validate({
        "aboutURL": "https://example.com/about",
        "brand": "Example",
        "changedAt": "2026-12-07T18:11:02.334Z",
        "endsAt": "2026-12-01T07:59:59.999Z",
        "externalURL": "https://example.com/redeem",
        "id": "campaign-1",
        "instructions": "",
        "isSitewide": True,
        "liveChannels": [
            {
                "displayName": "ExampleStreamer",
                "dropsEnabled": True,
                "gameId": "123",
                "gameName": "Example Game",
                "id": "456",
                "login": "examplestreamer",
                "profileImageUrl": None,
                "streamId": "789",
                "viewers": 1234,
            },
        ],
        "liveChannelsReadAt": "2026-11-29T18:54:26.633Z",
        "name": "Example Campaign",
        "rewards": [],
        "rewardValueURLParam": "",
        "startsAt": "2026-11-01T00:00:00Z",
        "status": "ACTIVE",
        "summary": "Example summary",
        "unlockRequirements": {
            "eventTriggerGoal": 0,
            "minuteWatchedGoal": 60,
            "subsGoal": 0,
            "turboSubsGoal": 0,
        },
        "version": 1,
    })

    assert campaign.changed_at == "2026-12-07T18:11:02.334Z"
    assert campaign.version == 1

    assert campaign.live_channels_read_at == "2026-11-29T18:54:26.633Z"
    assert len(campaign.live_channels) == 1
    live_channel = campaign.live_channels[0]
    assert live_channel.twitch_id == "456"
    assert live_channel.display_name == "ExampleStreamer"
    assert live_channel.viewers == 1234
    assert campaign.unlock_requirements is not None
    assert campaign.unlock_requirements.event_trigger_goal == 0
    assert campaign.unlock_requirements.turbo_subs_goal == 0


def test_sunkwibot_badge_availability_accepts_rarity() -> None:
    """Badge availability snapshots may include a nullable rarity field."""
    badge = SunkwiBotBadgeSchema.model_validate({
        "availability": {
            "cost": "PAID",
            "endAt": "2026-12-19T07:59:59.999Z",
            "event": {"title": "2026 GTWS Finals"},
            "evolvesFrom": None,
            "objectives": ["Subscribe to an eligible channel"],
            "rarity": None,
            "removedAt": None,
            "startAt": "2026-12-05T08:00:00.000Z",
            "status": "EXPIRED",
            "watch": None,
        },
        "changedAt": "2026-12-05T08:00:01.000Z",
        "description": "A badge.",
        "firstSeenAt": "2026-12-05T08:00:00.000Z",
        "imageUrl1x": "https://example.com/1x.png",
        "imageUrl2x": "https://example.com/2x.png",
        "imageUrl4x": "https://example.com/4x.png",
        "requirement": None,
        "setId": "gtws",
        "title": "GTWS Badge",
        "versionId": "1",
    })

    assert badge.availability is not None
    assert badge.availability.rarity is None


def test_sunkwibot_badge_availability_accepts_rarity_details() -> None:
    """Badge availability rarity objects should validate and preserve fields."""
    badge = SunkwiBotBadgeSchema.model_validate({
        "availability": {
            "cost": "FREE",
            "endAt": None,
            "event": None,
            "evolvesFrom": None,
            "objectives": [],
            "rarity": {
                "tier": "RARE",
                "rank": 12,
                "percentile": 3.4,
                "activeWearers": 5678,
            },
            "removedAt": None,
            "startAt": None,
            "status": "PERMANENT",
            "watch": None,
        },
        "changedAt": None,
        "description": "A badge.",
        "firstSeenAt": None,
        "imageUrl1x": "https://example.com/1x.png",
        "imageUrl2x": "https://example.com/2x.png",
        "imageUrl4x": "https://example.com/4x.png",
        "requirement": None,
        "setId": "rare",
        "title": "Rare Badge",
        "versionId": "1",
    })

    assert badge.availability is not None
    assert badge.availability.rarity is not None
    assert badge.availability.rarity.tier == "RARE"
    assert badge.availability.rarity.rank == 12
    assert badge.availability.rarity.percentile == pytest.approx(3.4)
    assert badge.availability.rarity.active_wearers == 5678


def test_sunkwibot_reward_campaign_accepts_new_flat_format() -> None:
    """Newer rewards.json snapshots use camelCase Url fields and flat rewards."""
    campaign = SunkwiBotRewardCampaignSchema.model_validate({
        "aboutUrl": "https://example.com/redeem",
        "brand": "Mojang",
        "changedAt": "2026-12-01T17:00:01.454Z",
        "endAt": "2026-12-15T05:59:59.999Z",
        "externalUrl": "https://example.com/redeem",
        "firstSeenAt": "2026-12-01T17:00:01.454Z",
        "game": {"id": "27471", "name": "Minecraft"},
        "groups": [
            {
                "categories": [{"id": "27471", "name": "Minecraft"}],
                "id": "group-1",
                "repeat": None,
                "requirement": {
                    "requiredEvents": 0,
                    "requiredMinutes": 5,
                    "requiredSubs": 0,
                    "requiredTurboSubs": 0,
                },
                "rewardIds": ["reward-1"],
            },
        ],
        "id": "reward-campaign-2",
        "imageUrl": "https://example.com/reward-campaign.png",
        "instructions": "",
        "isSitewide": False,
        "name": "Tubbo's WatchTime",
        "redemptionUrlParam": "code",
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
                "id": "reward-1",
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
    })

    assert campaign.twitch_id == "reward-campaign-2"
    assert campaign.about_url == "https://example.com/redeem"
    assert campaign.external_url == "https://example.com/redeem"
    assert campaign.starts_at == "2026-12-01T17:00:00.000Z"
    assert campaign.ends_at == "2026-12-15T05:59:59.999Z"
    assert campaign.reward_value_url_param == "code"
    assert campaign.reward_groups is not None
    assert len(campaign.reward_groups) == 1
    assert campaign.image is not None
    assert campaign.image.image1x_url == "https://example.com/reward-campaign.png"
    assert campaign.unlock_requirements is not None
    assert campaign.unlock_requirements.minute_watched_goal == 5
    assert campaign.unlock_requirements.subs_goal == 0
    assert campaign.unlock_requirements.event_trigger_goal is None
    assert campaign.unlock_requirements.turbo_subs_goal is None

    assert len(campaign.rewards) == 1
    reward = campaign.rewards[0]
    assert reward.twitch_id == "reward-1"
    assert reward.banner_image is not None
    assert reward.banner_image.image1x_url == "https://example.com/banner.png"
    assert reward.thumbnail_image is not None
    assert reward.thumbnail_image.image1x_url == "https://example.com/thumbnail.png"
    assert reward.redemption_url == "https://example.com/redeem/cape"
