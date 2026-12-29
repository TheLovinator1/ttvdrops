from __future__ import annotations

from datetime import UTC
from datetime import datetime
from datetime import timedelta

from django.test import TestCase
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from chzzk.models import ChzzkCampaign
from kick.models import KickDropCampaign
from kick.models import KickOrganization
from twitch.models import DropCampaign
from twitch.models import Game
from twitch.models import RewardCampaign


class LatestDropApiTest(TestCase):
    """Tests for the cross-platform latest drop endpoint."""

    url = reverse("api-v1:latest-drop")

    def _twitch_campaign(self, twitch_id: str, added_at: datetime) -> DropCampaign:
        game = Game.objects.create(
            twitch_id=f"game-{twitch_id}",
            slug=f"game-{twitch_id}",
            name=f"Game {twitch_id}",
            display_name=f"Game {twitch_id}",
        )
        campaign = DropCampaign.objects.create(
            twitch_id=twitch_id,
            name=f"Twitch {twitch_id}",
            game=game,
            start_at=added_at,
            end_at=added_at + timedelta(days=1),
        )
        DropCampaign.objects.filter(pk=campaign.pk).update(added_at=added_at)
        campaign.refresh_from_db()
        return campaign

    def _kick_campaign(self, kick_id: str, added_at: datetime) -> KickDropCampaign:
        organization = KickOrganization.objects.create(
            kick_id=f"org-{kick_id}",
            name=f"Org {kick_id}",
        )
        campaign = KickDropCampaign.objects.create(
            kick_id=kick_id,
            name=f"Kick {kick_id}",
            organization=organization,
            starts_at=added_at,
            ends_at=added_at + timedelta(days=1),
        )
        KickDropCampaign.objects.filter(pk=campaign.pk).update(added_at=added_at)
        campaign.refresh_from_db()
        return campaign

    def _chzzk_campaign(self, campaign_no: int, scraped_at: datetime) -> ChzzkCampaign:
        return ChzzkCampaign.objects.create(
            campaign_no=campaign_no,
            title=f"Chzzk {campaign_no}",
            description="Chzzk campaign",
            category_type="game",
            category_id="1",
            category_value="Chzzk Game",
            service_id="chzzk",
            state="ACTIVE",
            start_date=scraped_at,
            end_date=scraped_at + timedelta(days=1),
            has_ios_based_reward=False,
            drops_campaign_not_started=False,
            source_api="test",
            scraped_at=scraped_at,
        )

    def test_returns_latest_campaign_across_platforms(self) -> None:
        """The newest added campaign wins regardless of platform."""
        now = timezone.now()
        self._twitch_campaign("twitch-old", now - timedelta(hours=2))
        kick = self._kick_campaign("kick-latest", now - timedelta(hours=1))
        self._chzzk_campaign(123, now - timedelta(hours=3))

        response = self.client.get(self.url)

        assert response.status_code == 200
        data = response.json()
        assert data["platform"] == "kick"
        assert data["kind"] == "drop_campaign"
        assert data["id"] == kick.kick_id
        assert data["name"] == "Kick kick-latest"
        expected_added_at = (
            kick.added_at
            .astimezone(UTC)
            .isoformat()
            .replace(
                "+00:00",
                "Z",
            )
        )
        assert data["added_at"] == expected_added_at
        assert data["url"].endswith(
            reverse("kick:campaign_detail", args=[kick.kick_id]),
        )

    def test_returns_chzzk_campaign_as_latest(self) -> None:
        """Chzzk campaigns use their scrape time as added_at."""
        now = timezone.now()
        self._twitch_campaign("twitch-old", now - timedelta(hours=2))
        chzzk = self._chzzk_campaign(456, now)

        response = self.client.get(self.url)

        assert response.status_code == 200
        data = response.json()
        assert data["platform"] == "chzzk"
        assert data["id"] == "456"
        assert data["name"] == "Chzzk 456"
        assert data["added_at"] == chzzk.scraped_at.astimezone(UTC).isoformat().replace(
            "+00:00",
            "Z",
        )

    def test_returns_twitch_reward_campaign_as_latest(self) -> None:
        """Twitch reward campaigns are included alongside drop campaigns."""
        now = timezone.now()
        self._twitch_campaign("twitch-old", now - timedelta(hours=2))
        reward = RewardCampaign.objects.create(
            twitch_id="reward-latest",
            name="Reward Latest",
            brand="Brand",
            starts_at=now,
            ends_at=now + timedelta(days=1),
        )
        RewardCampaign.objects.filter(pk=reward.pk).update(
            added_at=now
            + timedelta(
                minutes=1,
            ),
        )

        response = self.client.get(self.url)

        assert response.status_code == 200
        data = response.json()
        assert data["platform"] == "twitch"
        assert data["kind"] == "reward_campaign"
        assert data["id"] == "reward-latest"

    def test_filters_by_platform(self) -> None:
        """The platform query parameter narrows candidates to one platform."""
        now = timezone.now()
        twitch = self._twitch_campaign("twitch-latest", now)
        self._kick_campaign("kick-old", now - timedelta(hours=1))

        response = self.client.get(self.url, {"platform": "kick"})

        assert response.status_code == 200
        assert response.json()["id"] == "kick-old"

        response = self.client.get(self.url, {"platform": "twitch"})

        assert response.status_code == 200
        assert response.json()["id"] == twitch.twitch_id

    def test_returns_404_when_no_campaigns_exist(self) -> None:
        """An empty archive returns 404 for the latest drop."""
        response = self.client.get(self.url)

        assert response.status_code == 404

    def test_accepts_trailing_slash_route(self) -> None:
        """The endpoint is exposed under the documented path."""
        assert self.url == "/api/v1/latest-drop/"

    def test_head_returns_headers_without_body(self) -> None:
        """HEAD lets clients check the latest drop without downloading JSON."""
        self._twitch_campaign("twitch-head", timezone.now())

        response = self.client.head(self.url)

        assert response.status_code == 200
        assert response.content == b""
        assert response["ETag"].startswith('"')
        assert response["Last-Modified"]
        assert response["Cache-Control"] == "public, max-age=60"
        assert response["Content-Type"].startswith("application/json")

    def test_conditional_get_returns_not_modified(self) -> None:
        """ETag and Last-Modified allow bandwidth-free revalidation."""
        self._twitch_campaign("twitch-etag", timezone.now())

        first = self.client.get(self.url)
        etag = first["ETag"]
        last_modified = first["Last-Modified"]

        by_etag = self.client.get(self.url, headers={"if-none-match": etag})
        assert by_etag.status_code == 304
        assert by_etag.content == b""
        assert by_etag["ETag"] == etag

        by_date = self.client.get(
            self.url,
            headers={"if-modified-since": last_modified},
        )
        assert by_date.status_code == 304
        assert by_date.content == b""

        head = self.client.head(self.url, headers={"if-none-match": etag})
        assert head.status_code == 304
        assert head.content == b""

    def test_conditional_get_returns_new_body_when_changed(self) -> None:
        """A stale ETag or date receives the updated latest drop."""
        self._twitch_campaign("twitch-old", timezone.now())
        first = self.client.get(self.url)
        old_etag = first["ETag"]

        self._kick_campaign(
            "kick-new",
            timezone.now() + timedelta(hours=1),
        )
        updated = self.client.get(self.url, headers={"if-none-match": old_etag})

        assert updated.status_code == 200
        assert updated.json()["id"] == "kick-new"
        assert updated["ETag"] != old_etag

    @override_settings(PAGE_CACHE_ENABLED=True)
    def test_conditional_get_works_with_page_cache(self) -> None:
        """Cached GET responses still honor If-None-Match."""
        self._twitch_campaign("twitch-cached", timezone.now())

        first = self.client.get(self.url)
        assert first.status_code == 200
        assert first["ETag"]

        cached = self.client.get(self.url)
        assert cached.status_code == 200
        assert cached["X-Cache"] == "HIT"

        not_modified = self.client.get(
            self.url,
            headers={"if-none-match": cached["ETag"]},
        )
        assert not_modified.status_code == 304
        assert not_modified.content == b""
