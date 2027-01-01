from typing import TYPE_CHECKING

from django.test import SimpleTestCase
from django.urls import reverse

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse


class LlmsTxtTest(SimpleTestCase):
    """Tests for the LLM discovery text endpoints."""

    def test_llms_txt_is_served_as_plain_text(self) -> None:
        """The concise index is served as Markdown/plain text."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:llms_txt"),
        )

        assert response.status_code == 200
        assert response["Content-Type"].startswith("text/plain")
        assert response["Cache-Control"] == "public, max-age=3600"
        body: str = response.content.decode()
        assert body.startswith("# TTVDrops\n")
        assert "https://ttvdrops.org/docs/mcp/" in body
        assert "https://ttvdrops.org/api/v1/docs/" in body
        assert "https://ttvdrops.org/llms-full.txt" in body
        assert "https://ttvdrops.org/mcp" in body
        assert "mailto:tlovinator@gmail.com" in body
        assert "https://discord.com/users/126462229892694018" in body
        assert "## Key facts" in body
        assert "## Data sources" in body
        assert "## Similar projects" in body
        assert "https://github.com/SunkwiBOT/twitch-drops-api" in body
        assert "https://web.kick.com/api/v1/drops/campaigns" in body
        assert "api.chzzk.naver.com" in body
        assert "https://twitchdrops.app/" in body
        assert "https://drophunter.app/?src=ttvdrops.org" in body
        assert "https://ttv-alerts.com/" in body
        assert "https://kick-alerts.com/" in body

    def test_llms_txt_is_available_at_root_without_trailing_slash(self) -> None:
        """The llms.txt convention uses the root path directly."""
        response: _MonkeyPatchedWSGIResponse = self.client.get("/llms.txt")

        assert response.status_code == 200

    def test_llm_txt_alias_matches_llms_txt(self) -> None:
        """The singular /llm.txt alias serves the same concise index."""
        canonical = self.client.get("/llms.txt")
        alias = self.client.get("/llm.txt")

        assert alias.status_code == 200
        assert alias["Content-Type"].startswith("text/plain")
        assert alias.content == canonical.content

    def test_pages_advertise_llms_txt(self) -> None:
        """Pages link to /llms.txt so tools and crawlers can discover it."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:about"),
        )

        assert response.status_code == 200
        assert (
            '<link rel="alternate"\n'
            '              type="text/plain"\n'
            '              title="LLMs.txt"\n'
            '              href="/llms.txt" />' in response.content.decode()
        )

    def test_llms_full_txt_includes_tools_and_resources(self) -> None:
        """The full reference includes tools, feeds, API, and datasets."""
        response: _MonkeyPatchedWSGIResponse = self.client.get(
            reverse("core:llms_full_txt"),
        )

        assert response.status_code == 200
        assert response["Content-Type"].startswith("text/plain")
        body: str = response.content.decode()
        assert body.startswith("# TTVDrops - Full Reference\n")
        assert "`search_drops`" in body
        assert "`list_drops_between_dates`" in body
        assert "`get_drop`" in body
        assert "`search_games`" in body
        assert "`search_organizations`" in body
        assert "`get_stats`" in body
        assert "https://ttvdrops.org/api/v1/openapi.json" in body
        assert "https://ttvdrops.org/datasets/" in body
        assert "https://ttvdrops.org/rss/campaigns/" in body
        assert "https://ttvdrops.org/llms.txt" in body
        assert "mailto:tlovinator@gmail.com" in body
        assert "https://discord.com/users/126462229892694018" in body
        assert "## Using the data" in body
        assert "## Key concepts" in body
        assert "## Canonical page URL patterns" in body
        assert "### Twitch API endpoints" in body
        assert "`GET /api/v1/twitch/campaigns/`" in body
        assert "`GET /api/v1/kick/campaigns/`" in body
        assert "`GET /api/v1/chzzk/campaigns/`" in body
        assert "`GET /api/v1/facepunch/snapshots/latest/`" in body
        assert "/api/v1/overwatch/" not in body
        assert "https://ttvdrops.org/overwatch/" not in body
        assert "/publishers/" not in body
        assert "### Chzzk feeds" in body
        assert "## Data sources and attribution" in body
        assert "https://github.com/DevilXD/TwitchDropsMiner" in body
        assert "## Similar projects" in body
        assert "https://twitchdrops.app/" in body
        assert "https://twitch-drops.fenrisapps.com/" in body
        assert "https://badgeemotehq.hipdiscovery.com/twitch" in body
        assert "https://www.botscabin.com/drop-lookout" in body
        assert "https://www.dropscope.games/" in body
        assert "https://ttv-alerts.com/" in body
        assert "https://kick-alerts.com/" in body
