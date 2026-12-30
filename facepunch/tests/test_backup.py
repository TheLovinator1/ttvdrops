"""Verify that backup_db preserves Facepunch records independently of media storage."""

from __future__ import annotations

import json
import shutil
from compression import zstd
from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING

import pytest
from django.core.management import call_command
from django.urls import reverse

from facepunch.models import FacepunchAsset
from facepunch.models import FacepunchSnapshot
from facepunch.storage import save_content
from kick.models import KickCategory
from kick.models import KickDropCampaign
from kick.models import KickReward
from twitch.models import DropBenefit

if TYPE_CHECKING:
    from pathlib import Path

    from django.test import Client
    from pytest_django.fixtures import Settings

postgres_tools = pytest.mark.skipif(
    not (shutil.which("pg_dump") and shutil.which("pg_restore")),
    reason="PostgreSQL client tools are not available",
)
HTML = b"<h1>Rustmas</h1>\x00\xff"
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"
SCRIPT = b"const example = 'script';"


@pytest.fixture
def capture(settings: Settings, tmp_path: Path) -> FacepunchSnapshot:
    settings.DATA_DIR = tmp_path
    settings.MEDIA_ROOT = tmp_path / "media"
    return FacepunchSnapshot.objects.create(
        platform="kick",
        captured_at=datetime(2026, 12, 24, 19, 30, 45, tzinfo=UTC),
        source_url="https://kick.facepunch.com/",
        html=HTML,
        content={"drop_stats": {"items": {"123": 42}, "accounts": 37}},
    )


def _save(
    snapshot: FacepunchSnapshot,
    url: str,
    data: bytes,
    mime: str,
) -> FacepunchAsset:
    asset = FacepunchAsset(snapshot=snapshot, url=f"{snapshot.source_url}{url}")
    save_content(asset, data, mime)
    asset.save()
    return asset


@postgres_tools
@pytest.mark.django_db(transaction=True)
def test_dataset_includes_html_claims_links_and_file_paths(
    capture: FacepunchSnapshot,
    client: Client,
    settings: Settings,
    tmp_path: Path,
) -> None:
    campaign = KickDropCampaign.objects.create(
        kick_id="rust-kick",
        name="Rustmas",
        category=KickCategory.objects.create(kick_id=12, name="Rust"),
    )
    reward = KickReward.objects.create(
        kick_id="reward",
        name="Hammer",
        campaign=campaign,
    )
    capture.kick_campaigns.add(campaign)
    capture.kick_rewards.add(reward)
    video = _save(capture, "hammer.mp4", MP4, "video/mp4")
    video.kick_rewards.add(reward)
    script = _save(capture, "scripts.js", SCRIPT, "text/javascript")
    FacepunchAsset.objects.create(
        snapshot=capture,
        url="https://kick.facepunch.com/lost.png",
        error="404",
    )

    twitch = FacepunchSnapshot.objects.create(
        platform="twitch",
        captured_at=capture.captured_at,
        source_url="https://twitch.facepunch.com/",
        html=HTML,
    )
    benefit = DropBenefit.objects.create(twitch_id="game_CUSTOM_ID_123", name="Hammer")
    twitch.twitch_benefits.add(benefit)
    shared = _save(twitch, "hammer.mp4", MP4, "video/mp4")
    shared.twitch_benefits.add(benefit)
    # A worker exporting the database may have no access to the media mount.
    FacepunchAsset.objects.create(
        snapshot=twitch,
        url="https://twitch.facepunch.com/not-mounted.png",
        file="facepunch/media/not-mounted.png",
        content_type="image/png",
    )

    settings.PAGE_CACHE_ENABLED = True
    assert (
        b"No dataset backups found"
        in client.get(reverse("core:dataset_backups")).content
    )
    call_command("backup_db", prefix="rust")
    directory = tmp_path / "datasets"
    sql_dump = next(directory.glob("rust-*.sql.zst"))
    prefix = sql_dump.name.removesuffix(".sql.zst")
    with zstd.open(sql_dump, "rt") as handle:
        sql = handle.read()
    assert 'INSERT INTO "public"."facepunch_snapshot"' in sql
    assert 'INSERT INTO "public"."facepunch_asset_twitch_benefits"' in sql
    assert HTML.hex() in sql

    with zstd.open(directory / f"{prefix}.json.zst", "rt") as handle:
        data = json.load(handle)
    snapshots = {row["platform"]: row for row in data["facepunch_snapshot"]}
    assert bytes.fromhex(snapshots["kick"]["html"]) == HTML
    assert snapshots["kick"]["content"] == capture.content
    assert {row["file"] for row in data["facepunch_asset"]} == {
        video.file.name,
        script.file.name,
        "facepunch/media/not-mounted.png",
        "",
    }
    assert (
        data["facepunch_snapshot_kick_campaigns"][0]["kickdropcampaign_id"]
        == campaign.pk
    )
    assert data["facepunch_snapshot_kick_rewards"][0]["kickreward_id"] == reward.pk
    assert data["facepunch_snapshot_twitch_benefits"][0]["dropbenefit_id"] == benefit.pk
    assert data["facepunch_asset_kick_rewards"][0]["facepunchasset_id"] == video.pk
    assert data["facepunch_asset_twitch_benefits"][0]["facepunchasset_id"] == shared.pk

    assert {path.name for path in directory.iterdir()} == {
        f"{prefix}.sql.zst",
        f"{prefix}.json.zst",
    }
    page = client.get(reverse("core:dataset_backups"))
    assert sql_dump.name.encode() in page.content
    assert b'href="/media/facepunch/media/"' in page.content
    assert (settings.MEDIA_ROOT / video.file.name).read_bytes() == MP4
    assert (settings.DATA_DIR / script.file.name).read_bytes() == SCRIPT
