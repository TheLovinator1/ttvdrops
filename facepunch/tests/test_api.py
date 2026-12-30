"""Public access to the Facepunch archive, summaries and saved captures."""

from __future__ import annotations

import json
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING

import httpx
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from facepunch.capture import PageParser
from facepunch.capture import import_snapshot
from facepunch.display import campaign_summary
from facepunch.http import SITES
from facepunch.models import FacepunchAsset
from facepunch.models import FacepunchSnapshot
from kick.models import KickCategory
from kick.models import KickDropCampaign
from kick.models import KickReward
from twitch.models import DropBenefit
from twitch.models import DropCampaign
from twitch.models import Game

if TYPE_CHECKING:
    from django.test import Client
    from pytest_django.fixtures import Settings

pytestmark = pytest.mark.django_db
BASE = "/api/v1/facepunch/"
HISTORY = f"{BASE}snapshots/"
LATEST = f"{HISTORY}latest/"
CAPTURED = datetime(2026, 12, 24, 19, 30, 45, 584741, tzinfo=UTC)


def _snapshot(platform: str, captured_at: datetime = CAPTURED) -> FacepunchSnapshot:
    page = (
        '<h1 class="event-title">Rustmas</h1>'
        '<div class="stat-box"><b class="stat-number">1,234</b>'
        '<span class="subtitle">Drops Claimed</span></div>'
        '<div class="drop-box"><span class="drop-type">Hammer</span></div>'
    )
    parser = PageParser(SITES[platform])
    parser.feed(page)
    parser.root["summary"] = campaign_summary(parser.root)
    return FacepunchSnapshot.objects.create(
        platform=platform,
        captured_at=captured_at,
        source_url=SITES[platform],
        html=page.encode(),
        content=parser.root,
    )


def test_navigation_and_documented_endpoints(client: Client) -> None:
    snapshot = _snapshot("twitch")
    body = client.get(reverse("core:dashboard")).content.decode()
    other = body.split("<summary>Other</summary>", 1)[1].split("</details>", 1)[0]
    assert f'href="{reverse("facepunch:list")}"' in other
    filtered = client.get("/facepunch/", {"platform": "twitch", "campaign": "a+b"})
    assert (
        f'href="{HISTORY}?platform=twitch&amp;campaign=a%2Bb"'.encode()
        in filtered.content
    )
    capture = client.get(
        snapshot_url := reverse("facepunch:detail", args=[snapshot.pk]),
    )
    assert f'href="{HISTORY}{snapshot.pk}/"'.encode() in capture.content
    assert client.get(LATEST).json()["web_url"] == f"http://testserver{snapshot_url}"
    paths = client.get(reverse("api-v1:openapi-json")).json()["paths"]
    for path in (BASE, HISTORY, LATEST, f"{HISTORY}{{snapshot_id}}/"):
        assert set(paths[path]) == {"get"}
        assert paths[path]["get"]["tags"] == ["facepunch"]


def test_empty_archive_errors_and_validation(client: Client) -> None:
    assert client.get(BASE).json() == {
        "total_snapshots": 0,
        "kick_snapshots": 0,
        "twitch_snapshots": 0,
        "latest_captured_at": None,
        "unique_files": 0,
        "unique_videos": 0,
    }
    assert client.get(HISTORY).json() == {
        "total": 0,
        "page": 1,
        "page_size": 100,
        "items": [],
    }
    assert client.get(LATEST).status_code == 404
    assert client.get(f"{HISTORY}123/").status_code == 404
    assert client.get(LATEST, {"platform": "other"}).status_code == 422
    assert client.get(HISTORY, {"page": "invalid"}).status_code == 422
    assert client.post(HISTORY).status_code == 405


@pytest.mark.django_db(transaction=True)
def test_import_refreshes_cached_history_and_latest(
    client: Client,
    settings: Settings,
) -> None:
    settings.PAGE_CACHE_ENABLED = True
    first = _snapshot("twitch")
    assert client.get(HISTORY).json()["total"] == 1
    url = f"{LATEST}?platform=twitch"
    assert client.get(url).json()["id"] == first.pk
    assert client.get(url)["X-Cache"] == "HIT"
    assert client.get(f"{LATEST}?platform=kick").status_code == 404
    with httpx.Client() as http:
        newest = import_snapshot(
            platform="twitch",
            captured_at=CAPTURED + timedelta(hours=1),
            html=b'<h1 class="event-title">Latest</h1>',
            client=http,
        )
    assert client.get(url).json()["id"] == newest.pk
    assert client.get(HISTORY).json()["total"] == 2


