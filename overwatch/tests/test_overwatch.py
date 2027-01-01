"""Overwatch extraction, capture, linking and archive tests."""

from __future__ import annotations

import json
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING
from unittest.mock import patch

import httpx
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client
from django.urls import reverse

from overwatch.archive import load_capture
from overwatch.capture import import_snapshot
from overwatch.extract import extract_page
from overwatch.http import SITE
from overwatch.http import archive_location
from overwatch.http import download
from overwatch.models import OverwatchAsset
from overwatch.models import OverwatchSnapshot
from overwatch.storage import MEDIA_PREFIX
from overwatch.storage import save_content
from twitch.models import DropBenefit
from twitch.models import DropCampaign
from twitch.models import Game
from twitch.models import TimeBasedDrop

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from unittest.mock import _patch

    from pytest_django.fixtures import Settings

CAPTURED = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
PNG = b"\x89PNG\r\n\x1a\n" + b"test-image"
PNG_URL = "https://a.storyblok.com/f/267720/2458x2458/aaeb/candle.png"
HERO_URL = "https://a.storyblok.com/f/267720/2842x2000/5e44/faq-hero-bg.png"

pytestmark = pytest.mark.usefixtures("archive_dirs")


@pytest.fixture
def archive_dirs(settings: Settings, tmp_path: Path) -> None:
    settings.DATA_DIR = tmp_path
    settings.MEDIA_ROOT = tmp_path / "media"


def _element(tag: str, props: dict | None = None) -> list:
    return ["$", tag, None, props or {}]


def _section(identifier: str, children: list) -> list:
    return _element("section", {"id": identifier, "children": children})


def _page(*, title: str = "2026 Overwatch Esports Viewership Incentives") -> bytes:
    group = _element(
        "div",
        {
            "children": [
                _element(
                    "div",
                    {
                        "className": "font-bignoodletoooblique text-[38px]",
                        "children": "2026 OWCS Stage 3 Playoffs Rewards (10/30 - 11/22)",
                    },
                ),
                _element(
                    "div",
                    {
                        "className": "font-config text-[18px] text-white/80",
                        "children": "Tune in to the Stage 3 Playoffs to earn rewards:",
                    },
                ),
                _element(
                    "div",
                    {
                        "className": "grid grid-cols-2",
                        "children": [
                            _element(
                                "article",
                                {
                                    "className": "card",
                                    "children": [
                                        _element("$L14", {"src": PNG_URL}),
                                        _element(
                                            "span",
                                            {
                                                "className": "line-clamp-2",
                                                "children": "Candlelit Spray",
                                            },
                                        ),
                                        _element(
                                            "div",
                                            {
                                                "className": "font-config text-[14px] font-bold",
                                                "children": "Watch 1 Hour",
                                            },
                                        ),
                                    ],
                                },
                            ),
                        ],
                    },
                ),
            ],
        },
    )
    hero = _section(
        "",
        [
            _element("h1", {"children": title}),
            _element(
                "div",
                {
                    "dangerouslySetInnerHTML": {
                        "__html": "<p>Do you love Overwatch Esports?</p>",
                    },
                },
            ),
            _element("$L14", {"src": HERO_URL}),
        ],
    )
    howto = _section(
        "how",
        [
            _element("h2", {"children": "HOW IT WORKS"}),
            _element(
                "div",
                {
                    "className": "relative bg-[#fafafa]",
                    "children": [
                        _element(
                            "span",
                            {
                                "className": "bignoodletoo-d-s",
                                "children": "SIGN UP",
                            },
                        ),
                        _element(
                            "span",
                            {
                                "className": "bignoodletoo-m-l",
                                "children": "Create your account",
                            },
                        ),
                        _element(
                            "a",
                            {
                                "href": "https://blizzard.com/account/creation/",
                                "children": "REGISTER",
                            },
                        ),
                    ],
                },
            ),
            _element(
                "p",
                {
                    "dangerouslySetInnerHTML": {
                        "__html": 'Requires Overwatch. <a href="/faq">FAQ</a>',
                    },
                },
            ),
        ],
    )
    rewards = _section(
        "rewards",
        [
            _element(
                "div",
                {
                    "className": "font-bignoodletoooblique text-[44px]",
                    "children": "VIEWERSHIP INCENTIVES & ATTENDEE REWARDS",
                },
            ),
            group,
        ],
    )
    faq = _section(
        "faq",
        [
            _element(
                "$L15",
                {
                    "question": "What are the dates of the Drops?",
                    "children": _element(
                        "div",
                        {
                            "dangerouslySetInnerHTML": {
                                "__html": "See each <strong>Rewards Section</strong>.",
                            },
                        },
                    ),
                },
            ),
        ],
    )
    row = _element(
        "div",
        {"children": [hero, howto, rewards, faq]},
    )
    payload = f"0:{json.dumps(row)}\n"
    script = f"self.__next_f.push({json.dumps([1, payload])})</script>"
    return (
        "<!doctype html><html><body><main>rendered shell</main>"
        f"<script>{script}</script></body></html>"
    ).encode()


