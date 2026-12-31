"""Public URL inventories for drop and reward campaigns."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from django.utils import timezone

from chzzk.models import ChzzkCampaign
from kick.models import KickDropCampaign
from twitch.models import DropCampaign
from twitch.models import Game
from twitch.models import Reward
from twitch.models import RewardCampaign

if TYPE_CHECKING:
    from django.test import Client
    from pytest_django.fixtures import DjangoAssertNumQueries
    from pytest_django.fixtures import Settings

pytestmark = pytest.mark.django_db
BASE = "/api/v1/campaign-urls/"
DETAILS = f"{BASE}details/"
CONNECT = f"{BASE}connect/"
REWARDS = f"{BASE}rewards/"
SHARED = "https://example.com/drops?game=One&event=2#rewards"


def _twitch_drop() -> DropCampaign:
    now = timezone.now()
    return DropCampaign.objects.create(
        twitch_id="t1",
        name="Past drop",
        game=Game.objects.create(twitch_id="g1", name="Game", slug="game"),
        start_at=now - timedelta(days=2),
        end_at=now - timedelta(days=1),
        details_url=f"  {SHARED}  ",
        account_link_url="https://example.com/connect",
        web_url="https://source.example.com/t1",
        image_url="https://example.com/image.jpg",
    )


def _chzzk_drop(number: int, state: str) -> ChzzkCampaign:
    now = timezone.now()
    return ChzzkCampaign.objects.create(
        campaign_no=number,
        title="Chzzk drop",
        state=state,
        start_date=now,
        end_date=now + timedelta(days=1),
        has_ios_based_reward=False,
        drops_campaign_not_started=False,
        pc_link_url=f"https://example.com/{number}",
        mobile_link_url=f"https://m.example.com/{number}",
        account_link_url=f"https://example.com/link/{number}",
    )


def test_details_and_connect_keep_each_source_and_skip_testing(client: Client) -> None:
    _twitch_drop()
    KickDropCampaign.objects.create(
        kick_id="k1",
        name="Kick",
        url=SHARED,
        connect_url=SHARED,
    )
    _chzzk_drop(12, "ACTIVE")
    _chzzk_drop(13, "TESTING")

    details = client.get(DETAILS).json()
    assert details["total"] == 3
    assert [item["url"] for item in details["items"]] == [
        "https://example.com/12",
        SHARED,
        "https://m.example.com/12",
    ]
    assert details["items"][1]["sources"] == [
        {
            "platform": "twitch",
            "kind": "drop_campaign",
            "campaign_id": "t1",
            "field": "details_url",
            "reward_id": None,
        },
        {
            "platform": "kick",
            "kind": "drop_campaign",
            "campaign_id": "k1",
            "field": "url",
            "reward_id": None,
        },
    ]
    assert details["items"][2]["sources"][0]["field"] == "mobile_link_url"

    connect = client.get(CONNECT).json()
    assert connect["total"] == 3
    assert [item["url"] for item in connect["items"]] == [
        "https://example.com/connect",
        SHARED,
        "https://example.com/link/12",
    ]
    assert [item["sources"][0]["campaign_id"] for item in connect["items"]] == [
        "t1",
        "k1",
        "12",
    ]
    assert connect["items"][1]["sources"][0]["field"] == "connect_url"


def test_distinct_query_strings_and_fragments_survive_deduplication(
    client: Client,
) -> None:
    urls = [
        "https://example.com/drops?id=1#about",
        "https://example.com/drops?id=1#rules",
        "https://example.com/drops?id=2#about",
    ]
    for index, url in enumerate([*urls, f" {urls[0]} "]):
        KickDropCampaign.objects.create(kick_id=str(index), name="Kick", url=url)

    data = client.get(DETAILS).json()
    assert [item["url"] for item in data["items"]] == urls
    assert [source["campaign_id"] for source in data["items"][0]["sources"]] == [
        "0",
        "3",
    ]


def test_combined_list_groups_roles_and_tracks_reward_ids(client: Client) -> None:
    _twitch_drop()
    reward_campaign = RewardCampaign.objects.create(
        twitch_id="rc1",
        name="Reward campaign",
        about_url=SHARED,
        external_url="https://example.com/info",
        web_url="https://source.example.com/rc1",
    )
    Reward.objects.create(
        twitch_id="r1",
        reward_campaign=reward_campaign,
        name="Reward",
        redemption_url=SHARED,
    )

    combined = client.get(BASE).json()
    links = {item["url"]: item["sources"] for item in combined["items"]}
    assert combined["total"] == len(links) == 5
    assert set(links) == {
        SHARED,
        "https://example.com/connect",
        "https://example.com/info",
        "https://source.example.com/t1",
        "https://source.example.com/rc1",
    }
    assert [source["field"] for source in links[SHARED]] == [
        "details_url",
        "about_url",
        "redemption_url",
    ]
    rewards = client.get(REWARDS).json()
    assert rewards["total"] == 2
    assert rewards["items"][0]["sources"] == links[SHARED][1:]
    assert links[SHARED][-1] == {
        "platform": "twitch",
        "kind": "reward_campaign",
        "campaign_id": "rc1",
        "field": "redemption_url",
        "reward_id": "r1",
    }
    assert client.get(REWARDS, {"platform": "kick"}).json()["items"] == []


def test_platform_filter_only_reads_requested_links(
    client: Client,
    django_assert_num_queries: DjangoAssertNumQueries,
) -> None:
    _twitch_drop()
    _chzzk_drop(45, "ACTIVE")
    KickDropCampaign.objects.bulk_create([
        KickDropCampaign(
            kick_id=str(index),
            name="Kick",
            url=f"http://example.com/{index}",
        )
        for index in range(501)
    ])
    with django_assert_num_queries(1):
        response = client.get(DETAILS, {"platform": "kick"})
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == len(data["items"]) == 501
    assert all(item["sources"][0]["platform"] == "kick" for item in data["items"])
    with django_assert_num_queries(1):
        urls = client.get(f"{DETAILS}?platform=kick&urls_only").json()
    assert urls == [item["url"] for item in data["items"]]


def test_empty_and_invalid_urls_are_omitted(client: Client) -> None:
    for index, value in enumerate((
        "",
        " \t",
        "/page",
        "ftp://example.com",
        "https://[",
    )):
        KickDropCampaign.objects.create(
            kick_id=str(index),
            name="Kick",
            url=value,
            connect_url=value,
        )
    assert client.get(BASE).json() == {"total": 0, "items": []}
    assert client.get(f"{BASE}?urls_only").json() == []


def test_urls_only_returns_the_same_sorted_urls_without_metadata(
    client: Client,
) -> None:
    _twitch_drop()
    _chzzk_drop(12, "ACTIVE")
    _chzzk_drop(13, "TESTING")
    KickDropCampaign.objects.create(
        kick_id="k1",
        name="Kick",
        url=SHARED,
        connect_url=SHARED,
    )
    campaign = RewardCampaign.objects.create(
        twitch_id="rc1",
        name="Reward campaign",
        about_url=SHARED,
    )
    Reward.objects.create(
        twitch_id="r1",
        name="Reward",
        reward_campaign=campaign,
        redemption_url="https://example.com/redeem",
    )

    for path in (BASE, DETAILS, CONNECT, REWARDS):
        detailed = client.get(path).json()
        expected = [item["url"] for item in detailed["items"]]
        assert expected.count(SHARED) == 1
        assert client.get(f"{path}?urls_only").json() == expected
        assert client.get(path, {"urls_only": "true"}).json() == expected
        assert client.get(path, {"urls_only": "false"}).json() == detailed

    assert client.get(f"{BASE}?platform=kick&urls_only=1").json() == [SHARED]
    assert client.get(f"{REWARDS}?platform=kick&urls_only").json() == []
    assert client.get(f"{DETAILS}?urls_only=invalid").status_code == 422


def test_urls_only_and_detailed_results_cache_separately(
    client: Client,
    settings: Settings,
) -> None:
    settings.PAGE_CACHE_ENABLED = True
    _twitch_drop()
    detailed = client.get(DETAILS).json()
    assert detailed["total"] == 1
    assert client.get(f"{DETAILS}?urls_only").json() == [SHARED]
    cached = client.get(f"{DETAILS}?urls_only=true")
    assert cached["X-Cache"] == "HIT"
    assert cached.json() == [SHARED]
    assert client.get(f"{DETAILS}?urls_only=0").json() == detailed
    assert client.get(f"{DETAILS}?urls_only=invalid").status_code == 422
    assert client.get(DETAILS).json() == detailed


def test_routes_are_read_only_and_documented(client: Client) -> None:
    paths = client.get(reverse("api-v1:openapi-json")).json()["paths"]
    reference = client.get(reverse("core:llms_full_txt")).content.decode()
    for path in (BASE, DETAILS, CONNECT, REWARDS):
        assert set(paths[path]) == {"get"}
        operation = paths[path]["get"]
        assert operation["tags"] == ["campaign-urls"]
        params = {param["name"]: param for param in operation["parameters"]}
        assert params["urls_only"]["schema"]["default"] is False
        content = operation["responses"]["200"]["content"]
        schemas = content["application/json"]["schema"]["anyOf"]
        assert {"type": "array", "items": {"type": "string"}} in schemas
        assert f"`GET {path}`" in reference
        assert client.get(path).json() == {"total": 0, "items": []}
        assert client.get(path, {"platform": "other"}).status_code == 422
        assert client.post(path).status_code == 405


@pytest.mark.django_db(transaction=True)
def test_campaign_changes_refresh_cached_lists(
    client: Client,
    settings: Settings,
) -> None:
    settings.PAGE_CACHE_ENABLED = True
    url = f"{DETAILS}?platform=chzzk"
    assert client.get(url).json()["total"] == 0
    assert client.get(url)["X-Cache"] == "HIT"
    campaign = _chzzk_drop(10, "ACTIVE")
    assert client.get(url).json()["total"] == 2
    assert client.get(DETAILS, {"platform": "kick"}).json()["total"] == 0
    campaign.mobile_link_url = campaign.pc_link_url
    campaign.save(update_fields=["mobile_link_url"])
    updated = client.get(url).json()
    assert updated["total"] == 1
    assert [source["field"] for source in updated["items"][0]["sources"]] == [
        "pc_link_url",
        "mobile_link_url",
    ]
