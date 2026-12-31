import re
from pathlib import PurePosixPath
from typing import TYPE_CHECKING
from typing import Literal
from urllib.parse import urlsplit

from django.db import models
from django.urls import reverse

from overwatch.storage import OverwatchStorage
from overwatch.storage import preview_kind


class OverwatchSnapshot(models.Model):
    """An immutable capture of the Overwatch rewards guide and its content."""

    if TYPE_CHECKING:
        assets: models.Manager[OverwatchAsset]
        summary: dict | None

    captured_at = models.DateTimeField()
    source_url = models.URLField(max_length=2048)
    archive_url = models.URLField(max_length=2048, blank=True)
    html = models.BinaryField()
    content = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    twitch_campaigns = models.ManyToManyField(
        "twitch.DropCampaign",
        related_name="overwatch_snapshots",
        blank=True,
    )
    twitch_benefits = models.ManyToManyField(
        "twitch.DropBenefit",
        related_name="overwatch_snapshots",
        blank=True,
    )

    class Meta:
        db_table = "overwatch_snapshot"
        constraints = [
            models.UniqueConstraint(
                fields=["source_url", "captured_at"],
                name="overwatch_snapshot_unique",
            ),
        ]
        ordering = ["-captured_at"]

    def __str__(self) -> str:
        return f"Overwatch rewards at {self.captured_at.isoformat()}"


class OverwatchAsset(models.Model):
    """An asset referenced by a snapshot, including failed downloads."""

    snapshot = models.ForeignKey(
        OverwatchSnapshot,
        on_delete=models.CASCADE,
        related_name="assets",
    )
    url = models.URLField(max_length=2048)
    file = models.FileField(storage=OverwatchStorage(), blank=True)
    content_type = models.CharField(max_length=255, blank=True)
    download_source = models.CharField(max_length=10, blank=True)
    error = models.TextField(blank=True)
    twitch_benefits = models.ManyToManyField(
        "twitch.DropBenefit",
        related_name="overwatch_assets",
        blank=True,
    )

    class Meta:
        db_table = "overwatch_asset"
        constraints = [
            models.UniqueConstraint(
                fields=["snapshot", "url"],
                name="overwatch_asset_unique",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.snapshot_id}: {self.url}"

    @property
    def download_url(self) -> str | None:
        """Direct media URL or the attachment route for source files."""
        if self.error or not self.file:
            return None
        if preview_kind(self):
            return self.file.url
        return reverse("overwatch:asset", args=[self.snapshot_id, self.pk])

    @property
    def download_name(self) -> str:
        """Original filename for a downloaded copy of the archived file."""
        name = PurePosixPath(urlsplit(self.url).path).name
        return re.sub(r"[^a-zA-Z0-9._-]", "_", name).strip(".") or f"asset-{self.pk}"

    @classmethod
    def latest_image_for(
        cls,
        relation: Literal["twitch_benefits"],
    ) -> models.Subquery:
        """Return the latest downloaded image per reward in the enclosing query."""
        files = (
            cls.objects
            .filter(
                **{relation: models.OuterRef("pk")},
                content_type__startswith="image/",
                error="",
            )
            .exclude(file="")
            .order_by("-snapshot__captured_at", "pk")
        )
        return models.Subquery(
            files.values("file")[:1],
            output_field=models.CharField(),
        )

    @classmethod
    def latest_video_for(
        cls,
        relation: Literal["twitch_benefits"],
    ) -> models.Subquery:
        """Return the latest downloaded MP4 per reward in the enclosing query."""
        files = cls.objects.filter(
            **{relation: models.OuterRef("pk")},
            content_type="video/mp4",
            file__endswith=".mp4",
            error="",
        ).order_by("-snapshot__captured_at", "pk")
        return models.Subquery(
            files.values("file")[:1],
            output_field=models.CharField(),
        )