def _http(handler: Callable[[httpx.Request], httpx.Response]) -> _patch:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return patch("httpx.Client", return_value=client)


def _asset_server(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith(".png") or request.url.path.endswith(".jpg"):
        return httpx.Response(
            200,
            content=PNG,
            headers={"Content-Type": "image/png"},
        )
    return httpx.Response(404)


def _campaign(*, start: datetime, end: datetime) -> tuple[DropCampaign, DropBenefit]:
    game = Game.objects.create(
        twitch_id="ow",
        name="Overwatch",
        display_name="Overwatch",
    )
    campaign = DropCampaign.objects.create(
        twitch_id="ow-campaign",
        name="OWCS Stage 3 Playoffs",
        game=game,
        start_at=start,
        end_at=end,
    )
    drop = TimeBasedDrop.objects.create(
        twitch_id="ow-drop",
        name="Watch 1 Hour",
        campaign=campaign,
        required_minutes_watched=60,
    )
    benefit = DropBenefit.objects.create(
        twitch_id="ow-benefit",
        name="Candlelit Satya Spray",
        game=game,
        image_asset_url="https://static-cdn.jtvnw.net/candle.png",
    )
    drop.benefits.add(benefit)
    return campaign, benefit


def test_extracts_rsc_rewards_faq_and_relevant_assets() -> None:
    content, assets = extract_page(SITE, _page(), date(2026, 12, 31))
    assert content["title"] == "2026 Overwatch Esports Viewership Incentives"
    assert content["rewards_heading"] == "VIEWERSHIP INCENTIVES & ATTENDEE REWARDS"
    assert content["summary"] == {
        "title": "2026 Overwatch Esports Viewership Incentives",
        "groups": 1,
        "rewards": 1,
        "faq": 1,
        "starts_on": "2026-10-30",
        "ends_on": "2026-11-22",
    }
    group = content["groups"][0]
    assert group["title"].startswith("2026 OWCS")
    assert group["description"].startswith("Tune in")
    assert group["rewards"] == [
        {
            "name": "Candlelit Spray",
            "watch_time": "Watch 1 Hour",
            "image_url": PNG_URL,
        },
    ]
    assert content["faq"] == [
        {
            "question": "What are the dates of the Drops?",
            "answer_html": "See each <strong>Rewards Section</strong>.",
            "answer_text": "See each Rewards Section.",
        },
    ]
    assert content["steps"][0]["title"] == "SIGN UP"
    assert "Requires Overwatch" in content["notes"][-1]["text"]
    assert assets == {PNG_URL, HERO_URL}


def test_extract_dom_fallback_preserves_guide_sections() -> None:
    page = b"""
    <section><h1>Overwatch Guide</h1><img src="https://a.storyblok.com/hero.png"></section>
    <section><div class="text-[44px]">REWARDS</div>
      <div><div class="text-[38px]">Event Rewards (1/2 - 1/3)</div>
        <div class="card"><img src="https://a.storyblok.com/reward.png">
          <span class="line-clamp-2">Reward Name</span>
          <div class="font-config text-[14px] font-bold">Watch 2 Hours</div>
        </div>
      </div>
    </section>
    <section id="faq"><div class="group">
      <span class="uppercase">Question?</span>
      <div class="p-4 text-black">Answer text.</div>
    </div></section>
    """
    content, assets = extract_page(SITE, page, date(2026, 1, 2))
    assert content["title"] == "Overwatch Guide"
    assert content["groups"][0]["rewards"][0]["name"] == "Reward Name"
    assert content["groups"][0]["rewards"][0]["watch_time"] == "Watch 2 Hours"
    assert content["faq"][0]["question"] == "Question?"
    assert "Answer text." in content["faq"][0]["answer_text"]
    assert {
        "https://a.storyblok.com/hero.png",
        "https://a.storyblok.com/reward.png",
    } <= assets


@pytest.mark.django_db
def test_import_links_campaign_and_serves_archive_and_api(
    client: Client,
    tmp_path: Path,
) -> None:
    campaign, benefit = _campaign(
        start=datetime(2026, 10, 30, 0, tzinfo=UTC),
        end=datetime(2026, 11, 23, 0, tzinfo=UTC),
    )
    saved = tmp_path / "guide.html"
    saved.write_bytes(_page())
    with _http(_asset_server):
        call_command(
            "import_overwatch",
            html=saved,
            captured_at=CAPTURED.isoformat(),
        )

    snapshot = OverwatchSnapshot.objects.get()
    assert list(snapshot.twitch_campaigns.all()) == [campaign]
    assert list(snapshot.twitch_benefits.all()) == [benefit]
    asset = snapshot.assets.get(url=PNG_URL)
    assert asset.file.name.startswith("overwatch/media/")
    assert asset.content_type == "image/png"
    assert list(asset.twitch_benefits.all()) == [benefit]
    assert (
        benefit.with_facepunch_video().get(pk=benefit.pk).image_best_url
        == asset.file.url
    )

    detail = client.get(reverse("overwatch:detail", args=[snapshot.pk]))
    assert detail.status_code == 200
    assert detail["X-Robots-Tag"] == "noindex, nofollow"
    assert b'name="robots" content="noindex, nofollow"' in detail.content
    assert asset.file.url.encode() in detail.content
    assert b"Candlelit Spray" in detail.content
    assert b'name="description"' in detail.content
    assert b"archived Overwatch esports rewards" in detail.content
    assert b'href="https://ttvdrops.org/overwatch/' in detail.content
    assert b'class="overview-row overwatch-group"' in detail.content
    assert b'href="#rewards"' in detail.content
    assert b"Watch 1 Hour" in detail.content
    assert b"What are the dates of the Drops?" in detail.content
    assert (
        reverse("twitch:campaign_detail", args=[campaign.twitch_id]).encode()
        in detail.content
    )
    assert (
        reverse("overwatch:asset", args=[snapshot.pk, asset.pk]).encode()
        not in detail.content
    )

    redirect = client.get(reverse("overwatch:asset", args=[snapshot.pk, asset.pk]))
    assert redirect.status_code == 302
    assert redirect["Location"] == asset.file.url

    html = client.get(reverse("overwatch:html", args=[snapshot.pk]))
    assert b"".join(html) == saved.read_bytes()
    assert html["Content-Disposition"].startswith("attachment;")
    assert html["X-Content-Type-Options"] == "nosniff"

    data = client.get(reverse("overwatch:data", args=[snapshot.pk]))
    payload = json.loads(b"".join(data))
    api = client.get(f"/api/v1/overwatch/snapshots/{snapshot.pk}/")
    assert api.json() == payload
    assert payload["campaign_ids"] == [campaign.twitch_id]
    reward = payload["campaign"]["groups"][0]["rewards"][0]
    assert reward["image_download"].startswith(f"http://testserver{asset.file.url}")
    assert payload["campaign"]["hero_image"] == HERO_URL
    assert client.get("/api/v1/overwatch/").json()["unique_images"] == 1

    campaign_page = client.get(
        reverse("twitch:campaign_detail", args=[campaign.twitch_id]),
    )
    assert (
        reverse("overwatch:detail", args=[snapshot.pk]).encode()
        not in campaign_page.content
    )
    assert asset.file.url.encode() in campaign_page.content
    benefit_page = client.get(
        reverse("twitch:benefit_detail", args=[benefit.twitch_id]),
    )
    assert (
        reverse("overwatch:detail", args=[snapshot.pk]).encode()
        not in benefit_page.content
    )
    assert asset.file.url.encode() in benefit_page.content


@pytest.mark.django_db
def test_automatic_linking_requires_overwatch_dates_and_reward_match(
    tmp_path: Path,
) -> None:
    game = Game.objects.create(twitch_id="other", name="Other")
    other = DropCampaign.objects.create(
        twitch_id="other-campaign",
        name="Other Game",
        game=game,
        start_at=datetime(2026, 10, 30, tzinfo=UTC),
        end_at=datetime(2026, 11, 23, tzinfo=UTC),
    )
    overwatch = Game.objects.create(twitch_id="ow", name="Overwatch")
    outside = DropCampaign.objects.create(
        twitch_id="outside",
        name="Outside dates",
        game=overwatch,
        start_at=datetime(2026, 9, 1, tzinfo=UTC),
        end_at=datetime(2026, 9, 30, tzinfo=UTC),
    )
    saved = tmp_path / "guide.html"
    saved.write_bytes(_page())
    with _http(_asset_server):
        call_command("import_overwatch", html=saved, captured_at=CAPTURED.isoformat())
    snapshot = OverwatchSnapshot.objects.get()
    assert not snapshot.twitch_campaigns.exists()
    assert not other.overwatch_snapshots.exists()
    assert not outside.overwatch_snapshots.exists()

    # A manual override links a known campaign even when dates do not overlap.
    call_command("link_overwatch", snapshot=snapshot.pk, campaign=outside.twitch_id)
    assert list(snapshot.twitch_campaigns.all()) == [outside]


@pytest.mark.django_db
def test_wayback_import_uses_archive_and_original_url(tmp_path: Path) -> None:
    original = "https://esports.overwatch.com/en-us/rewards/"
    page_url = archive_location(CAPTURED, original)
    requests: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requests.append(url)
        if url.startswith("https://web.archive.org/cdx/"):
            return httpx.Response(
                200,
                json=[
                    ["timestamp", "original"],
                    [CAPTURED.strftime("%Y%m%d%H%M%S"), original],
                ],
            )
        if url == page_url:
            return httpx.Response(
                200,
                content=_page(),
                headers={"Content-Type": "text/html"},
            )
        asset_url = url.removeprefix("https://web.archive.org/web/")
        if asset_url.endswith(".png") or "/https://a.storyblok.com/" in url:
            return httpx.Response(
                200,
                content=PNG,
                headers={"Content-Type": "image/png"},
            )
        return httpx.Response(404)

    with _http(serve):
        call_command("import_overwatch_wayback")
    snapshot = OverwatchSnapshot.objects.get()
    assert snapshot.source_url == original
    assert snapshot.archive_url == page_url
    assert snapshot.assets.exclude(file="").count() == 2


@pytest.mark.django_db
def test_storage_rejects_html_and_invalid_media(tmp_path: Path) -> None:
    snapshot = OverwatchSnapshot.objects.create(
        captured_at=CAPTURED,
        source_url=SITE,
        html=b"<p>Guide</p>",
    )
    asset = OverwatchAsset.objects.create(snapshot=snapshot, url=PNG_URL)
    with pytest.raises(ValueError, match="empty response or HTML"):
        save_content(asset, b"<html>blocked</html>", "text/html")
    with pytest.raises(ValueError, match="do not match"):
        save_content(asset, b"not png", "image/png")
    with (
        httpx.Client(transport=httpx.MockTransport(_asset_server)) as http,
        pytest.raises(ValueError, match="Cannot archive"),
    ):
        import_snapshot(captured_at=CAPTURED, html=b"  ", client=http)


def test_import_rejects_naive_capture_time(tmp_path: Path) -> None:
    saved = tmp_path / "guide.html"
    saved.write_bytes(_page())
    with pytest.raises(CommandError, match="timezone"):
        call_command("import_overwatch", html=saved, captured_at="2026-12-31T12:00:00")


@pytest.mark.django_db
def test_retry_recovers_failed_asset_and_drops_obsolete_failed_entry(
    tmp_path: Path,
) -> None:
    def fail_hero(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("faq-hero-bg.png"):
            return httpx.Response(500)
        return _asset_server(request)

    saved = tmp_path / "guide.html"
    saved.write_bytes(_page())
    with _http(fail_hero), pytest.raises(CommandError, match="Retry missing files"):
        call_command("import_overwatch", html=saved, captured_at=CAPTURED.isoformat())

    snapshot = OverwatchSnapshot.objects.get()
    hero = snapshot.assets.get(url=HERO_URL)
    assert hero.error
    assert not hero.file
    snapshot.assets.create(url="https://a.storyblok.com/obsolete.png", error="old")

    with _http(_asset_server):
        call_command("import_overwatch", retry=snapshot.pk)

    snapshot.refresh_from_db()
    hero = snapshot.assets.get(url=HERO_URL)
    assert hero.file
    assert not hero.error
    assert not snapshot.assets.filter(url__endswith="obsolete.png", file="").exists()


def test_http_rejects_disallowed_redirect_and_partial_response() -> None:
    def redirect(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a.storyblok.com":
            return httpx.Response(
                302,
                headers={"Location": "https://evil.example/file.png"},
            )
        return httpx.Response(200, content=b"unexpected")

    with (
        httpx.Client(transport=httpx.MockTransport(redirect)) as http,
        pytest.raises(ValueError, match="Disallowed archive destination"),
    ):
        download(
            http,
            PNG_URL,
            hosts=frozenset({"a.storyblok.com"}),
        )

    def complete_partial(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            206,
            content=PNG,
            headers={"Content-Range": f"bytes 0-{len(PNG) - 1}/{len(PNG)}"},
        )

    with httpx.Client(transport=httpx.MockTransport(complete_partial)) as http:
        data, _mime = download(http, PNG_URL, hosts=frozenset({"a.storyblok.com"}))
        assert data == PNG

    def incomplete_partial(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            206,
            content=PNG[:4],
            headers={"Content-Range": f"bytes 0-{len(PNG) - 1}/{len(PNG)}"},
        )

    with (
        httpx.Client(transport=httpx.MockTransport(incomplete_partial)) as http,
        pytest.raises(ValueError, match="Partial response length"),
    ):
        download(http, PNG_URL, hosts=frozenset({"a.storyblok.com"}))


@pytest.mark.django_db
def test_identical_assets_share_storage_and_video_preview_wins(
    tmp_path: Path,
) -> None:

    snapshot = OverwatchSnapshot.objects.create(
        captured_at=CAPTURED,
        source_url=SITE,
        html=b"<p>Guide</p>",
        content={
            "title": "Guide",
            "groups": [
                {
                    "title": "Event (10/30 - 11/22)",
                    "description": "",
                    "starts_on": "2026-10-30",
                    "ends_on": "2026-11-22",
                    "rewards": [
                        {
                            "name": "Spray",
                            "watch_time": "Watch 1 Hour",
                            "image_url": PNG_URL,
                        },
                    ],
                },
            ],
            "faq": [],
        },
    )
    first = OverwatchAsset.objects.create(snapshot=snapshot, url=PNG_URL)
    save_content(first, PNG, "image/png")
    first.save()
    second = OverwatchSnapshot.objects.create(
        captured_at=CAPTURED + timedelta(hours=1),
        source_url=SITE,
        html=b"<p>Guide</p>",
        content=snapshot.content,
    )
    duplicate = OverwatchAsset.objects.create(snapshot=second, url=HERO_URL)
    save_content(duplicate, PNG, "image/png")
    duplicate.save()
    assert first.file.name == duplicate.file.name
    assert first.file.name.startswith(MEDIA_PREFIX)

    mp4 = b"\x00\x00\x00\x1cftypmp42" + b"video" + b"x" * 11
    video = OverwatchAsset.objects.create(snapshot=second, url=PNG_URL)
    save_content(video, mp4, "video/mp4")
    video.save()

    _snapshot, _assets, campaign = load_capture(
        OverwatchSnapshot.objects.filter(pk=second.pk),
    )
    reward = campaign["groups"][0]["rewards"][0]
    assert reward["video"] == video
    detail = Client().get(reverse("overwatch:detail", args=[second.pk]))
    assert b"<video" in detail.content
    assert video.file.url.encode() in detail.content