def test_stats_count_stored_files_once_across_captures(client: Client) -> None:
    kick = _snapshot("kick")
    twitch = _snapshot("twitch", CAPTURED - timedelta(hours=1))
    for snapshot in (kick, twitch):
        FacepunchAsset.objects.create(
            snapshot=snapshot,
            url=f"{snapshot.source_url}hammer.mp4",
            file="facepunch/media/hammer.mp4",
            content_type="video/mp4",
        )
    FacepunchAsset.objects.create(
        snapshot=kick,
        url=f"{kick.source_url}styles.css",
        file="facepunch/source/styles.bin",
        content_type="text/css",
    )
    FacepunchAsset.objects.create(
        snapshot=kick,
        url=f"{kick.source_url}missing.mp4",
        content_type="video/mp4",
        error="Could not save /private/cache/file",
    )
    assert client.get(BASE).json() == {
        "total_snapshots": 2,
        "kick_snapshots": 1,
        "twitch_snapshots": 1,
        "latest_captured_at": CAPTURED.isoformat(),
        "unique_files": 2,
        "unique_videos": 1,
    }
    detail = client.get(LATEST)
    assert b"/private/" not in detail.content
    assert b"facepunch/source/" not in detail.content
    video, stylesheet, missing = detail.json()["files"]
    assert video["download"] == "http://testserver/media/facepunch/media/hammer.mp4"
    assert (
        stylesheet["download"]
        == f"http://testserver/facepunch/{kick.pk}/files/{stylesheet['id']}/"
    )
    assert missing["download"] is None


def test_history_pagination_and_legacy_summaries(client: Client) -> None:
    kick = _snapshot("kick")
    twitch = _snapshot("twitch")
    older = _snapshot("twitch", CAPTURED - timedelta(days=1))
    older.content.pop("summary")
    older.save(update_fields=["content"])

    with CaptureQueriesContext(connection) as queries:
        page = client.get(HISTORY, {"page": 0, "page_size": 501}).json()
    # Count, page, two campaign joins, one batch of pre-summary documents.
    assert len(queries) <= 5
    assert page["page"] == 1
    assert page["page_size"] == 500
    assert page["total"] == 3
    assert [row["id"] for row in page["items"]] == [twitch.pk, kick.pk, older.pk]
    assert page["items"][-1]["title"] == "Rustmas"
    assert page["items"][0] == {
        "id": twitch.pk,
        "platform": "twitch",
        "captured_at": CAPTURED.isoformat(),
        "campaign_ids": [],
        "title": "Rustmas",
        "metrics": [{"label": "Drops Claimed", "value": 1234}],
        "web_url": f"http://testserver/facepunch/{twitch.pk}/",
        "api_url": f"http://testserver{HISTORY}{twitch.pk}/",
    }
    second = client.get(HISTORY, {"page": 2, "page_size": 0}).json()
    assert second["page_size"] == 1
    assert second["items"] == [page["items"][1]]
    assert client.get(HISTORY, {"page": 10}).json()["items"] == []
    latest = client.get(LATEST).json()
    assert latest["id"] == twitch.pk
    assert latest["drop_stats"] is None
    reward = latest["campaign"]["groups"][0]["rewards"][0]
    assert reward["claimed"] is None
    assert reward["link"] is None
    assert reward["video_download"] is None
    assert latest == json.loads(b"".join(client.get(f"/facepunch/{twitch.pk}/data/")))


def test_filters_use_platform_campaign_and_reward_ids(client: Client) -> None:
    kick = _snapshot("kick")
    twitch = _snapshot("twitch", CAPTURED - timedelta(hours=1))
    newer = _snapshot("twitch", CAPTURED + timedelta(hours=1))
    kick_campaign = KickDropCampaign.objects.create(
        kick_id="rust-kick",
        name="Rustmas",
        category=KickCategory.objects.create(kick_id=12, name="Rust"),
    )
    twitch_campaign = DropCampaign.objects.create(
        twitch_id="rust-twitch",
        name="Rustmas",
        game=Game.objects.create(twitch_id="rust", display_name="Rust"),
    )
    kick.kick_campaigns.add(kick_campaign)
    kick.kick_rewards.add(
        KickReward.objects.create(
            kick_id="reward",
            name="Hammer",
            campaign=kick_campaign,
        ),
    )
    twitch.twitch_campaigns.add(twitch_campaign)
    twitch.twitch_benefits.add(
        DropBenefit.objects.create(twitch_id="benefit", name="Hammer"),
    )

    for filters, snapshot, campaign_id in (
        ({"platform": "kick"}, kick, "rust-kick"),
        ({"campaign": "rust-kick"}, kick, "rust-kick"),
        ({"campaign": "rust-twitch"}, twitch, "rust-twitch"),
        ({"reward": "reward"}, kick, "rust-kick"),
        ({"platform": "twitch", "benefit": "benefit"}, twitch, "rust-twitch"),
    ):
        result = client.get(HISTORY, filters).json()
        assert result["total"] == 1
        assert result["items"][0]["campaign_ids"] == [campaign_id]
        latest = client.get(LATEST, filters).json()
        assert latest["id"] == snapshot.pk
        assert latest["campaign_ids"] == [campaign_id]
        assert latest == client.get(result["items"][0]["api_url"]).json()
    assert client.get(LATEST, {"platform": "twitch"}).json()["id"] == newer.pk
    wrong_platform = {"platform": "kick", "campaign": "rust-twitch"}
    assert client.get(HISTORY, wrong_platform).json()["total"] == 0
    assert client.get(LATEST, wrong_platform).status_code == 404
