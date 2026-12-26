from typing import TYPE_CHECKING

from django.test import Client
from django.test import SimpleTestCase

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse


class RobotsTxtTest(SimpleTestCase):
    """Tests for the /robots.txt endpoint."""

    def test_robots_txt_is_served_as_plain_text(self) -> None:
        """The robots.txt file is available at the site root."""
        response: _MonkeyPatchedWSGIResponse = Client().get("/robots.txt")

        assert response.status_code == 200
        assert response["Content-Type"].startswith("text/plain")

    def test_robots_txt_has_user_agent_rules_and_sitemap(self) -> None:
        """The robots.txt file includes crawl rules and the sitemap URL."""
        response: _MonkeyPatchedWSGIResponse = Client().get("/robots.txt")
        body: str = response.content.decode()

        assert "User-agent: *" in body
        assert "Allow: /" in body
        assert "Disallow: /datasets/download/" in body
        assert "Sitemap: https://ttvdrops.org/sitemap.xml" in body
