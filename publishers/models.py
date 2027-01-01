"""Immutable publisher documents and the downloadable files they reference."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import models
from django.urls import reverse
from django.utils.deconstruct import deconstructible

from core.archive_storage import ArchiveStorage
from core.archive_storage import preview_kind
from publishers.sources import publisher_choices

if TYPE_CHECKING:
    from typing import Literal


@deconstructible
class PublisherStorage(ArchiveStorage):
    """Use one content-addressed file store across all publishers."""

    media_prefix = "publishers/media/"
    private_prefix = "publishers/source/"


class Snapshot(models.Model):
    """One public revision of a guide, post or article.

    Keep the two halves of a Warships article together. For Naver, only
    the public post fields are retained, never the surrounding user records.
    """

    publisher = models.CharField(max_length=32, choices=publisher_choices)
    source_key = models.CharField(max_length=512)
    source_url = models.URLField(max_length=2048)
    aliases = models.JSONField(default=list)
    final_url = models.URLField(max_length=2048)
    body_url = models.URLField(max_length=2048, blank=True)
    archive_url = models.URLField(max_length=2048, blank=True)
    locale = models.CharField(max_length=16)
    article_id = models.CharField(max_length=255)
    title = models.TextField()
    captured_at = models.DateTimeField(db_index=True)
    published_at = models.DateTimeField(null=True)
    revised_at = models.DateTimeField(null=True)
    raw_json = models.BinaryField(default=bytes)
    html = models.BinaryField(default=bytes)
    content = models.JSONField()
    fingerprint = models.CharField(max_length=64)
    twitch_campaigns = models.ManyToManyField(
        "twitch.DropCampaign",
        related_name="publisher_snapshots",
        blank=True,
    )
    kick_campaigns = models.ManyToManyField(
        "kick.KickDropCampaign",
        related_name="publisher_snapshots",
        blank=True,
    )
    chzzk_campaigns = models.ManyToManyField(
        "chzzk.ChzzkCampaign",
        related_name="publisher_snapshots",
        blank=True,
    )

    class Meta:
        ordering = ["-captured_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["source_key", "fingerprint"],
                name="publisher_revision_unique",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.title} ({self.captured_at.isoformat()})"


class Asset(models.Model):
    """An ordered media reference, including failures for a later retry."""

    snapshot = models.ForeignKey(
        Snapshot,
        on_delete=models.CASCADE,
        related_name="assets",
    )
    url = models.URLField(max_length=2048)
    role = models.CharField(max_length=32)
    caption = models.TextField(blank=True)
    final_url = models.URLField(max_length=2048, blank=True)
    file = models.FileField(storage=PublisherStorage(), blank=True)
    content_type = models.CharField(max_length=255, blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    size = models.PositiveIntegerField(null=True)
    width = models.PositiveIntegerField(null=True)
    height = models.PositiveIntegerField(null=True)
    downloaded_at = models.DateTimeField(null=True)
    download_source = models.CharField(max_length=16, blank=True)
    error = models.TextField(blank=True)
    twitch_benefits = models.ManyToManyField(
        "twitch.DropBenefit",
        related_name="publisher_assets",
        blank=True,
    )
    kick_rewards = models.ManyToManyField(
        "kick.KickReward",
        related_name="publisher_assets",
        blank=True,
    )
    chzzk_rewards = models.ManyToManyField(
        "chzzk.ChzzkReward",
        related_name="publisher_assets",
        blank=True,
    )

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["snapshot", "url"],
                name="publisher_asset_unique",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.snapshot_id}: {self.url}"

    @property
    def kind(self) -> str:
        """The preview type only for media verified at download time."""
        return preview_kind(self)

    @property
    def download_url(self) -> str | None:
        """The original file or a private attachment endpoint."""
        if self.error or not self.file:
            return None
        if self.kind:
            return self.file.url
        return reverse("publishers:asset", args=[self.snapshot_id, self.pk])

    @classmethod
    def latest_image_for(
        cls,
        relation: Literal["twitch_benefits", "kick_rewards", "chzzk_rewards"],
    ) -> models.Subquery:
        """Prefer original single-item illustrations over small platform previews.

        Returns:
            The matching archived records and their public metadata.
        """
        images = cls.objects.filter(
            **{relation: models.OuterRef("pk")},
            error="",
            role="reward",
            content_type__startswith="image/",
            file__startswith=PublisherStorage.media_prefix,
            width__gt=160,
            height__gt=160,
        ).order_by("-snapshot__captured_at", "-width", "pk")
        return models.Subquery(
            images.values("file")[:1],
            output_field=models.CharField(),
        )

    @classmethod
    def latest_video_for(
        cls,
        relation: Literal["twitch_benefits", "kick_rewards", "chzzk_rewards"],
    ) -> models.Subquery:
        """Only exact reward matches can supply animated artwork.

        Returns:
            The matching archived records and their public metadata.
        """
        videos = cls.objects.filter(
            **{relation: models.OuterRef("pk")},
            error="",
            content_type="video/mp4",
            file__endswith=".mp4",
            role="reward",
            file__startswith=PublisherStorage.media_prefix,
        ).order_by("-snapshot__captured_at", "pk")
        return models.Subquery(
            videos.values("file")[:1],
            output_field=models.CharField(),
        )
