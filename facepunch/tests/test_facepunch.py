"""Facepunch integration tests with real storage and offline HTTP responses."""

from __future__ import annotations

import json
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from html.parser import HTMLParser
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock
from unittest.mock import patch

import httpx
import pytest
from django.apps import apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from facepunch.capture import PageParser
from facepunch.capture import _save_live_asset
from facepunch.capture import import_snapshot
from facepunch.capture import retry_assets
from facepunch.display import visible_text
from facepunch.http import SITES
from facepunch.http import RateLimitedError
from facepunch.http import archive_location
from facepunch.http import download
from facepunch.links import recent_captures
from facepunch.management.commands.import_facepunch_wayback import CDX
from facepunch.management.commands.import_facepunch_wayback import _retry_delay
from facepunch.models import FacepunchAsset
from facepunch.models import FacepunchSnapshot
from facepunch.storage import PLACEHOLDER_DIGESTS
from facepunch.storage import save_content
from facepunch.tasks import capture_facepunch
from facepunch.tasks import relink_facepunch
from kick.models import KickCategory
from kick.models import KickDropCampaign
from kick.models import KickReward
from twitch.models import DropBenefit
from twitch.models import DropCampaign
from twitch.models import Game
from twitch.models import TimeBasedDrop


class _Elements(HTMLParser):
    """Collect HTML elements by tag and attributes for semantic assertions."""

    def __init__(self, content: bytes) -> None:
        super().__init__()
        self.elements: list[tuple[str, dict[str, str | None]]] = []
        self.feed(content.decode())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.elements.append((tag, dict(attrs)))


if TYPE_CHECKING:
    from collections.abc import Callable
    from unittest.mock import _patch

    from django.test import Client
    from pytest_django.fixtures import Settings

CAPTURED = datetime(2026, 12, 24, 19, 30, 45, tzinfo=UTC)
VIDEO = "https://files.facepunch.com/rewards/snow.mp4"
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"
PAGE = b"""
    <h2 class="event-title">Rustmas</h2>
    <div class="section drops">
      <div class="section-header"><h1 class="title">General Drops</h1></div>
      <a class="drop-box"><div class="drop-box-body">
        <video><source src="https://files.facepunch.com/rewards/snow.mp4"></video>
      </div>
      <span class="drop-type">Snow Hammer</span><div class="drop-time">1 Hour</div>
      <span class="drop-counter" data-itemid="11618">1,234</span> claimed</a>
    </div>
    <div class="stat-box"><h2 class="stat-number drop-total-count">9,999</h2>
      <span class="subtitle">Drops Claimed</span></div>
    <div class="stat-box"><h2 class="stat-number drop-account-count">1,300</h2>
      <span class="subtitle">Participating Players</span></div>
    <p>Unrelated FAQ text</p>
"""
DYNAMIC_PAGE = (
    PAGE
    .replace(b'drop-counter"', b'drop-counter is-loading"')
    .replace(b"1,234", b"Loading...")
    .replace(b"9,999", b"Loading...")
    .replace(b"1,300", b"Loading...")
)
pytestmark = pytest.mark.usefixtures("archive_dirs")


@pytest.fixture
def archive_dirs(settings: Settings, tmp_path: Path) -> None:
    settings.DATA_DIR = tmp_path
    settings.MEDIA_ROOT = tmp_path / "media"


def _http(handler: Callable[[httpx.Request], httpx.Response]) -> _patch:
    """Return a patch for management commands that own their HTTP client."""
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return patch("httpx.Client", return_value=client)


def _video(request: httpx.Request) -> httpx.Response:
    assert str(request.url) == VIDEO
    return httpx.Response(200, content=MP4, headers={"Content-Type": "video/mp4"})


def _kick_campaign() -> KickDropCampaign:
    category = KickCategory.objects.create(kick_id=12, name="Rust")
    return KickDropCampaign.objects.create(
        kick_id="rust-kick",
        name="Rust campaign",
        category=category,
        starts_at=CAPTURED - timedelta(days=1),
        ends_at=CAPTURED + timedelta(days=1),
    )


def test_parser_preserves_text_and_media_references() -> None:
    parser = PageParser(SITES["kick"])
    parser.feed(
        '<script>privateFunction()</script><video poster="/poster.jpg">'
        '<source src="//files.facepunch.com/drop.mp4#t=1"></video>'
        "<p>Snow Hammer</p><p>142,639 claimed</p>",
    )
    assert visible_text(parser.root) == ["Snow Hammer", "142,639 claimed"]
    assert parser.assets == {
        "https://kick.facepunch.com/poster.jpg",
        "https://files.facepunch.com/drop.mp4",
    }


def test_parser_ignores_scripts_stylesheets_and_icons() -> None:
    parser = PageParser(SITES["kick"])
    parser.feed(
        '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Poppins">'
        '<link rel="icon" href="/favicon.png">'
        '<link rel="stylesheet" href="/styles.min.css?v=123">'
        '<script src="/scripts.js?v=123"></script>'
        '<img src="/reward.png"><video src="/reward.mp4"></video>',
    )
    assert parser.assets == {
        "https://kick.facepunch.com/reward.png",
        "https://kick.facepunch.com/reward.mp4",
    }


@pytest.mark.django_db
def test_retry_removes_obsolete_failed_page_resources() -> None:
    snapshot = FacepunchSnapshot.objects.create(
        platform="kick",
        captured_at=CAPTURED,
        source_url=SITES["kick"],
        archive_url=archive_location(CAPTURED, SITES["kick"]),
        html=b'<link rel="icon" href="/favicon.png"><img src="/reward.png">',
    )
    FacepunchAsset.objects.create(
        snapshot=snapshot,
        url=f"{SITES['kick']}favicon.png",
        error="unavailable",
    )
    FacepunchAsset.objects.create(
        snapshot=snapshot,
        url=f"{SITES['kick']}reward.png",
        error="unavailable",
    )

    def serve(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=MP4, headers={"Content-Type": "video/mp4"})

    with httpx.Client(transport=httpx.MockTransport(serve)) as http:
        retry_assets(snapshot, http)
    assert list(snapshot.assets.values_list("url", flat=True)) == [
        f"{SITES['kick']}reward.png",
    ]


