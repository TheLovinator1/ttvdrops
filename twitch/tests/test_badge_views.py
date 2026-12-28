"""Tests for chat badge views."""

from typing import TYPE_CHECKING

import pytest
from django.urls import reverse

from twitch.models import ChatBadge
from twitch.models import ChatBadgeSet

if TYPE_CHECKING:
    from django.test import Client


@pytest.mark.django_db
class TestBadgeListView:
    """Tests for the badge list view."""

    def test_badge_list_empty(self, client: Client) -> None:
        """Test badge list view with no badges."""
        response = client.get(reverse("twitch:badge_list"))
        assert response.status_code == 200
        assert "No badges found" in response.content.decode()

    def test_badge_list_displays_badges_as_boxes(self, client: Client) -> None:
        """Each badge is shown as a box with its title."""
        badge_set1 = ChatBadgeSet.objects.create(set_id="vip")
        badge_set2 = ChatBadgeSet.objects.create(set_id="subscriber")
        ChatBadge.objects.create(
            badge_set=badge_set1,
            badge_id="1",
            image_url_1x="https://example.com/1x.png",
            image_url_2x="https://example.com/2x.png",
            image_url_4x="https://example.com/4x.png",
            title="VIP Badge",
            description="VIP",
        )
        ChatBadge.objects.create(
            badge_set=badge_set2,
            badge_id="1",
            image_url_1x="https://example.com/1x.png",
            image_url_2x="https://example.com/2x.png",
            image_url_4x="https://example.com/4x.png",
            title="Subscriber",
            description="Subscriber badge",
        )

        response = client.get(reverse("twitch:badge_list"))
        assert response.status_code == 200
        content = response.content.decode()

        assert "VIP Badge" in content
        assert "Subscriber" in content
        assert ":VIP Badge:" not in content
        assert ":Subscriber:" not in content
        assert content.count('class="badge-card"') == 2

    def test_badge_list_displays_badge_count(self, client: Client) -> None:
        """Test that badge count is displayed."""
        badge_set = ChatBadgeSet.objects.create(set_id="bits")
        ChatBadge.objects.create(
            badge_set=badge_set,
            badge_id="1",
            image_url_1x="https://example.com/1x.png",
            image_url_2x="https://example.com/2x.png",
            image_url_4x="https://example.com/4x.png",
            title="Bits 1",
            description="1 Bit",
        )
        ChatBadge.objects.create(
            badge_set=badge_set,
            badge_id="100",
            image_url_1x="https://example.com/1x.png",
            image_url_2x="https://example.com/2x.png",
            image_url_4x="https://example.com/4x.png",
            title="Bits 100",
            description="100 Bits",
        )

        response = client.get(reverse("twitch:badge_list"))
        assert response.status_code == 200
        content = response.content.decode()

        assert "2 badges" in content
        assert "Bits 1" in content
        assert "Bits 100" in content


@pytest.mark.django_db
class TestBadgeSetDetailView:
    """Tests for the badge set detail view."""

    def test_badge_set_detail_not_found(self, client: Client) -> None:
        """Test 404 when badge set doesn't exist."""
        response = client.get(
            reverse("twitch:badge_set_detail", kwargs={"set_id": "nonexistent"}),
        )
        assert response.status_code == 404

    def test_badge_set_detail_displays_badges(self, client: Client) -> None:
        """Test that badge versions are displayed."""
        badge_set = ChatBadgeSet.objects.create(set_id="moderator")
        badge = ChatBadge.objects.create(
            badge_set=badge_set,
            badge_id="1",
            image_url_1x="https://example.com/1x.png",
            image_url_2x="https://example.com/2x.png",
            image_url_4x="https://example.com/4x.png",
            title="Moderator",
            description="Channel Moderator",
            click_action="visit_url",
            click_url="https://help.twitch.tv",
        )

        response = client.get(
            reverse("twitch:badge_set_detail", kwargs={"set_id": "moderator"}),
        )
        assert response.status_code == 200
        content = response.content.decode()

        assert badge.title in content
        assert badge.description in content
        assert badge.badge_id in content
        assert badge.image_url_4x in content
        assert "Rarity" not in content

    def test_badge_set_detail_displays_metadata(self, client: Client) -> None:
        """Test that badge set metadata is displayed."""
        badge_set = ChatBadgeSet.objects.create(set_id="vip")
        ChatBadge.objects.create(
            badge_set=badge_set,
            badge_id="1",
            image_url_1x="https://example.com/1x.png",
            image_url_2x="https://example.com/2x.png",
            image_url_4x="https://example.com/4x.png",
            title="VIP",
            description="VIP Badge",
        )

        response = client.get(
            reverse("twitch:badge_set_detail", kwargs={"set_id": "vip"}),
        )
        assert response.status_code == 200
        content = response.content.decode()

        assert "vip" in content
        assert "1" in content

    def test_badge_set_detail_json_data(self, client: Client) -> None:
        """Test that JSON data is displayed."""
        badge_set = ChatBadgeSet.objects.create(set_id="test_set")
        ChatBadge.objects.create(
            badge_set=badge_set,
            badge_id="1",
            image_url_1x="https://example.com/1x.png",
            image_url_2x="https://example.com/2x.png",
            image_url_4x="https://example.com/4x.png",
            title="Test",
            description="Test Badge",
        )

        response = client.get(
            reverse("twitch:badge_set_detail", kwargs={"set_id": "test_set"}),
        )
        assert response.status_code == 200
        content = response.content.decode()

        assert "test_set" in content


@pytest.mark.django_db
class TestBadgeSearch:
    """Tests for badge search functionality."""

    def test_search_finds_badge_sets(self, client: Client) -> None:
        """Test that search finds badge sets."""
        ChatBadgeSet.objects.create(set_id="vip")
        ChatBadgeSet.objects.create(set_id="subscriber")

        response = client.get(reverse("core:search"), {"q": "vip"})
        assert response.status_code == 200
        content = response.content.decode()

        assert "Badge Sets" in content
        assert "vip" in content

    def test_search_finds_badges_by_title(self, client: Client) -> None:
        """Test that search finds badges by title."""
        badge_set = ChatBadgeSet.objects.create(set_id="test")
        ChatBadge.objects.create(
            badge_set=badge_set,
            badge_id="1",
            image_url_1x="https://example.com/1x.png",
            image_url_2x="https://example.com/2x.png",
            image_url_4x="https://example.com/4x.png",
            title="Moderator Badge",
            description="Test description",
        )

        response = client.get(reverse("core:search"), {"q": "Moderator"})
        assert response.status_code == 200
        content = response.content.decode()

        assert "Chat Badges" in content
        assert "Moderator Badge" in content

    def test_search_finds_badges_by_description(self, client: Client) -> None:
        """Test that search finds badges by description."""
        badge_set = ChatBadgeSet.objects.create(set_id="test")
        ChatBadge.objects.create(
            badge_set=badge_set,
            badge_id="1",
            image_url_1x="https://example.com/1x.png",
            image_url_2x="https://example.com/2x.png",
            image_url_4x="https://example.com/4x.png",
            title="Test Badge",
            description="Unique description text",
        )

        response = client.get(reverse("core:search"), {"q": "Unique description"})
        assert response.status_code == 200
        content = response.content.decode()

        assert "Chat Badges" in content or "Test Badge" in content