@pytest.mark.django_db
def test_kick_links_and_original_download(client: Client, tmp_path: Path) -> None:
    campaign = _kick_campaign()
    reward = KickReward.objects.create(
        kick_id="reward-1",
        name="Snow   Hammer",
        campaign=campaign,
    )
    KickReward.objects.create(
        kick_id="reward-2",
        name="Unrelated FAQ text",
        campaign=campaign,
    )
    saved = tmp_path / "saved.html"
    saved.write_bytes(PAGE + b"\x00\xff<script>doNotExecute()</script>")
    with _http(_video):
        call_command(
            "import_facepunch",
            "kick",
            html=saved,
            captured_at=CAPTURED.isoformat(),
        )

    snapshot = FacepunchSnapshot.objects.get()
    assert list(snapshot.kick_campaigns.all()) == [campaign]
    assert list(snapshot.kick_rewards.all()) == [reward]
    detail_url = reverse("facepunch:detail", args=[snapshot.pk])
    campaign_url = reverse("kick:campaign_detail", args=[campaign.kick_id])
    detail = client.get(detail_url)
    assert detail.status_code == 200
    assert b"<strong>1,234</strong> claimed" in detail.content
    assert b"Rust campaign" in detail.content
    assert b"<video" in detail.content
    assert b"<video data-reward-video controls" not in detail.content
    assert b"9,999" in detail.content
    assert b"1 Hour watch time" in detail.content
    assert f"{campaign_url}#reward-reward-1".encode() in detail.content
    assert b'id="reward-reward-1"' in detail.content
    assert b"doNotExecute" not in detail.content
    response = client.get(reverse("facepunch:html", args=[snapshot.pk]))
    assert b"".join(response) == saved.read_bytes()
    assert response.headers["Content-Disposition"].startswith("attachment;")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert b"Rustmas" in client.get(reverse("facepunch:list")).content
    campaign_page = client.get(campaign_url).content
    assert detail_url.encode() in campaign_page
    assert f"{detail_url}#reward-reward-1".encode() in campaign_page
    assert campaign_page.count(b"1,234 claimed") == 1
    video = snapshot.assets.get()
    assert list(video.kick_rewards.all()) == [reward]
    assert any(
        tag == "a"
        and attrs.get("href") == video.file.url
        and attrs.get("download") == "snow.mp4"
        for tag, attrs in _Elements(detail.content).elements
    )
    old_link = reverse("facepunch:asset", args=[snapshot.pk, video.pk])
    assert old_link.encode() not in detail.content
    redirect = client.get(old_link)
    assert redirect.status_code == 302
    assert redirect["Location"] == video.file.url
    assert campaign_page.count(f'data-reward-video="{video.file.url}"'.encode()) == 1


@pytest.mark.django_db
@pytest.mark.no_zeal
def test_late_campaign_reconciliation_and_bounded_history(client: Client) -> None:
    with httpx.Client(transport=httpx.MockTransport(_video)) as http:
        captures = [
            import_snapshot(
                platform="kick",
                captured_at=CAPTURED + timedelta(hours=i),
                html=PAGE,
                client=http,
            )
            for i in range(3)
        ]
        other = import_snapshot(
            platform="kick",
            captured_at=CAPTURED + timedelta(days=5),
            html=PAGE,
            client=http,
        )
    campaign = _kick_campaign()
    reward = KickReward.objects.create(
        kick_id="reward",
        name="Snow Hammer",
        campaign=campaign,
    )
    relink_facepunch.run()
    relink_facepunch.run()
    assert campaign.facepunch_snapshots.count() == 3
    assert reward.facepunch_snapshots.count() == 3
    assert not other.kick_campaigns.exists()

    detail = client.get(reverse("kick:campaign_detail", args=[campaign.kick_id]))
    history_url = reverse("facepunch:list")
    assert (
        f"{history_url}?platform=kick&amp;campaign=rust-kick".encode() in detail.content
    )
    latest = reverse("facepunch:detail", args=[captures[-1].pk]).encode()
    first = reverse("facepunch:detail", args=[captures[0].pk]).encode()
    assert latest in detail.content
    assert first not in detail.content
    archive = client.get(history_url)
    assert b"Rust campaign" in archive.content
    assert latest in archive.content
    assert first not in archive.content
    assert b"3 captures" in archive.content
    history = client.get(history_url, {"platform": "kick", "campaign": "rust-kick"})
    assert latest in history.content
    assert first in history.content
    assert b"9,999" in history.content
    assert reverse("facepunch:detail", args=[other.pk]).encode() not in history.content


@pytest.mark.django_db
def test_missing_facepunch_title_uses_linked_campaign_name(client: Client) -> None:
    snapshot = FacepunchSnapshot.objects.create(
        platform="kick",
        captured_at=CAPTURED,
        source_url=SITES["kick"],
        html=b"<p>Archived page</p>",
        content={"tag": "document", "children": []},
    )
    campaign = _kick_campaign()
    snapshot.kick_campaigns.add(campaign)
    for url, params in (
        (reverse("facepunch:list"), {}),
        (reverse("facepunch:list"), {"platform": "kick", "campaign": campaign.kick_id}),
        (reverse("facepunch:detail", args=[snapshot.pk]), {}),
    ):
        response = client.get(url, params)
        assert b"Rust campaign" in response.content
        assert b"Facepunch campaign capture" not in response.content


@pytest.mark.django_db
@pytest.mark.no_zeal
def test_twitch_matching_and_explicit_link(client: Client) -> None:
    game = Game.objects.create(twitch_id="rust", display_name="Rust")
    campaign = DropCampaign.objects.create(
        twitch_id="campaign",
        name="Rust campaign",
        game=game,
        start_at=CAPTURED,
        end_at=CAPTURED + timedelta(days=2),
    )
    drop = TimeBasedDrop.objects.create(
        twitch_id="drop",
        name="Drop",
        campaign=campaign,
    )
    benefit = DropBenefit.objects.create(
        twitch_id="game_CUSTOM_ID_11618",
        name="Renamed Hammer",
        image_asset_url="https://static-cdn.jtvnw.net/hammer.png",
    )
    another = DropBenefit.objects.create(
        twitch_id="game_CUSTOM_ID_11619",
        name="Snow Hammer",
    )
    drop.benefits.add(benefit, another)
    with httpx.Client(transport=httpx.MockTransport(_video)) as http:
        snapshot = import_snapshot(
            platform="twitch",
            captured_at=CAPTURED,
            html=PAGE,
            client=http,
        )
        later = import_snapshot(
            platform="twitch",
            captured_at=CAPTURED + timedelta(days=5),
            html=PAGE,
            client=http,
        )
    assert list(snapshot.twitch_campaigns.all()) == [campaign]
    assert list(snapshot.twitch_benefits.all()) == [benefit]
    detail_url = reverse("facepunch:detail", args=[snapshot.pk])
    benefit_url = reverse("twitch:benefit_detail", args=[benefit.twitch_id])
    assert benefit_url.encode() in client.get(detail_url).content
    video = snapshot.assets.get()
    assert list(video.twitch_benefits.all()) == [benefit]
    markup = f'data-reward-video="{video.file.url}"'.encode()
    detail = client.get(benefit_url).content
    assert detail_url.encode() in detail
    assert markup in detail
    assert b"1,234 claimed" in detail
    assert any(
        tag == "video"
        and attrs.get("data-reward-video") == video.file.url
        and {"autoplay", "muted", "loop", "playsinline"} <= attrs.keys()
        and attrs.get("poster") == "https://static-cdn.jtvnw.net/hammer.png"
        for tag, attrs in _Elements(detail).elements
    )
    campaign_page = client.get(
        reverse("twitch:campaign_detail", args=[campaign.twitch_id]),
    ).content
    assert detail_url.encode() in campaign_page
    assert campaign_page.count(b"1,234 claimed") == 1
    assert f"{detail_url}#benefit-{benefit.twitch_id}".encode() in campaign_page
    assert campaign_page.count(markup) == 2  # Reward and gallery.
    assert markup in client.get(reverse("twitch:benefit_list")).content
    assert (
        markup
        not in client.get(
            reverse("twitch:benefit_detail", args=[another.twitch_id]),
        ).content
    )
    assert not later.twitch_campaigns.exists()
    call_command("link_facepunch", snapshot=later.pk, campaign=campaign.twitch_id)
    assert later.twitch_campaigns.filter(pk=campaign.pk).exists()
    assert later.twitch_benefits.filter(pk=benefit.pk).exists()
    assert FacepunchSnapshot.objects.count() == 2


@pytest.mark.django_db
def test_saved_page_with_rendered_counts_and_unwrapped_cards(
    client: Client,
    tmp_path: Path,
) -> None:
    page = PAGE.replace(b"section drops", b"legacy").replace(
        b"1,234</span> claimed",
        b"1,234 claimed</span>",
    )
    saved = tmp_path / "twitch.html"
    saved.write_bytes(page)
    with _http(_video):
        call_command(
            "import_facepunch",
            "twitch",
            html=saved,
            captured_at=CAPTURED.isoformat(),
        )
    snapshot = FacepunchSnapshot.objects.get()
    detail = client.get(reverse("facepunch:detail", args=[snapshot.pk]))
    assert b"<strong>1,234</strong> claimed" in detail.content
    assert snapshot.assets.get().file.url.encode() in detail.content
    assert snapshot.content["claims"]["items"] == {"11618": "1,234"}


@pytest.mark.django_db
@pytest.mark.no_zeal  # Two independent imports each get_or_create their own capture.
def test_each_reward_gets_its_own_latest_usable_video_and_latest_count() -> None:
    campaign = _kick_campaign()
    KickReward.objects.bulk_create([
        KickReward(kick_id="hammer", name="Snow Hammer", campaign=campaign),
        KickReward(kick_id="door", name="Snow Door", campaign=campaign),
    ])
    door = (
        PAGE
        .replace(b"Snow Hammer", b"Snow Door")
        .replace(b"11618", b"11619")
        .replace(b"snow.mp4", b"door.mp4")
        .replace(b"1,234", b"123")
    )
    page = PAGE + door
    latest = (
        page
        .replace(b"1,234", b"2,345")
        .replace(b"snow.mp4", b"missing.mp4")
        .replace(b"door.mp4", b"door2.mp4")
    )

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("missing.mp4"):
            return httpx.Response(404)
        return httpx.Response(
            200,
            content=MP4 + request.url.path.encode(),
            headers={"Content-Type": "video/mp4"},
        )

    with httpx.Client(transport=httpx.MockTransport(serve)) as http:
        first = import_snapshot(
            platform="kick",
            captured_at=CAPTURED,
            html=page,
            client=http,
        )
        second = import_snapshot(
            platform="kick",
            captured_at=CAPTURED + timedelta(hours=1),
            html=latest,
            client=http,
        )
    with CaptureQueriesContext(connection) as queries:
        rewards = {
            reward.kick_id: reward for reward in KickReward.with_facepunch_video()
        }
        history = recent_captures(campaign.facepunch_snapshots, rewards.values())
    assert len(queries) == 2
    assert history == [second, first]
    assert rewards["hammer"].facepunch_claimed == "2,345"
    assert rewards["hammer"].facepunch_video == first.assets.get(url=VIDEO).file.name
    assert rewards["door"].facepunch_claimed == "123"
    assert (
        rewards["door"].facepunch_video
        == second.assets.get(url__endswith="door2.mp4").file.name
    )


@pytest.mark.django_db
@pytest.mark.no_zeal
def test_same_bytes_share_storage_and_changed_content_is_preserved(
    settings: Settings,
) -> None:
    alternate = "https://files.facepunch.com/rewards/snow-v2.mp4"
    pages = [PAGE, PAGE.replace(VIDEO.encode(), alternate.encode()), PAGE]
    contents = iter([MP4, MP4, MP4 + b"changed"])

    def serve(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=next(contents),
            headers={"Content-Type": "video/mp4"},
        )

    with httpx.Client(transport=httpx.MockTransport(serve)) as http:
        for i, html in enumerate(pages):
            import_snapshot(
                platform="kick",
                captured_at=CAPTURED + timedelta(hours=i),
                html=html,
                client=http,
            )
    first, second, third = FacepunchAsset.objects.order_by("pk")
    assert first.url != second.url
    assert first.file.name == second.file.name
    assert first.file.name != third.file.name
    assert Path(first.file.path).read_bytes() == MP4
    assert Path(third.file.path).read_bytes() == MP4 + b"changed"
    assert len(list(settings.MEDIA_ROOT.rglob("*.mp4"))) == 2


@pytest.mark.django_db
def test_only_passive_previews_are_public(client: Client, settings: Settings) -> None:
    html = (
        b'<script src="/scripts.js"></script><img src="/logo.svg">'
        b'<video src="/spoofed.mp4"></video><img src="/oversized.png">'
        b'<img src="https://unrelated.invalid/reward.jpg">'
        b'<img src="https://files.facepunch.com/redirect.jpg">'
    )

    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.host in {"kick.facepunch.com", "files.facepunch.com"}
        match request.url.path:
            case "/scripts.js":
                return httpx.Response(
                    200,
                    text="script",
                    headers={"Content-Type": "application/javascript"},
                )
            case "/logo.svg":
                return httpx.Response(
                    200,
                    text="<svg/>",
                    headers={"Content-Type": "image/svg+xml"},
                )
            case "/spoofed.mp4":
                return httpx.Response(
                    200,
                    text="<html/>",
                    headers={"Content-Type": "video/mp4"},
                )
            case "/oversized.png":
                return httpx.Response(
                    200,
                    content=b"x" * 100,
                    headers={"Content-Type": "image/png"},
                )
            case "/redirect.jpg":
                return httpx.Response(
                    302,
                    headers={"Location": "https://unrelated.invalid/file"},
                )
            case _:
                pytest.fail(f"Unexpected request to {request.url}")

    with (
        httpx.Client(
            transport=httpx.MockTransport(serve),
            follow_redirects=True,
        ) as http,
        patch("facepunch.capture.ASSET_LIMIT", 50),
    ):
        snapshot = import_snapshot(
            platform="kick",
            captured_at=CAPTURED,
            html=html,
            client=http,
        )
    assets = list(snapshot.assets.order_by("pk"))
    assert len(assets) == 5
    assert sum(bool(a.error) for a in assets) == 4
    assert not list(settings.MEDIA_ROOT.rglob("*.*"))
    svg = next(a for a in assets if a.url.endswith(".svg"))
    assert not Path(svg.file.path).is_relative_to(settings.MEDIA_ROOT)
    assert Path(svg.file.path).read_bytes() == b"<svg/>"
    with pytest.raises(ValueError, match="no public media URL"):
        _ = svg.file.url
    page = client.get(reverse("facepunch:detail", args=[snapshot.pk]))
    assert b"/media/facepunch/" not in page.content
    assert b'<script src="/scripts.js"' not in page.content
    url = reverse("facepunch:asset", args=[snapshot.pk, svg.pk])
    assert url.encode() in page.content
    assert svg.download_url == url
    response = client.get(url)
    assert b"".join(response) == b"<svg/>"
    assert response.headers["Content-Type"] == "application/octet-stream"
    assert response.headers["Content-Disposition"].startswith("attachment;")
    assert "sandbox" in response.headers["Content-Security-Policy"]
    assert response.headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.django_db
def test_retry_only_fetches_missing_files(tmp_path: Path) -> None:
    saved = tmp_path / "page.html"
    saved.write_bytes(PAGE + b'<img src="/lost.jpg">')

    def attempt(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/lost.jpg":
            return httpx.Response(404)
        return _video(request)

    with _http(attempt), pytest.raises(CommandError, match="--retry"):
        call_command("import_facepunch", "kick", html=saved)

    snapshot = FacepunchSnapshot.objects.get()
    assert snapshot.assets.filter(file="").count() == 1

    def retry(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://kick.facepunch.com/lost.jpg"
        return httpx.Response(
            200,
            content=b"\xff\xd8\xfftest",
            headers={"Content-Type": "image/jpeg"},
        )

    with _http(retry):
        call_command("import_facepunch", "kick", retry=snapshot.pk)
    assert snapshot.assets.filter(error="").count() == 2
    assert not snapshot.assets.filter(file="").exists()
    assert FacepunchSnapshot.objects.count() == 1


@pytest.mark.parametrize(
    "target",
    [
        "https://files.facepunch.com:8443/drop.mp4",
        "https://someone@files.facepunch.com/drop.mp4",
        "https://files.facepunch.com.example.com/drop.mp4",
        "http://files.facepunch.com/drop.mp4",
    ],
)
def test_reject_unexpected_destination(target: str) -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Request should not be sent: {request.url}")

    with (
        httpx.Client(transport=httpx.MockTransport(unexpected)) as client,
        pytest.raises(ValueError, match="Disallowed"),
    ):
        download(client, target, hosts=frozenset({"files.facepunch.com"}))


@pytest.mark.django_db
def test_scheduled_capture_collects_dynamic_counts_and_skips_empty_sites(
    client: Client,
) -> None:
    stats = {"items": {"11618": 0, "11619": 2300}, "accounts": 2099}

    def serve(request: httpx.Request) -> httpx.Response:
        if str(request.url) == SITES["kick"]:
            return httpx.Response(200, html="<p>No active campaign</p>")
        if str(request.url) == SITES["twitch"]:
            return httpx.Response(200, content=DYNAMIC_PAGE)
        if str(request.url) == f"{SITES['twitch']}?handler=DropsStats":
            return httpx.Response(200, json=stats)
        return _video(request)

    for platform in SITES:
        with _http(serve):
            capture_facepunch.run(platform)
    snapshot = FacepunchSnapshot.objects.get()
    assert snapshot.platform == "twitch"
    assert bytes(snapshot.html) == DYNAMIC_PAGE
    assert snapshot.content["drop_stats"] == stats
    detail = client.get(reverse("facepunch:detail", args=[snapshot.pk]))
    assert b"<strong>0</strong> claimed" in detail.content
    assert b"<strong>2,300</strong> Drops Claimed" in detail.content
    assert b"<strong>2,099</strong> Participating Players" in detail.content
    assert b"Loading...</strong> claimed" not in detail.content
    assert b"2,300" in client.get(reverse("facepunch:list")).content


@pytest.mark.django_db
def test_json_download_contains_claims_links_and_original_stat_response(
    client: Client,
) -> None:
    campaign = _kick_campaign()
    KickReward.objects.create(kick_id="reward", name="Snow Hammer", campaign=campaign)
    stats = {"items": {"11618": 0, "11619": 1234}, "accounts": 105, "extra": [1]}
    page = (
        b'<div class="hero-visual"><img src="/logo.jpg"></div>'
        + DYNAMIC_PAGE.replace(
            b"<video>",
            b'<video poster="/poster.jpg">',
        )
    )

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("handler") == "DropsStats":
            return httpx.Response(200, json=stats)
        if request.url.path in {"/logo.jpg", "/poster.jpg"}:
            return httpx.Response(
                200,
                content=b"\xff\xd8\xfftest",
                headers={"Content-Type": "image/jpeg"},
            )
        return _video(request)

    with httpx.Client(transport=httpx.MockTransport(serve)) as http:
        snapshot = import_snapshot(
            platform="kick",
            captured_at=CAPTURED,
            html=page,
            client=http,
            live=True,
        )
    response = client.get(reverse("facepunch:data", args=[snapshot.pk]))
    assert response.status_code == 200
    assert response["Content-Disposition"].endswith('.json"')
    assert response["X-Content-Type-Options"] == "nosniff"
    payload = json.loads(b"".join(response))
    assert payload["drop_stats"] == stats
    api_response = client.get(f"/api/v1/facepunch/snapshots/{snapshot.pk}/")
    assert api_response.json() == payload
    assert "Content-Disposition" not in api_response
    campaign_page = client.get(reverse("kick:campaign_detail", args=[campaign.kick_id]))
    assert b"0 claimed" in campaign_page.content
    assert payload["campaign_ids"] == [campaign.kick_id]
    assert payload["campaign"]["hero_image"] == SITES["kick"] + "logo.jpg"
    assert payload["campaign"]["metrics"][0]["value"] == 1234
    reward = payload["campaign"]["groups"][0]["rewards"][0]
    assert reward["claimed"] == 0
    assert reward["item_id"] == "11618"
    assert reward["video"] == VIDEO
    assert reward["image"] == SITES["kick"] + "poster.jpg"
    assert reward["link"].endswith("#reward-reward")
    assert reward["link"].startswith("http://testserver/kick/")
    downloads = {item["url"]: item["download"] for item in payload["files"]}
    assert reward["video_download"] == downloads[VIDEO]
    assert reward["image_download"] == downloads[reward["image"]]
    assert (
        downloads[VIDEO]
        == f"http://testserver{snapshot.assets.get(url=VIDEO).file.url}"
    )
    assert downloads[VIDEO].startswith("http://testserver/media/facepunch/media/")
    assert reward["image_download"].startswith(
        "http://testserver/media/facepunch/media/",
    )
    assert payload["html"].startswith("http://testserver/")
    assert b"".join(client.get(payload["html"])) == page


@pytest.mark.django_db
def test_kick_campaign_includes_video_without_an_image(
    client: Client,
) -> None:
    campaign = _kick_campaign()
    reward = KickReward.objects.create(
        kick_id="reward",
        name="Snow Hammer",
        campaign=campaign,
    )
    with httpx.Client(transport=httpx.MockTransport(_video)) as http:
        import_snapshot(platform="kick", captured_at=CAPTURED, html=PAGE, client=http)
    page = client.get(reverse("kick:campaign_detail", args=[campaign.kick_id])).content
    latest = KickReward.with_facepunch_video().get(pk=reward.pk)
    assert f'data-reward-video="/media/{latest.facepunch_video}"'.encode() in page
    assert b"<video" in page


@pytest.mark.django_db
def test_statistics_failure_preserves_page_and_media() -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        if str(request.url) == SITES["twitch"]:
            return httpx.Response(200, content=DYNAMIC_PAGE)
        if request.url.params.get("handler") == "DropsStats":
            return httpx.Response(200, json={"items": {"99": 123}, "accounts": 4})
        return _video(request)

    with _http(serve), pytest.raises(CommandError, match="different campaign"):
        call_command("import_facepunch", "twitch")
    snapshot = FacepunchSnapshot.objects.get()
    assert "drop_stats" not in snapshot.content
    assert bytes(snapshot.html) == DYNAMIC_PAGE
    assert snapshot.assets.exclude(file="").count() == 1


@pytest.mark.django_db
@pytest.mark.no_zeal
def test_wayback_resumes_and_preserves_original_http_urls() -> None:
    homepage = "http://kick.facepunch.com/"
    first_url = archive_location(CAPTURED, homepage)
    later = CAPTURED + timedelta(hours=1)
    second_url = archive_location(later, homepage)
    requests = []
    header = ["timestamp", "original"]

    def serve(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requests.append(url)
        assert request.url.host == "web.archive.org"
        if url.startswith(CDX):
            params = request.url.params
            assert params["from"] == "2026"
            assert params["to"] == "20261231"
            assert params.get_list("filter") == ["statuscode:200", "mimetype:text/html"]
            if "resumeKey" in params:
                assert params["resumeKey"] == "com,facepunch,kick)/ key!"
                return httpx.Response(
                    200,
                    json=[header, [later.strftime("%Y%m%d%H%M%S"), homepage]],
                )
            return httpx.Response(
                200,
                json=[
                    header,
                    [CAPTURED.strftime("%Y%m%d%H%M%S"), homepage],
                    [],
                    ["com%2Cfacepunch%2Ckick%29%2F+key%21"],
                ],
            )
        if url in {first_url, second_url}:
            return httpx.Response(
                200,
                content=b'<video src="/drop.mp4"></video>',
                headers={"Content-Type": "text/html; charset=UTF-8"},
            )
        assert url in {first_url + "drop.mp4", second_url + "drop.mp4"}
        return httpx.Response(200, content=MP4, headers={"Content-Type": "video/mp4"})

    for _ in range(2):
        with _http(serve):
            call_command(
                "import_facepunch_wayback",
                "--platform",
                "kick",
                "--from",
                "2026",
                "--to",
                "20261231",
            )
    assert FacepunchSnapshot.objects.count() == 2
    assert FacepunchAsset.objects.values("file").distinct().count() == 1
    assert FacepunchSnapshot.objects.get(captured_at=CAPTURED).archive_url == first_url
    assert requests.count(first_url) == requests.count(second_url) == 1
    assert (
        requests.count(first_url + "drop.mp4")
        == requests.count(second_url + "drop.mp4")
        == 1
    )


@pytest.mark.django_db
@pytest.mark.parametrize("live_available", [True, False])
def test_wayback_prefers_live_facepunch_file_and_falls_back(
    live_available: bool,
) -> None:
    snapshot = FacepunchSnapshot.objects.create(
        platform="kick",
        captured_at=CAPTURED,
        source_url=SITES["kick"],
        archive_url=archive_location(CAPTURED, SITES["kick"]),
        html=f'<video src="{VIDEO}"></video>'.encode(),
    )
    asset = FacepunchAsset.objects.create(
        snapshot=snapshot,
        url=VIDEO,
        error="Expected a complete download, got a partial response",
    )
    requests = []

    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if str(request.url) == VIDEO:
            if not live_available:
                return httpx.Response(404)
            return httpx.Response(
                200,
                content=MP4,
                headers={"Content-Type": "video/mp4"},
            )
        assert str(request.url) == archive_location(CAPTURED, VIDEO)
        return httpx.Response(200, content=MP4, headers={"Content-Type": "video/mp4"})

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        retry_assets(snapshot, client, retry_partial=not live_available)
        retry_assets(snapshot, client)
    asset.refresh_from_db()
    assert asset.file
    assert asset.download_source == ("live" if live_available else "wayback")
    assert requests == (
        [VIDEO] if live_available else [VIDEO, archive_location(CAPTURED, VIDEO)]
    )


def test_live_facepunch_asset_uses_verified_host() -> None:
    asset = MagicMock()
    asset.url = VIDEO
    requests = []

    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(200, content=MP4, headers={"Content-Type": "video/mp4"})

    with (
        httpx.Client(transport=httpx.MockTransport(serve)) as client,
        patch("facepunch.capture.save_content") as save,
    ):
        assert _save_live_asset(asset, client, {})
        save.assert_called_once_with(asset, MP4, "video/mp4")
        asset.url = "https://files.facepunch.com.evil.example/reward.mp4"
        assert not _save_live_asset(asset, client, {})
    assert requests == [VIDEO]
    assert asset.download_source == "live"


@pytest.mark.parametrize("digest", sorted(PLACEHOLDER_DIGESTS))
def test_known_placeholder_media_is_rejected(digest: str) -> None:
    asset = FacepunchAsset()
    with (
        patch.object(asset.file.storage, "save") as save,
        patch("core.archive_storage.hashlib.sha256") as sha256,
    ):
        sha256.return_value.hexdigest.return_value = digest
        with pytest.raises(ValueError, match="known placeholder"):
            save_content(asset, MP4, "video/mp4")
    save.assert_not_called()


@pytest.mark.django_db
def test_placeholder_migration_and_repair_missing_assets() -> None:
    snapshot = FacepunchSnapshot.objects.create(
        platform="kick",
        captured_at=CAPTURED,
        source_url=SITES["kick"],
        html=PAGE,
        content={"tag": "document", "children": []},
    )
    asset = FacepunchAsset.objects.create(
        snapshot=snapshot,
        url=VIDEO,
        file="facepunch/media/ac4f6afec890106808ce1c24c5b7db67553d2a9316f7fb438f9e35b02f705560.mp4",
        content_type="video/mp4",
    )
    migration = import_module("facepunch.migrations.0003_clear_placeholder_media")
    migration.clear_placeholders(
        apps,
        SimpleNamespace(connection=SimpleNamespace(alias="default")),
    )
    asset.refresh_from_db()
    assert not asset.file
    assert "placeholder" in asset.error
    with _http(_video):
        call_command("repair_facepunch_assets")
    asset.refresh_from_db()
    assert Path(asset.file.path).read_bytes() == MP4
    assert not asset.error


@pytest.mark.django_db
def test_wayback_file_never_follows_redirect_to_live_site() -> None:
    original = SITES["twitch"]
    replay = archive_location(CAPTURED, original)

    def serve(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == VIDEO:
            return httpx.Response(404)
        assert request.url.host == "web.archive.org"
        if url.startswith(CDX):
            return httpx.Response(
                200,
                json=[
                    ["timestamp", "original"],
                    [CAPTURED.strftime("%Y%m%d%H%M%S"), original],
                ],
            )
        if url == replay:
            return httpx.Response(
                200,
                content=PAGE,
                headers={"Content-Type": "text/html"},
            )
        assert url == archive_location(CAPTURED, VIDEO)
        return httpx.Response(302, headers={"Location": VIDEO})

    with (
        _http(serve),
        pytest.raises(CommandError, match="1 downloads or lookups failed"),
    ):
        call_command("import_facepunch_wayback", "--platform", "twitch")
    asset = FacepunchAsset.objects.select_related("snapshot").get()
    assert bytes(asset.snapshot.html) == PAGE
    assert not asset.file
    assert "Disallowed" in asset.error


@pytest.mark.django_db
def test_wayback_connection_failure_stops_and_retries_assets() -> None:
    requests = []
    unavailable = True
    original = SITES["kick"]
    page_url = archive_location(CAPTURED, original)

    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if str(request.url).startswith(CDX):
            return httpx.Response(
                200,
                json=[
                    ["timestamp", "original"],
                    [CAPTURED.strftime("%Y%m%d%H%M%S"), original],
                    [
                        (CAPTURED + timedelta(hours=1)).strftime("%Y%m%d%H%M%S"),
                        original,
                    ],
                ],
            )
        if str(request.url) == page_url:
            return httpx.Response(
                200,
                content=PAGE,
                headers={"Content-Type": "text/html"},
            )
        if unavailable:
            msg = "Connection refused"
            raise httpx.ConnectError(msg, request=request)
        return httpx.Response(200, content=MP4, headers={"Content-Type": "video/mp4"})

    with (
        _http(serve),
        patch("core.archive_http.sleep"),
        pytest.raises(CommandError, match="Connection refused"),
    ):
        call_command(
            "import_facepunch_wayback",
            "--platform",
            "kick",
            "--limit",
            "1",
            "--no-wait",
        )
    assert len(requests) == 7
    assert FacepunchAsset.objects.get().error == "Connection refused"
    unavailable = False
    with _http(serve):
        call_command("import_facepunch_wayback", "--platform", "kick", "--limit", "1")
    assert FacepunchAsset.objects.get().file
    assert requests.count(page_url) == 1


def test_wayback_retries_transient_connection_errors() -> None:
    requests = []

    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) < 3:
            msg = "Connection refused"
            raise httpx.ConnectError(msg, request=request)
        return httpx.Response(200, content=b"ok")

    with (
        httpx.Client(transport=httpx.MockTransport(serve)) as client,
        patch("core.archive_http.sleep") as sleep,
    ):
        assert (
            download(
                client,
                "https://web.archive.org/test",
                hosts=frozenset({"web.archive.org"}),
            )[0]
            == b"ok"
        )
    assert len(requests) == 3
    assert [call.args[0] for call in sleep.call_args_list] == [5, 15]


def test_wayback_retry_delay_respects_retry_after() -> None:
    assert _retry_delay(RateLimitedError("rate limited", "120"), 0) == 120
    assert _retry_delay(RateLimitedError("rate limited", "invalid"), 1) == 120
    assert _retry_delay(httpx.ConnectError("refused"), 20) == 300


@pytest.mark.django_db
def test_wayback_skips_previous_partial_assets_unless_requested() -> None:
    original = SITES["kick"]
    snapshot = FacepunchSnapshot.objects.create(
        platform="kick",
        captured_at=CAPTURED,
        source_url=original,
        archive_url=archive_location(CAPTURED, original),
        html=b'<video src="/drop.mp4"></video>',
    )
    asset = FacepunchAsset.objects.create(
        snapshot=snapshot,
        url=f"{original}drop.mp4",
        error="Expected a complete download, got a partial response",
    )
    requests = []

    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if str(request.url).startswith(CDX):
            return httpx.Response(
                200,
                json=[
                    ["timestamp", "original"],
                    [CAPTURED.strftime("%Y%m%d%H%M%S"), original],
                ],
            )
        return httpx.Response(200, content=MP4, headers={"Content-Type": "video/mp4"})

    with _http(serve), pytest.raises(CommandError, match="1 downloads"):
        call_command("import_facepunch_wayback", "--platform", "kick")
    assert len(requests) == 1
    with _http(serve):
        call_command(
            "import_facepunch_wayback",
            "--platform",
            "kick",
            "--retry-partial",
        )
    asset.refresh_from_db()
    assert asset.file
    assert not asset.error


@pytest.mark.django_db
def test_wayback_rate_limit_stops_other_requests() -> None:
    requests = []

    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(request.url)
        return httpx.Response(429, headers={"Retry-After": "120"})

    with _http(serve), pytest.raises(CommandError, match=r"429.*120"):
        call_command("import_facepunch_wayback", "--no-wait")
    assert len(requests) == 1
    assert not FacepunchSnapshot.objects.exists()


@pytest.mark.django_db
def test_wayback_waits_for_rate_limit_and_resumes() -> None:
    requests = []

    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "120"})
        return httpx.Response(200, json=[])

    with (
        _http(serve),
        patch("facepunch.management.commands.import_facepunch_wayback.sleep") as wait,
    ):
        call_command("import_facepunch_wayback", "--platform", "kick")
    wait.assert_called_once_with(120)
    assert len(requests) == 2


@pytest.mark.parametrize(
    ("content_range", "body", "valid"),
    [
        ("bytes 0-3/4", b"test", True),
        ("bytes 0-2/4", b"tes", False),
        ("bytes 1-3/4", b"est", False),
        ("bytes 0-3/4", b"tes", False),
        ("bytes 0-3/*", b"test", False),
    ],
)
def test_download_requires_complete_partial_responses(
    content_range: str,
    body: bytes,
    *,
    valid: bool,
) -> None:
    def serve(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            206,
            headers={"Content-Range": content_range},
            content=body,
        )

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        if valid:
            assert (
                download(
                    client,
                    "https://web.archive.org/file",
                    hosts=frozenset({"web.archive.org"}),
                )[0]
                == body
            )
        else:
            with pytest.raises(ValueError, match=r"[Pp]artial response"):
                download(
                    client,
                    "https://web.archive.org/file",
                    hosts=frozenset({"web.archive.org"}),
                )


@pytest.mark.django_db
def test_wayback_rejects_malformed_rows_and_different_page_timestamps() -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(CDX):
            return httpx.Response(
                200,
                json=[
                    ["timestamp", "original"],
                    ["broken"],
                    ["20260101000000", SITES["twitch"]],
                    ["20260101000000", SITES["kick"]],
                ],
            )
        assert (
            url
            == "https://web.archive.org/web/20260101000000id_/https://kick.facepunch.com/"
        )
        return httpx.Response(
            302,
            headers={"Location": url.replace("202601", "202602")},
        )

    with (
        _http(serve),
        pytest.raises(CommandError, match="3 downloads or lookups failed"),
    ):
        call_command("import_facepunch_wayback", "--platform", "kick")
    assert not FacepunchSnapshot.objects.exists()


@pytest.mark.django_db
def test_scheduled_capture_skips_ended_campaign_with_old_cards() -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == SITES["kick"]
        return httpx.Response(
            200,
            content=b'<span class="status-badge is-ended">Ended</span>' + PAGE,
        )

    with _http(serve):
        capture_facepunch.run("kick")
    assert not FacepunchSnapshot.objects.exists()


@pytest.mark.django_db
def test_live_rate_limit_preserves_stats_error_and_uses_other_hosts() -> None:
    requested = []

    def serve(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        if str(request.url) == SITES["twitch"]:
            return httpx.Response(
                200,
                content=DYNAMIC_PAGE
                + b'<img src="/logo.svg"><script src="/scripts.js"></script>',
            )
        if request.url.params.get("handler") == "DropsStats":
            return httpx.Response(429, headers={"Retry-After": "30"})
        return _video(request)

    with _http(serve), pytest.raises(CommandError, match="--retry"):
        call_command("import_facepunch", "twitch")
    snapshot = FacepunchSnapshot.objects.get()
    assert requested == [
        SITES["twitch"],
        f"{SITES['twitch']}?handler=DropsStats",
        VIDEO,
    ]
    assert "429" in snapshot.content["stats_error"]
    assert snapshot.assets.filter(error__contains="429").count() == 1
    assert snapshot.assets.get(url=VIDEO).file


@pytest.mark.django_db
@pytest.mark.no_zeal
def test_retry_preserves_original_hash_and_static_artwork_fallback(
    client: Client,
) -> None:
    reward = KickReward.objects.create(
        kick_id="reward",
        name="Snow Hammer",
        campaign=_kick_campaign(),
        image_url="snow.png",
    )
    with httpx.Client(transport=httpx.MockTransport(_video)) as http:
        snapshot = import_snapshot(
            platform="kick",
            captured_at=CAPTURED,
            html=PAGE,
            client=http,
        )
    asset = snapshot.assets.get()
    original = Path(asset.file.path)
    # Simulate a lost file while the CDN has replaced the video at this URL.
    original.rename(original.with_suffix(".missing"))
    campaign_url = reverse("kick:campaign_detail", args=[reward.campaign.kick_id])
    page = client.get(campaign_url).content
    assert b"data-reward-video=" not in page
    assert reward.image_best_url.encode() in page

    def changed(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=MP4 + b"changed",
            headers={"Content-Type": "video/mp4"},
        )

    with _http(changed), pytest.raises(CommandError, match="--retry"):
        call_command("import_facepunch", "kick", retry=snapshot.pk)
    asset.refresh_from_db()
    assert "differs from the original" in asset.error
    assert not original.exists()
    assert not list(original.parent.glob("*.mp4"))
    with _http(_video):
        call_command("import_facepunch", "kick", retry=snapshot.pk)
    assert original.read_bytes() == MP4
    assert asset.file.url.encode() in client.get(campaign_url).content


@pytest.mark.django_db
@pytest.mark.no_zeal
def test_wayback_retries_rate_limited_stats_at_original_time() -> None:
    page = archive_location(CAPTURED, SITES["twitch"])
    stats_url = f"{page}?handler=DropsStats"
    requests = []

    def serve(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requests.append(url)
        if url == VIDEO:
            return httpx.Response(
                200,
                content=MP4,
                headers={"Content-Type": "video/mp4"},
            )
        assert request.url.host == "web.archive.org"
        if url.startswith(CDX):
            return httpx.Response(
                200,
                json=[
                    ["timestamp", "original"],
                    [CAPTURED.strftime("%Y%m%d%H%M%S"), SITES["twitch"]],
                ],
            )
        if url == page:
            return httpx.Response(
                200,
                content=DYNAMIC_PAGE,
                headers={"Content-Type": "text/html"},
            )
        if url == stats_url:
            if requests.count(url) == 1:
                return httpx.Response(429)
            return httpx.Response(200, json={"items": {"11618": 112}, "accounts": 105})
        assert url == archive_location(CAPTURED, VIDEO)
        return httpx.Response(200, content=MP4, headers={"Content-Type": "video/mp4"})

    with _http(serve), pytest.raises(CommandError, match="429"):
        call_command("import_facepunch_wayback", "--platform", "twitch", "--no-wait")
    assert requests[-1] == stats_url
    assert "429" in FacepunchSnapshot.objects.get().content["stats_error"]

    with _http(serve):
        call_command("import_facepunch_wayback", "--platform", "twitch")
    snapshot = FacepunchSnapshot.objects.get()
    assert requests.count(page) == 1
    assert requests.count(stats_url) == 2
    assert "stats_error" not in snapshot.content
    assert snapshot.content["drop_stats"]["accounts"] == 105
    assert snapshot.assets.get().file


@pytest.mark.parametrize(
    "arguments",
    [
        ("--from", "not-a-date"),
        ("--to", "20251033"),
        ("--limit", "0"),
        ("--from", "2025", "--to", "2024"),
    ],
)
def test_invalid_wayback_options_are_rejected_before_fetch(
    arguments: tuple[str, ...],
) -> None:
    with _http(_video), pytest.raises(CommandError):
        call_command("import_facepunch_wayback", *arguments)


@pytest.mark.parametrize(
    "response",
    [httpx.Response(200, content=b""), httpx.Response(200, json={"error": "failed"})],
)
@pytest.mark.django_db
def test_reject_empty_and_non_html_pages(response: httpx.Response) -> None:
    with _http(lambda _request: response), pytest.raises(CommandError):
        call_command("import_facepunch", "kick")
    assert not FacepunchSnapshot.objects.exists()


@pytest.mark.django_db
@pytest.mark.no_zeal
def test_interrupted_publish_can_retry_without_partial_files(
    settings: Settings,
) -> None:
    with httpx.Client(transport=httpx.MockTransport(_video)) as http:
        with patch.object(Path, "replace", side_effect=OSError("interrupted publish")):
            snapshot = import_snapshot(
                platform="kick",
                captured_at=CAPTURED,
                html=PAGE,
                client=http,
            )
        assert "interrupted publish" in snapshot.assets.get().error
        assert not list(settings.MEDIA_ROOT.rglob("*.*"))
        original = import_snapshot(
            platform="kick",
            captured_at=CAPTURED,
            html=b"<p>new page</p>",
            client=http,
        )
    assert original.pk == snapshot.pk
    assert bytes(original.html) == PAGE
    assert original.assets.count() == 1
    assert Path(original.assets.get().file.path).read_bytes() == MP4
    assert not list(settings.MEDIA_ROOT.rglob("*.part"))


@pytest.mark.django_db
def test_wayback_limit_bounds_index_and_accepts_bare_homepage() -> None:
    original = "http://twitch.facepunch.com"

    def serve(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(CDX):
            assert request.url.params["limit"] == "1"
            assert "resumeKey" not in request.url.params
            return httpx.Response(
                200,
                json=[
                    ["timestamp", "original"],
                    [CAPTURED.strftime("%Y%m%d%H%M%S"), original],
                    [],
                    ["resume"],
                ],
            )
        assert str(request.url) == archive_location(CAPTURED, original)
        return httpx.Response(200, html="<p>Archived page</p>")

    with _http(serve):
        call_command("import_facepunch_wayback", "--platform", "twitch", "--limit", "1")
    assert FacepunchSnapshot.objects.get().source_url == original
