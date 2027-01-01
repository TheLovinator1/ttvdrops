import datetime
import logging
import re
from collections import OrderedDict
from typing import TYPE_CHECKING
from typing import Any
from typing import Self

import auto_prefetch
import pghistory
from django.conf import settings
from django.contrib.postgres.indexes import GinIndex
from django.core.files.storage import default_storage
from django.db import models
from django.db.models import Count
from django.db.models import Exists
from django.db.models import F
from django.db.models import Max
from django.db.models import OuterRef
from django.db.models import Prefetch
from django.db.models import Q
from django.db.models import Subquery
from django.db.models.functions import Coalesce
from django.db.models.functions import Length
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.text import slugify
from django.utils.timesince import timesince

from facepunch.models import FacepunchAsset
from overwatch.models import OverwatchAsset
from publishers.models import Asset as PublisherAsset
from twitch.utils import normalize_twitch_image_url

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.db.models import QuerySet


logger: logging.Logger = logging.getLogger("ttvdrops")


def _is_default_campaign_image_url(url: str) -> bool:
    """Return True when the URL is Twitch's placeholder campaign image."""
    default_campaign_image_url = (
        "https://static-cdn.jtvnw.net/twitch-quests-assets/CAMPAIGN/default.png"
    )
    return url.rstrip("/") == default_campaign_image_url


def _external_slug(value: str) -> str:
    """Build a URL slug the way external Twitch drops sites do.

    Args:
        value: Campaign or game name.

    Returns:
        Lowercase, hyphen-separated slug.
    """
    normalized: str = re.sub(r"[^\w]+", "-", value)
    return slugify(normalized).strip("-")


def _external_tracker_links(
    *,
    game_slug: str,
    dropscope_url: str,
    fenris_url: str,
    ttv_alerts_url: str,
) -> list[dict[str, str]]:
    """Build links to external Twitch drops trackers.

    Args:
        game_slug: Twitch game slug.
        dropscope_url: DropScope URL for the game or campaign.
        fenris_url: Fenris Apps URL for the game or campaign.
        ttv_alerts_url: ttv-alerts URL for the game or campaign.

    Returns:
        Tracker names and URLs.
    """
    return [
        {"name": "DropScope", "url": dropscope_url},
        {
            "name": "Drop Lookout",
            "url": (
                "https://www.botscabin.com/drop-lookout/drops/"
                f"{game_slug.replace('-', '')}"
            ),
        },
        {
            "name": "DropHunter",
            "url": (f"https://drophunter.app/drops/{game_slug}?src=ttvdrops.org"),
        },
        {"name": "twitchdrops.app", "url": f"https://twitchdrops.app/game/{game_slug}"},
        {"name": "Fenris Apps", "url": fenris_url},
        {"name": "ttv-alerts", "url": ttv_alerts_url},
    ]


def _track_history[T: models.Model](
    *,
    exclude: list[str] | None = None,
) -> Callable[[type[T]], type[T]]:
    """Track insert/update/delete snapshots for an archive model.

    Args:
        exclude: Model fields that should not be copied into event snapshots.

    Returns:
        The configured pghistory tracking decorator.
    """
    excluded: list[str] = ["added_at", "updated_at", *(exclude or [])]
    return pghistory.track(
        pghistory.InsertEvent("created"),
        pghistory.UpdateEvent("updated"),
        pghistory.DeleteEvent("deleted"),
        exclude=excluded,
        meta={
            "indexes": [
                models.Index(fields=["-pgh_created_at"]),
            ],
        },
    )


def _format_minutes(minutes: int) -> str:
    """Format a raw minute count as a compact human string (e.g., '8h 30m').

    Django's builtin ``timesince`` only accepts datetimes, so raw minute counts
    need this tiny helper; nothing else in the project formats minute integers.

    Returns:
        Compact duration string like '8h 30m' or '45m'.
    """
    hours, remainder = divmod(int(minutes), 60)
    if hours:
        return f"{hours}h {remainder}m" if remainder else f"{hours}h"
    return f"{minutes}m"


# MARK: Organization
@_track_history()
class Organization(auto_prefetch.Model):
    """Represents an organization on Twitch that can own drop campaigns."""

    twitch_id = models.TextField(
        help_text="The unique Twitch identifier for the organization.",
        verbose_name="Organization ID",
        editable=False,
        unique=True,
    )

    name = models.TextField(
        help_text="Display name of the organization.",
        verbose_name="Name",
        unique=True,
    )

    added_at = models.DateTimeField(
        help_text="Timestamp when this organization record was created.",
        verbose_name="Added At",
        auto_now_add=True,
        editable=False,
    )

    updated_at = models.DateTimeField(
        help_text="Timestamp when this organization record was last updated.",
        verbose_name="Updated At",
        editable=False,
        auto_now=True,
    )

    class Meta(auto_prefetch.Model.Meta):
        ordering = ["name"]
        indexes = [
            models.Index(fields=["name"]),
            models.Index(fields=["twitch_id"]),
            models.Index(fields=["added_at"]),
            models.Index(fields=["updated_at"]),
        ]

    def __str__(self) -> str:
        """Return a string representation of the organization."""
        return self.name or self.twitch_id

    @property
    def external_site_links(self) -> list[dict[str, str]]:
        """Links to external Twitch drops trackers for this organization."""
        slug: str = slugify(self.name).replace("_", "-")
        if not slug:
            return []
        return [
            {
                "name": "twitchdrops.app",
                "url": f"https://twitchdrops.app/publisher/{slug}",
            },
        ]

    @classmethod
    def for_list_view(cls) -> models.QuerySet[Organization]:
        """Return organizations with only fields needed by the org list page."""
        return cls.objects.only("twitch_id", "name").order_by("name")

    @classmethod
    def for_detail_view(cls) -> models.QuerySet[Organization]:
        """Return organizations with only fields and relations needed by detail page."""
        now = timezone.now()
        campaigns_for_game = DropCampaign.objects.filter(game_id=OuterRef("pk"))
        campaign_count_subquery = (
            campaigns_for_game
            .order_by()
            .values("game")
            .annotate(count=Count("pk"))
            .values("count")
        )
        active_count_subquery = (
            campaigns_for_game
            .filter(start_at__lte=now, end_at__gte=now)
            .order_by()
            .values("game")
            .annotate(count=Count("pk"))
            .values("count")
        )
        return cls.objects.only(
            "twitch_id",
            "name",
            "added_at",
            "updated_at",
        ).prefetch_related(
            models.Prefetch(
                "games",
                queryset=Game.objects
                .only(
                    "twitch_id",
                    "name",
                    "display_name",
                    "slug",
                    "box_art",
                    "box_art_file",
                    "box_art_width",
                    "box_art_height",
                )
                .annotate(
                    campaign_count=Coalesce(
                        Subquery(
                            campaign_count_subquery,
                            output_field=models.IntegerField(),
                        ),
                        models.Value(0),
                    ),
                    active_count=Coalesce(
                        Subquery(
                            active_count_subquery,
                            output_field=models.IntegerField(),
                        ),
                        models.Value(0),
                    ),
                )
                .prefetch_related(
                    Prefetch(
                        "owners",
                        queryset=Organization.objects.only(
                            "twitch_id",
                            "name",
                        ).order_by("name"),
                        to_attr="owners_for_detail",
                    ),
                )
                .order_by("display_name"),
                to_attr="games_for_detail",
            ),
        )

    def feed_description(self: Organization) -> str:
        """Return a description of the organization for RSS feeds."""
        name: str = self.name or "Unknown Organization"
        url: str = f"{settings.BASE_URL}{reverse('twitch:organization_detail', args=[self.twitch_id])}"

        return format_html(
            '<p>New Twitch organization added to TTVDrops:</p>\n<p><a href="{}">{}</a></p>',
            url,
            name,
        )


# MARK: Game
@_track_history()
class Game(auto_prefetch.Model):
    """Represents a game on Twitch."""

    twitch_id = models.TextField(verbose_name="Twitch game ID", unique=True)
    slug = models.TextField(
        help_text="Short unique identifier for the game.",
        verbose_name="Slug",
        max_length=200,
        blank=True,
        default="",
    )

    name = models.TextField(
        verbose_name="Name",
        blank=True,
        default="",
    )

    display_name = models.TextField(
        verbose_name="Display name",
        blank=True,
        default="",
    )

    box_art = models.URLField(  # ruff:ignore[django-nullable-model-string-field]
        verbose_name="Box art URL",
        max_length=500,
        blank=True,
        default="",
        null=True,
    )

    box_art_file = models.ImageField(
        help_text="Locally cached box art image served from this site.",
        height_field="box_art_height",
        width_field="box_art_width",
        upload_to="games/box_art/",
        blank=True,
        null=True,
    )

    box_art_width = models.PositiveIntegerField(
        help_text="Width of cached box art image in pixels.",
        editable=False,
        blank=True,
        null=True,
    )

    box_art_height = models.PositiveIntegerField(
        help_text="Height of cached box art image in pixels.",
        editable=False,
        blank=True,
        null=True,
    )

    box_art_size_bytes = models.PositiveIntegerField(
        help_text="File size of the cached box art image in bytes.",
        editable=False,
        blank=True,
        null=True,
    )

    box_art_mime_type = models.CharField(
        help_text="MIME type of the cached box art image (e.g., 'image/png').",
        editable=False,
        max_length=50,
        blank=True,
        default="",
    )

    owners = models.ManyToManyField(
        help_text="Organizations that own this game.",
        verbose_name="Organizations",
        related_name="games",
        to=Organization,
        blank=True,
    )

    added_at = models.DateTimeField(
        help_text="Timestamp when this game record was created.",
        auto_now_add=True,
    )

    updated_at = models.DateTimeField(
        help_text="Timestamp when this game record was last updated.",
        auto_now=True,
    )

    class Meta(auto_prefetch.Model.Meta):
        ordering = ["display_name"]
        indexes = [
            models.Index(fields=["display_name"]),
            models.Index(fields=["name"]),
            models.Index(fields=["slug"]),
            models.Index(fields=["twitch_id"]),
            models.Index(fields=["added_at"]),
            models.Index(fields=["updated_at"]),
            # For games_grid_view grouping by owners + display_name
            # ManyToManyField does not support direct indexing, so skip these
        ]

    def __str__(self) -> str:
        """Return a string representation of the game."""
        if (self.display_name and self.name) and (self.display_name != self.name):
            logger.warning(
                "Game display name '%s' does not match name '%s'.",
                self.display_name,
                self.name,
            )
            return f"{self.display_name} ({self.name})"
        return self.display_name or self.name or self.slug or self.twitch_id

    def get_absolute_url(self) -> str:
        """Return canonical URL to the game details page."""
        return reverse("game_detail", kwargs={"twitch_id": self.twitch_id})

    @property
    def organizations(self) -> models.QuerySet[Organization]:
        """Orgs that own games with campaigns for this game."""
        return Organization.objects.filter(games__drop_campaigns__game=self).distinct()

    @property
    def get_game_name(self) -> str:
        """The best available name for the game."""
        if self.display_name:
            return self.display_name
        if self.name:
            return self.name
        if self.slug:
            return self.slug
        return self.twitch_id

    @property
    def twitch_directory_url(self) -> str:
        """Twitch directory URL with drops filter when slug exists."""
        # TODO(TheLovinator): If no slug, get from Twitch API or IGDB?  # ruff:ignore[missing-todo-link]

        if self.slug:
            return f"https://www.twitch.tv/directory/category/{self.slug}?filter=drops"
        return ""

    @property
    def external_slug(self) -> str:
        """Slug used by external drops trackers, derived from the name when missing."""
        return self.slug or _external_slug(self.display_name or self.name)

    @property
    def external_site_links(self) -> list[dict[str, str]]:
        """Links to external Twitch drops trackers for this game."""
        game_slug: str = self.external_slug
        if not game_slug:
            return []
        return _external_tracker_links(
            game_slug=game_slug,
            dropscope_url=f"https://dropscope.games/games/{game_slug}",
            fenris_url=f"https://twitch-drops.fenrisapps.com/games/{game_slug}",
            ttv_alerts_url=f"https://ttv-alerts.com/en/drops/{game_slug}",
        )

    @property
    def box_art_best_url(self) -> str:
        """The best available URL for the game's box art (local first)."""
        try:
            if self.box_art_file and getattr(self.box_art_file, "url", None):
                return self.box_art_file.url
        except (AttributeError, OSError, ValueError) as exc:
            logger.debug("Failed to resolve Game.box_art_file url: %s", exc)
        return normalize_twitch_image_url(self.box_art or "")

    @property
    def image_best_url(self) -> str:
        """Alias for box_art_best_url to provide a common interface with benefits."""
        return self.box_art_best_url

    @property
    def dashboard_box_art_url(self) -> str:
        """Dashboard-safe box art URL without touching deferred image fields."""
        return normalize_twitch_image_url(self.box_art or "")

    @classmethod
    def for_detail_view(cls) -> models.QuerySet[Game]:
        """Return games with only fields/relations needed by game detail view."""
        return cls.objects.only(
            "twitch_id",
            "slug",
            "name",
            "display_name",
            "box_art",
            "box_art_file",
            "box_art_width",
            "box_art_height",
            "added_at",
            "updated_at",
        ).prefetch_related(
            Prefetch(
                "owners",
                queryset=Organization.objects.only("twitch_id", "name").order_by(
                    "name",
                ),
                to_attr="owners_for_detail",
            ),
        )

    @classmethod
    def with_campaign_counts(
        cls,
        now: datetime.datetime,
        *,
        with_campaigns_only: bool = False,
    ) -> models.QuerySet[Game]:
        """Return games annotated with total/active campaign counts.

        Args:
            now: Current timestamp used to evaluate active campaigns.
            with_campaigns_only: If True, include only games with at least one campaign.

        Returns:
            QuerySet optimized for games list/grid rendering.
        """
        campaigns_for_game = DropCampaign.objects.filter(
            game_id=models.OuterRef("pk"),
        )
        campaign_count_subquery = (
            campaigns_for_game
            .order_by()
            .values("game_id")
            .annotate(total=models.Count("id"))
            .values("total")[:1]
        )
        active_count_subquery = (
            campaigns_for_game
            .filter(start_at__lte=now, end_at__gte=now)
            .order_by()
            .values("game_id")
            .annotate(total=models.Count("id"))
            .values("total")[:1]
        )
        upcoming_count_subquery = (
            campaigns_for_game
            .filter(start_at__gt=now)
            .order_by()
            .values("game_id")
            .annotate(total=models.Count("id"))
            .values("total")[:1]
        )

        queryset: models.QuerySet[Game] = (
            cls.objects
            .only(
                "twitch_id",
                "display_name",
                "name",
                "slug",
                "box_art",
                "box_art_file",
                "box_art_width",
                "box_art_height",
                "added_at",
                "updated_at",
            )
            .prefetch_related(
                Prefetch(
                    "owners",
                    queryset=Organization.objects.only("twitch_id", "name").order_by(
                        "name",
                    ),
                ),
            )
            .annotate(
                campaign_count=Coalesce(
                    models.Subquery(
                        campaign_count_subquery,
                        output_field=models.IntegerField(),
                    ),
                    models.Value(0),
                ),
                active_count=Coalesce(
                    models.Subquery(
                        active_count_subquery,
                        output_field=models.IntegerField(),
                    ),
                    models.Value(0),
                ),
                upcoming_count=Coalesce(
                    models.Subquery(
                        upcoming_count_subquery,
                        output_field=models.IntegerField(),
                    ),
                    models.Value(0),
                ),
                last_campaign_ended_at=Max(
                    "drop_campaigns__end_at",
                    filter=Q(drop_campaigns__end_at__lt=now),
                ),
            )
            .order_by("display_name")
        )
        if with_campaigns_only:
            queryset = queryset.filter(Exists(campaigns_for_game))
        return queryset

    @staticmethod
    def grouped_by_owner_for_grid(
        games: models.QuerySet[Game],
    ) -> OrderedDict[Organization, list[dict[str, Game]]]:
        """Group games by owner organization for games grid/list pages.

        Args:
            games: QuerySet of games with prefetched owners.

        Returns:
            Ordered mapping of organizations to game dictionaries.
        """
        grouped: OrderedDict[Organization, list[dict[str, Game]]] = OrderedDict()
        for game in games:
            for owner in game.owners.all():
                grouped.setdefault(owner, []).append({"game": game})

        return OrderedDict(sorted(grouped.items(), key=lambda item: item[0].name))


# MARK: TwitchGame
class TwitchGameData(auto_prefetch.Model):
    """Represents game metadata returned from the Twitch API.

    This mirrors the public Twitch API fields for a game and is tied to the
    local `Game` model where possible.

    Fields:
        id: Twitch game id (primary key)
        game: Optional FK to the local Game object
        name: Display name of the game
        box_art_url: URL template for box art with {width}x{height} placeholder
        igdb_id: Optional IGDB id for the game
    """

    twitch_id = models.TextField(
        help_text="The Twitch ID for this game.",
        verbose_name="Twitch Game ID",
        unique=True,
    )

    game = auto_prefetch.ForeignKey(
        help_text="Optional link to the local Game record for this Twitch game.",
        related_name="twitch_game_data",
        on_delete=models.SET_NULL,
        verbose_name="Game",
        blank=True,
        null=True,
        to=Game,
    )

    name = models.TextField(
        verbose_name="Name",
        blank=True,
        default="",
    )

    box_art_url = models.URLField(
        help_text="URL template with {width}x{height} placeholders for the box art image.",
        verbose_name="Box art URL",
        blank=True,
        default="",
        max_length=500,
    )

    igdb_id = models.TextField(
        verbose_name="IGDB ID",
        blank=True,
        default="",
    )

    added_at = models.DateTimeField(
        help_text="Record creation time.",
        auto_now_add=True,
    )

    updated_at = models.DateTimeField(
        help_text="Record last update time.",
        auto_now=True,
    )

    class Meta(auto_prefetch.Model.Meta):
        ordering = ["name"]
        indexes = [
            models.Index(fields=["name"]),
            models.Index(fields=["twitch_id"]),
            models.Index(fields=["game"]),
            models.Index(fields=["igdb_id"]),
            models.Index(fields=["added_at"]),
            models.Index(fields=["updated_at"]),
        ]

    def __str__(self) -> str:
        return self.name or self.twitch_id


# MARK: Channel
@_track_history(exclude=["allowed_campaign_count"])
class Channel(auto_prefetch.Model):
    """Represents a Twitch channel that can participate in drop campaigns."""

    twitch_id = models.TextField(
        help_text="The unique Twitch identifier for the channel.",
        verbose_name="Channel ID",
        unique=True,
    )

    name = models.TextField(
        help_text="The lowercase username of the channel.",
        verbose_name="Username",
    )

    display_name = models.TextField(
        help_text="The display name of the channel (with proper capitalization).",
        verbose_name="Display Name",
    )

    display_names = models.JSONField(
        help_text="All distinct names observed for this channel, including localized ones.",
        verbose_name="Display Names",
        default=list,
        blank=True,
    )

    added_at = models.DateTimeField(
        help_text="Timestamp when this channel record was created.",
        auto_now_add=True,
    )

    updated_at = models.DateTimeField(
        help_text="Timestamp when this channel record was last updated.",
        auto_now=True,
    )

    allowed_campaign_count = models.PositiveIntegerField(
        help_text="Cached number of drop campaigns that allow this channel.",
        default=0,
    )

    class Meta(auto_prefetch.Model.Meta):
        ordering = ["display_name"]
        indexes = [
            models.Index(fields=["display_name"]),
            models.Index(fields=["name"]),
            models.Index(fields=["twitch_id"]),
            models.Index(fields=["added_at"]),
            models.Index(fields=["updated_at"]),
            models.Index(
                fields=["-allowed_campaign_count", "name"],
                name="tw_chan_cc_name_idx",
            ),
        ]

    def __str__(self) -> str:
        """Return a string representation of the channel."""
        return self.names_display

    @property
    def names(self) -> list[str]:
        """All names observed for this channel.

        ``display_names`` is the source of truth. The legacy singular
        ``display_name`` field is only used as a fallback for old rows that
        have not been backfilled yet.

        Returns:
            De-duplicated names in first-seen order.
        """
        names: list[str] = [
            name.strip() for name in self.display_names or [] if name and name.strip()
        ]
        if names:
            return names

        fallback: str = self.display_name or self.name or self.twitch_id
        return [fallback] if fallback else []

    @property
    def names_display(self) -> str:
        """Human-readable, comma-separated list of all channel names."""
        return ", ".join(self.names)

    @property
    def other_display_names(self) -> list[str]:
        """Names other than the channel login.

        Returns:
            Additional names observed for this channel.
        """
        login: str = (self.name or "").casefold()
        return [name for name in self.names if name.casefold() != login]

    @classmethod
    def for_list_view(
        cls,
        search_query: str | None = None,
    ) -> models.QuerySet[Channel]:
        """Return channels for list view with campaign counts.

        Args:
            search_query: Optional free-text search for username/display name.

        Returns:
            QuerySet optimized for channel list rendering.
        """
        queryset: models.QuerySet[Self, Self] = cls.objects.only(
            "twitch_id",
            "name",
            "display_name",
            "display_names",
            "allowed_campaign_count",
        )

        normalized_query: str = (search_query or "").strip()
        if normalized_query:
            queryset = queryset.filter(
                Q(name__icontains=normalized_query)
                | Q(display_name__icontains=normalized_query)
                | Q(display_names__icontains=normalized_query),
            )

        return queryset.annotate(
            campaign_count=F("allowed_campaign_count"),
        ).order_by("-campaign_count", "name")

    @classmethod
    def for_detail_view(cls) -> models.QuerySet[Self]:
        """Return channels with only fields needed by the channel detail view."""
        return cls.objects.only(
            "twitch_id",
            "name",
            "display_name",
            "display_names",
            "added_at",
            "updated_at",
        )

    @property
    def preferred_name(self) -> str:
        """All channel names, joined for channel-facing pages."""
        return self.names_display

    def detail_description(self, total_campaigns: int) -> str:
        """Return a short channel-detail description with pluralization."""
        suffix: str = "s" if total_campaigns != 1 else ""
        return f"{self.preferred_name} participates in {total_campaigns} drop campaign{suffix}"


# MARK: DropCampaign
@_track_history(exclude=["is_fully_imported", "last_seen_at"])  # ruff: ignore[too-many-public-methods]
class DropCampaign(auto_prefetch.Model):
    """Represents a Twitch drop campaign."""

    twitch_id = models.TextField(
        help_text="The Twitch ID for this campaign.",
        editable=False,
        unique=True,
    )

    name = models.TextField(
        help_text="Name of the drop campaign.",
    )

    description = models.TextField(
        help_text="Detailed description of the campaign.",
        blank=True,
    )

    details_url = models.URLField(
        help_text="URL with campaign details.",
        max_length=2000,
        blank=True,
        default="",
    )

    account_link_url = models.URLField(
        help_text="URL to link a Twitch account for the campaign.",
        max_length=2000,
        blank=True,
        default="",
    )

    image_url = models.URLField(
        help_text="URL to an image representing the campaign.",
        max_length=2000,
        blank=True,
        default="",
    )

    image_file = models.ImageField(
        help_text="Locally cached campaign image served from this site.",
        upload_to="campaigns/images/",
        height_field="image_height",
        width_field="image_width",
        blank=True,
        null=True,
    )

    image_width = models.PositiveIntegerField(
        help_text="Width of cached image in pixels.",
        editable=False,
        blank=True,
        null=True,
    )

    image_height = models.PositiveIntegerField(
        help_text="Height of cached image in pixels.",
        editable=False,
        blank=True,
        null=True,
    )

    image_size_bytes = models.PositiveIntegerField(
        help_text="File size of the cached campaign image in bytes.",
        editable=False,
        blank=True,
        null=True,
    )

    image_mime_type = models.CharField(
        help_text="MIME type of the cached campaign image (e.g., 'image/png').",
        editable=False,
        max_length=50,
        blank=True,
        default="",
    )

    start_at = models.DateTimeField(
        help_text="Datetime when the campaign starts.",
        blank=True,
        null=True,
    )

    end_at = models.DateTimeField(
        help_text="Datetime when the campaign ends.",
        blank=True,
        null=True,
    )

    allow_is_enabled = models.BooleanField(
        help_text="Whether the campaign allows participation.",
        default=True,
    )

    allow_channels = models.ManyToManyField(
        help_text="Channels that are allowed to participate in this campaign.",
        related_name="allowed_campaigns",
        to=Channel,
        blank=True,
    )

    game = auto_prefetch.ForeignKey(
        help_text="Game associated with this campaign.",
        related_name="drop_campaigns",
        on_delete=models.CASCADE,
        verbose_name="Game",
        to=Game,
    )

    operation_names = models.JSONField(
        help_text="List of GraphQL operation names used to fetch this campaign data (e.g., ['ViewerDropsDashboard', 'Inventory']).",
        default=list,
        blank=True,
    )

    added_at = models.DateTimeField(
        help_text="Timestamp when this campaign record was created.",
        auto_now_add=True,
    )

    updated_at = models.DateTimeField(
        help_text="Timestamp when this campaign record was last updated.",
        auto_now=True,
    )

    data_source = models.TextField(
        help_text="Identifies the origin tool/script that imported this campaign data.",
        max_length=50,
        choices=[
            ("TwitchDropsMiner", "TwitchDropsMiner"),
            ("SunkwiBOT/twitch-drops-api", "SunkwiBOT/twitch-drops-api"),
        ],
        default="TwitchDropsMiner",
    )

    is_fully_imported = models.BooleanField(
        help_text="True if all images and formats are imported and ready for display.",
        default=False,
    )

    last_seen_at = models.DateTimeField(
        help_text="Timestamp of the newest source observation applied to this campaign.",
        blank=True,
        null=True,
        db_index=True,
    )

    changed_at = models.DateTimeField(
        help_text="Timestamp when the source last reported this campaign as changed.",
        blank=True,
        null=True,
    )

    first_seen_at = models.DateTimeField(
        help_text="Timestamp when the source first observed this campaign.",
        blank=True,
        null=True,
    )

    version = models.PositiveIntegerField(
        help_text="Source-reported version number for this campaign.",
        blank=True,
        null=True,
    )

    web_url = models.URLField(
        max_length=2000,
        help_text="Source-provided web URL for this campaign.",
        blank=True,
        default="",
    )

    api_status = models.TextField(
        help_text="Raw campaign status returned by Twitch (ACTIVE, EXPIRED, UPCOMING).",
        max_length=20,
        blank=True,
        default="",
    )

    is_account_connected = models.BooleanField(
        help_text="Whether the current Twitch account is connected to this campaign.",
        default=False,
    )

    event_based_drops = models.JSONField(
        help_text="Raw event-based drop data returned by Twitch.",
        default=list,
        blank=True,
    )

    owner = auto_prefetch.ForeignKey(
        help_text="Organization that owns this campaign.",
        related_name="drop_campaigns",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        to=Organization,
    )

    class Meta(auto_prefetch.Model.Meta):
        ordering = ["-start_at"]
        indexes = [
            models.Index(fields=["-start_at"], name="tw_drop_start_desc_idx"),
            models.Index(fields=["end_at"]),
            models.Index(fields=["game"]),
            models.Index(fields=["twitch_id"]),
            models.Index(fields=["name"]),
            models.Index(fields=["description"]),
            models.Index(fields=["allow_is_enabled"]),
            models.Index(fields=["api_status"]),
            models.Index(fields=["owner"]),
            GinIndex(fields=["operation_names"], name="twitch_drop_operati_gin_idx"),
            models.Index(fields=["added_at"]),
            models.Index(fields=["updated_at"]),
            # Composite indexes for common queries
            models.Index(fields=["game", "-start_at"]),
            models.Index(fields=["start_at", "end_at"], name="tw_drop_start_end_idx"),
            # For dashboard and game_detail active campaign filtering
            models.Index(
                fields=["start_at", "end_at", "game"],
                name="tw_drop_start_end_game_idx",
            ),
            models.Index(fields=["end_at", "-start_at"]),
            # For campaign list view: is_fully_imported filter + ordering
            models.Index(
                fields=["is_fully_imported", "-start_at"],
                name="tw_drop_imported_start_idx",
            ),
            # For campaign list view: is_fully_imported + active-window filter
            models.Index(
                fields=["is_fully_imported", "start_at", "end_at"],
                name="tw_drop_imported_start_end_idx",
            ),
            # For game detail campaigns listing by game with end date ordering.
            models.Index(
                fields=["game", "-end_at"],
                name="tw_drop_game_end_desc_idx",
            ),
        ]

    def __str__(self) -> str:
        return self.name

    @classmethod
    def with_game_campaign_counts[ModelT: models.Model](
        cls,
        queryset: models.QuerySet[ModelT],
        now: datetime.datetime,
    ) -> models.QuerySet[ModelT]:
        """Annotate campaigns with total and active campaign counts for their game.

        This avoids querying ``Game`` campaign counts once per serialized campaign.

        Args:
            queryset: Campaign queryset to annotate.
            now: Current timestamp used to evaluate active campaigns.

        Returns:
            The queryset with ``game_campaign_count`` and
            ``game_active_campaign_count`` annotations.
        """
        same_game_campaigns = cls.objects.filter(
            game_id=models.OuterRef("game_id"),
        )
        campaign_count_subquery = (
            same_game_campaigns
            .order_by()
            .values("game_id")
            .annotate(total=models.Count("id"))
            .values("total")[:1]
        )
        active_count_subquery = (
            same_game_campaigns
            .filter(start_at__lte=now, end_at__gte=now)
            .order_by()
            .values("game_id")
            .annotate(total=models.Count("id"))
            .values("total")[:1]
        )
        return queryset.annotate(
            game_campaign_count=Coalesce(
                Subquery(
                    campaign_count_subquery,
                    output_field=models.IntegerField(),
                ),
                models.Value(0),
            ),
            game_active_campaign_count=Coalesce(
                Subquery(
                    active_count_subquery,
                    output_field=models.IntegerField(),
                ),
                models.Value(0),
            ),
        )

    @classmethod
    def for_campaign_list(
        cls,
        now: datetime.datetime,
        *,
        game_twitch_id: str | None = None,
        status: str | None = None,
    ) -> models.QuerySet[DropCampaign]:
        """Return fully-imported campaigns with relations needed by the campaign list view.

        Args:
            now: Current timestamp used to evaluate status filters.
            game_twitch_id: Optional Twitch game ID to filter campaigns by.
            status: Optional status filter; one of "active", "upcoming", or "expired".

        Returns:
            QuerySet of campaigns ordered by newest start date.
        """
        queryset = (
            cls.objects
            .filter(is_fully_imported=True)
            .select_related("game")
            .prefetch_related(
                "game__owners",
                Prefetch(
                    "allow_channels",
                    queryset=Channel.objects.only(
                        "twitch_id",
                        "name",
                        "display_name",
                        "display_names",
                    ).order_by("display_name"),
                    to_attr="channels_ordered",
                ),
                models.Prefetch(
                    "time_based_drops",
                    queryset=TimeBasedDrop.objects.prefetch_related(
                        Prefetch(
                            "benefits",
                            queryset=DropBenefit.with_facepunch_video(),
                        ),
                    ),
                ),
            )
            .order_by("-start_at")
        )
        if game_twitch_id:
            queryset = queryset.filter(game__twitch_id=game_twitch_id)
        if status == "active":
            queryset = queryset.filter(start_at__lte=now, end_at__gte=now)
        elif status == "upcoming":
            queryset = queryset.filter(start_at__gt=now)
        elif status == "expired":
            queryset = queryset.filter(end_at__lt=now)
        elif status == "unknown":
            queryset = queryset.filter(
                Q(start_at__isnull=True) | Q(end_at__isnull=True),
            )
        return queryset

    @classmethod
    def for_game_detail(
        cls,
        game: Game,
    ) -> models.QuerySet[DropCampaign]:
        """Return campaigns with only game-detail-needed relations/fields loaded."""
        return (
            cls.objects
            .filter(game=game)
            .select_related("game")
            .only(
                "twitch_id",
                "name",
                "description",
                "start_at",
                "end_at",
                "details_url",
                "account_link_url",
                "allow_is_enabled",
                "image_url",
                "image_file",
                "image_width",
                "image_height",
                "game",
                "game__twitch_id",
                "game__name",
                "game__display_name",
            )
            .prefetch_related(
                Prefetch(
                    "time_based_drops",
                    queryset=TimeBasedDrop.objects.only(
                        "twitch_id",
                        "campaign_id",
                    ).prefetch_related(
                        Prefetch(
                            "benefits",
                            queryset=DropBenefit
                            .with_facepunch_video()
                            .only(
                                "twitch_id",
                                "name",
                                "image_asset_url",
                                "image_file",
                                "image_width",
                                "image_height",
                            )
                            .order_by("name"),
                        ),
                    ),
                ),
            )
            .order_by("-end_at")
        )

    @classmethod
    def for_detail_view(cls, twitch_id: str) -> DropCampaign:
        """Return a campaign with only detail-view-required relations/fields loaded.

        Args:
            twitch_id: Campaign Twitch ID.

        Returns:
            Campaign object with game, owners, channels, drops, and benefits preloaded.
        """
        return (
            cls.objects
            .select_related("game")
            .only(
                "twitch_id",
                "name",
                "description",
                "details_url",
                "account_link_url",
                "image_url",
                "image_file",
                "image_width",
                "image_height",
                "start_at",
                "end_at",
                "allow_is_enabled",
                "changed_at",
                "first_seen_at",
                "version",
                "web_url",
                "operation_names",
                "added_at",
                "updated_at",
                "is_fully_imported",
                "game__twitch_id",
                "game__name",
                "game__display_name",
                "game__slug",
                "game__box_art",
                "game__box_art_file",
                "game__box_art_width",
                "game__box_art_height",
            )
            .prefetch_related(
                Prefetch(
                    "game__owners",
                    queryset=Organization.objects.only("twitch_id", "name").order_by(
                        "name",
                    ),
                    to_attr="owners_for_detail",
                ),
                Prefetch(
                    "allow_channels",
                    queryset=Channel.objects.only(
                        "twitch_id",
                        "name",
                        "display_name",
                        "display_names",
                    ).order_by("display_name"),
                    to_attr="channels_ordered",
                ),
                Prefetch(
                    "time_based_drops",
                    queryset=TimeBasedDrop.objects
                    .only(
                        "twitch_id",
                        "name",
                        "required_minutes_watched",
                        "required_subs",
                        "event_triggered",
                        "requires_drop_ids",
                        "start_at",
                        "end_at",
                        "campaign_id",
                    )
                    .prefetch_related(
                        Prefetch(
                            "benefits",
                            queryset=DropBenefit.with_facepunch_video().only(
                                "twitch_id",
                                "name",
                                "kind",
                                "distribution_type",
                                "created_at",
                                "entitlement_limit",
                                "is_ios_available",
                                "image_asset_url",
                                "image_file",
                                "image_width",
                                "image_height",
                            ),
                        ),
                    )
                    .order_by("required_minutes_watched"),
                ),
            )
            .get(twitch_id=twitch_id)
        )

    @classmethod
    def for_channel_detail(cls, channel: Channel) -> models.QuerySet[DropCampaign]:
        """Return campaigns with only channel-detail-required relations/fields.

        Args:
            channel: Channel used for allow-list filtering.

        Returns:
            QuerySet ordered by newest start date.
        """
        return (
            cls.objects
            .filter(allow_channels=channel)
            .select_related("game")
            .only(
                "twitch_id",
                "name",
                "start_at",
                "end_at",
                "game",
                "game__twitch_id",
                "game__name",
                "game__display_name",
            )
            .prefetch_related(
                Prefetch(
                    "time_based_drops",
                    queryset=TimeBasedDrop.objects.only(
                        "twitch_id",
                        "campaign_id",
                    ).prefetch_related(
                        Prefetch(
                            "benefits",
                            queryset=DropBenefit
                            .with_facepunch_video()
                            .only(
                                "twitch_id",
                                "name",
                                "image_asset_url",
                                "image_file",
                                "image_width",
                                "image_height",
                            )
                            .order_by("name"),
                        ),
                    ),
                ),
            )
            .order_by("-start_at")
        )

    @staticmethod
    def split_for_channel_detail(
        campaigns: list[DropCampaign],
        now: datetime.datetime,
    ) -> tuple[list[DropCampaign], list[DropCampaign], list[DropCampaign]]:
        """Split channel campaigns into active, upcoming, and expired buckets.

        Args:
            campaigns: List of campaigns to split.
            now: Current datetime for comparison.

        Returns:
            Tuple containing lists of active, upcoming, and expired campaigns.
        """
        sentinel: datetime.datetime = datetime.datetime.max.replace(
            tzinfo=datetime.UTC,
        )

        active_campaigns: list[DropCampaign] = sorted(
            [
                campaign
                for campaign in campaigns
                if campaign.start_at is not None
                and campaign.start_at <= now
                and campaign.end_at is not None
                and campaign.end_at >= now
            ],
            key=lambda campaign: campaign.end_at or sentinel,
        )
        upcoming_campaigns: list[DropCampaign] = sorted(
            [
                campaign
                for campaign in campaigns
                if campaign.start_at is not None and campaign.start_at > now
            ],
            key=lambda campaign: campaign.start_at or sentinel,
        )
        expired_campaigns: list[DropCampaign] = [
            campaign
            for campaign in campaigns
            if campaign.end_at is not None and campaign.end_at < now
        ]
        return active_campaigns, upcoming_campaigns, expired_campaigns

    @staticmethod
    def _countdown_text_for_drop(
        drop: TimeBasedDrop,
        now: datetime.datetime,
    ) -> str:
        """Return a display countdown for a detail-view drop row."""
        if drop.end_at and drop.end_at > now:
            time_diff: datetime.timedelta = drop.end_at - now
            days: int = time_diff.days
            hours, remainder = divmod(time_diff.seconds, 3600)
            minutes, seconds = divmod(remainder, 60)
            if days > 0:
                return f"{days}d {hours}h {minutes}m"
            if hours > 0:
                return f"{hours}h {minutes}m"
            if minutes > 0:
                return f"{minutes}m {seconds}s"
            return f"{seconds}s"
        if drop.start_at and drop.start_at > now:
            return "Not started"
        return "Expired"

    def awarded_badges_by_drop_twitch_id(
        self,
    ) -> dict[str, ChatBadge]:
        """Return the first awarded badge per drop keyed by drop Twitch ID."""
        drops: list[TimeBasedDrop] = list(self.time_based_drops.all())  # pyright: ignore[reportAttributeAccessIssue]

        badge_titles: set[str] = {
            benefit.name
            for drop in drops
            for benefit in drop.benefits.all()
            if benefit.distribution_type == "BADGE" and benefit.name
        }

        if not badge_titles:
            return {}

        badges_by_title: dict[str, ChatBadge] = {
            badge.title: badge
            for badge in (
                ChatBadge.objects
                .select_related("badge_set")
                .only(
                    "title",
                    "description",
                    "image_url_2x",
                    "badge_set__set_id",
                )
                .filter(title__in=badge_titles)
            )
        }

        awarded_badges: dict[str, ChatBadge] = {}
        for drop in drops:
            for benefit in drop.benefits.all():
                if benefit.distribution_type != "BADGE":
                    continue
                badge: ChatBadge | None = badges_by_title.get(benefit.name)
                if badge:
                    awarded_badges[drop.twitch_id] = badge
                break

        return awarded_badges

    def enhanced_drops_for_detail(
        self,
        now: datetime.datetime,
    ) -> list[dict[str, Any]]:
        """Return campaign drops with detail-view presentation metadata."""
        drops: list[TimeBasedDrop] = list(self.time_based_drops.all())  # pyright: ignore[reportAttributeAccessIssue]
        awarded_badges: dict[str, ChatBadge] = self.awarded_badges_by_drop_twitch_id()

        current_tz: str = str(timezone.get_current_timezone()) or "UTC"

        def _duration_text(drop: TimeBasedDrop) -> str:
            """Compact duration between start and end, e.g. "23d 8h 3m".

            Returns:
                str: Compact duration string, or empty string if either date is missing.
            """
            start = drop.start_at
            end = drop.end_at
            if not start or not end:
                return ""
            total = end - start
            days: int = total.days
            hours, remainder = divmod(total.seconds, 3600)
            minutes, _seconds = divmod(remainder, 60)
            return f"{days}d {hours}h {minutes}m"

        drops_by_twitch_id: dict[str, TimeBasedDrop] = {
            drop.twitch_id: drop for drop in drops
        }
        return [
            {
                "drop": drop,
                "local_start": drop.start_at,
                "local_end": drop.end_at,
                "timezone_name": current_tz,
                "countdown_text": self._countdown_text_for_drop(drop, now),
                "duration_text": _duration_text(drop),
                "awarded_badge": awarded_badges.get(drop.twitch_id),
                "required_drops": [
                    {
                        "twitch_id": required_id,
                        "name": (
                            drops_by_twitch_id[required_id].name
                            if required_id in drops_by_twitch_id
                            else required_id
                        ),
                    }
                    for required_id in (drop.requires_drop_ids or [])
                    if isinstance(required_id, str)
                ],
            }
            for drop in drops
        ]

    @classmethod
    def active_for_dashboard(
        cls,
        now: datetime.datetime,
    ) -> models.QuerySet[DropCampaign]:
        """Return active campaigns with relations needed by the dashboard.

        Args:
            now: Current timestamp used to evaluate active campaigns.

        Returns:
            QuerySet of active campaigns ordered by newest start date.
        """
        return (
            cls.objects
            .filter(start_at__lte=now, end_at__gte=now)
            .only(
                "twitch_id",
                "name",
                "image_url",
                "image_file",
                "image_width",
                "image_height",
                "start_at",
                "end_at",
                "allow_is_enabled",
                "game",
                "game__twitch_id",
                "game__display_name",
                "game__name",
                "game__slug",
                "game__box_art",
            )
            .select_related("game")
            .prefetch_related(
                models.Prefetch(
                    "game__owners",
                    queryset=Organization.objects.only("twitch_id", "name"),
                    to_attr="owners_for_dashboard",
                ),
                models.Prefetch(
                    "allow_channels",
                    queryset=Channel.objects.only(
                        "twitch_id",
                        "name",
                        "display_name",
                        "display_names",
                    ).order_by("display_name"),
                    to_attr="channels_ordered",
                ),
                Prefetch(
                    "time_based_drops",
                    queryset=TimeBasedDrop.objects.only(
                        "twitch_id",
                        "campaign_id",
                    ).prefetch_related(
                        Prefetch(
                            "benefits",
                            queryset=DropBenefit.objects.only(
                                "twitch_id",
                                "image_asset_url",
                            ),
                        ),
                    ),
                ),
            )
            .order_by("-start_at")
        )

    @staticmethod
    def grouped_by_game(
        campaigns: models.QuerySet[DropCampaign],
    ) -> OrderedDict[str, dict[str, Any]]:
        """Group campaigns by game for dashboard rendering.

        The grouping keeps insertion order and avoids duplicate per-game cards when
        games have multiple owners.

        Args:
            campaigns: Campaign queryset from active_for_dashboard().

        Returns:
            Ordered mapping keyed by game twitch_id.
        """
        campaigns_by_game: OrderedDict[str, dict[str, Any]] = OrderedDict()

        for campaign in campaigns:
            game: Game = campaign.game
            game_id: str = game.twitch_id
            game_display_name: str = game.get_game_name

            game_bucket: dict[str, Any] = campaigns_by_game.setdefault(
                game_id,
                {
                    "name": game_display_name,
                    "box_art": game.dashboard_box_art_url,
                    "owners": list(getattr(game, "owners_for_dashboard", [])),
                    "campaigns": [],
                },
            )

            game_bucket["campaigns"].append({
                "campaign": campaign,
                "clean_name": campaign.clean_name,
                "image_url": campaign.dashboard_image_url,
                "allowed_channels": getattr(campaign, "channels_ordered", []),
                "game_display_name": game_display_name,
                "game_twitch_directory_url": game.twitch_directory_url,
            })

        return campaigns_by_game

    @classmethod
    def campaigns_by_game_for_dashboard(
        cls,
        now: datetime.datetime,
    ) -> OrderedDict[str, dict[str, Any]]:
        """Return active campaigns grouped by game for dashboard rendering.

        Args:
            now: Current timestamp used to evaluate active campaigns.

        Returns:
            Ordered mapping keyed by game twitch_id.
        """
        return cls.grouped_by_game(cls.active_for_dashboard(now))

    @classmethod
    def dashboard_context(
        cls,
        now: datetime.datetime,
    ) -> dict[str, Any]:
        """Return dashboard data assembled by model-layer query helpers.

        Args:
            now: Current timestamp used for active-window filtering.

        Returns:
            Dict with grouped drop campaigns and active reward campaigns.
        """
        return {
            "campaigns_by_game": cls.campaigns_by_game_for_dashboard(now),
            "active_reward_campaigns": RewardCampaign.active_for_dashboard(now),
        }

    @classmethod
    def stats(  # ruff:ignore[too-many-locals, too-many-statements]
        cls,
        now: datetime.datetime,
    ) -> dict[str, Any]:
        """Return fun statistics about the Twitch drop archive.

        Args:
            now: Current timestamp used for active/upcoming/expired buckets.

        Returns:
            Dict with "counters", "records", and "leaderboards" keys ready for
            template rendering.
        """
        # --- Total counters --------------------------------------------------
        status_counts: dict[str, int] = cls.objects.aggregate(
            active_campaigns=Count("pk", filter=Q(start_at__lte=now, end_at__gte=now)),
            upcoming_campaigns=Count("pk", filter=Q(start_at__gt=now)),
            expired_campaigns=Count("pk", filter=Q(end_at__lt=now)),
        )
        counters: dict[str, int] = {
            "campaigns": cls.objects.count(),
            "drops": TimeBasedDrop.objects.count(),
            "benefits": DropBenefit.objects.count(),
            "games": Game.objects.count(),
            "organizations": Organization.objects.count(),
            "channels": Channel.objects.count(),
            "reward_campaigns": RewardCampaign.objects.count(),
            **status_counts,
        }

        campaign_qs: models.QuerySet[DropCampaign] = cls.objects.select_related(
            "game",
        ).only(
            "twitch_id",
            "name",
            "description",
            "start_at",
            "end_at",
            "game",
            "game__twitch_id",
            "game__display_name",
            "game__name",
            "game__slug",
        )
        drop_qs: models.QuerySet[TimeBasedDrop] = TimeBasedDrop.objects.select_related(
            "campaign__game",
        ).only(
            "twitch_id",
            "name",
            "required_minutes_watched",
            "required_subs",
            "start_at",
            "end_at",
            "campaign",
            "campaign__twitch_id",
            "campaign__name",
            "campaign__game",
            "campaign__game__twitch_id",
            "campaign__game__display_name",
            "campaign__game__name",
            "campaign__game__slug",
        )

        def _campaign_url(campaign: DropCampaign) -> str:
            return reverse("twitch:campaign_detail", args=[campaign.twitch_id])

        def _game_url(game: Game) -> str:
            return reverse("twitch:game_detail", args=[game.twitch_id])

        def _org_url(org: Organization) -> str:
            return reverse("twitch:organization_detail", args=[org.twitch_id])

        def _channel_url(channel: Channel) -> str:
            return reverse("twitch:channel_detail", args=[channel.twitch_id])

        # --- Fun record cards -------------------------------------------------
        records: list[dict[str, Any]] = []

        longest_campaign = (
            campaign_qs
            .filter(start_at__isnull=False, end_at__isnull=False)
            .annotate(duration=F("end_at") - F("start_at"))
            .order_by("-duration")
            .first()
        )
        if longest_campaign and longest_campaign.start_at and longest_campaign.end_at:
            records.append({
                "title": "Longest campaign",
                "value": timesince(
                    longest_campaign.start_at,
                    longest_campaign.end_at,
                ),
                "detail": longest_campaign.name,
                "url": _campaign_url(longest_campaign),
            })

        longest_drop = (
            drop_qs
            .filter(start_at__isnull=False, end_at__isnull=False)
            .annotate(duration=F("end_at") - F("start_at"))
            .order_by("-duration")
            .first()
        )
        if longest_drop and longest_drop.start_at and longest_drop.end_at:
            records.append({
                "title": "Longest drop window",
                "value": timesince(
                    longest_drop.start_at,
                    longest_drop.end_at,
                ),
                "detail": f"{longest_drop.name} ({longest_drop.campaign.name})",
                "url": _campaign_url(longest_drop.campaign),
            })

        first_campaign = (
            campaign_qs
            .filter(start_at__isnull=False)
            .order_by("start_at", "added_at")
            .first()
        )
        if first_campaign and first_campaign.start_at:
            records.append({
                "title": "First drop ever in db",
                "value": first_campaign.start_at.strftime("%b %d, %Y"),
                "detail": first_campaign.name,
                "url": _campaign_url(first_campaign),
            })

        newest_campaign = (
            campaign_qs
            .filter(start_at__isnull=False)
            .order_by("-start_at", "-added_at")
            .first()
        )
        if newest_campaign and newest_campaign.start_at:
            records.append({
                "title": "Newest campaign",
                "value": newest_campaign.start_at.strftime("%b %d, %Y"),
                "detail": newest_campaign.name,
                "url": _campaign_url(newest_campaign),
            })

        game_most_drops = (
            Game.objects
            .annotate(
                drop_count=Count(
                    "drop_campaigns__time_based_drops",
                    distinct=True,
                ),
            )
            .order_by("-drop_count", "display_name")
            .only("twitch_id", "display_name", "name", "slug")
            .first()
        )
        if game_most_drops and game_most_drops.drop_count:  # pyright: ignore[reportAttributeAccessIssue]
            records.append({
                "title": "Game with most drops",
                "value": game_most_drops.drop_count,  # pyright: ignore[reportAttributeAccessIssue]
                "detail": game_most_drops.get_game_name,
                "url": _game_url(game_most_drops),
            })

        game_most_campaigns = (
            Game.objects
            .annotate(
                campaign_count=Count("drop_campaigns", distinct=True),
            )
            .order_by("-campaign_count", "display_name")
            .only("twitch_id", "display_name", "name", "slug")
            .first()
        )
        if game_most_campaigns and game_most_campaigns.campaign_count:  # pyright: ignore[reportAttributeAccessIssue]
            records.append({
                "title": "Game with most campaigns",
                "value": game_most_campaigns.campaign_count,  # pyright: ignore[reportAttributeAccessIssue]
                "detail": game_most_campaigns.get_game_name,
                "url": _game_url(game_most_campaigns),
            })

        game_most_rewards = (
            Game.objects
            .annotate(
                benefit_count=Count(
                    "drop_campaigns__time_based_drops__benefits",
                    distinct=True,
                ),
            )
            .order_by("-benefit_count", "display_name")
            .only("twitch_id", "display_name", "name", "slug")
            .first()
        )
        if game_most_rewards and game_most_rewards.benefit_count:  # pyright: ignore[reportAttributeAccessIssue]
            records.append({
                "title": "Game with most rewards",
                "value": game_most_rewards.benefit_count,  # pyright: ignore[reportAttributeAccessIssue]
                "detail": game_most_rewards.get_game_name,
                "url": _game_url(game_most_rewards),
            })

        most_rewards_campaign = (
            campaign_qs
            .annotate(
                benefit_count=Count(
                    "time_based_drops__benefits",
                    distinct=True,
                ),
            )
            .order_by("-benefit_count", "name")
            .first()
        )
        if most_rewards_campaign and most_rewards_campaign.benefit_count:  # pyright: ignore[reportAttributeAccessIssue]
            records.append({
                "title": "Reward hoarder campaign",
                "value": most_rewards_campaign.benefit_count,  # pyright: ignore[reportAttributeAccessIssue]
                "detail": most_rewards_campaign.name,
                "url": _campaign_url(most_rewards_campaign),
            })

        most_drops_campaign = (
            campaign_qs
            .annotate(drop_count=Count("time_based_drops"))
            .order_by("-drop_count", "name")
            .first()
        )
        if most_drops_campaign and most_drops_campaign.drop_count:  # pyright: ignore[reportAttributeAccessIssue]
            records.append({
                "title": "Campaign with most drops",
                "value": most_drops_campaign.drop_count,  # pyright: ignore[reportAttributeAccessIssue]
                "detail": most_drops_campaign.name,
                "url": _campaign_url(most_drops_campaign),
            })

        most_channels_campaign = (
            campaign_qs
            .annotate(channel_count=Count("allow_channels"))
            .order_by("-channel_count", "name")
            .first()
        )
        if most_channels_campaign and most_channels_campaign.channel_count:  # pyright: ignore[reportAttributeAccessIssue]
            records.append({
                "title": "Campaign with most channels",
                "value": most_channels_campaign.channel_count,  # pyright: ignore[reportAttributeAccessIssue]
                "detail": most_channels_campaign.name,
                "url": _campaign_url(most_channels_campaign),
            })

        longest_watch_drop = (
            drop_qs
            .filter(required_minutes_watched__isnull=False)
            .order_by("-required_minutes_watched")
            .first()
        )
        if longest_watch_drop and longest_watch_drop.required_minutes_watched:
            records.append({
                "title": "Marathon watch requirement",
                "value": _format_minutes(longest_watch_drop.required_minutes_watched),
                "detail": (
                    f"{longest_watch_drop.name} ({longest_watch_drop.campaign.name})"  # pyright: ignore[reportAttributeAccessIssue]
                ),
                "url": _campaign_url(longest_watch_drop.campaign),
            })

        most_subs_drop = drop_qs.order_by("-required_subs", "name").first()
        if most_subs_drop and most_subs_drop.required_subs:
            records.append({
                "title": "Most subs required",
                "value": most_subs_drop.required_subs,
                "detail": (f"{most_subs_drop.name} ({most_subs_drop.campaign.name})"),  # pyright: ignore[reportAttributeAccessIssue]
                "url": _campaign_url(most_subs_drop.campaign),
            })

        longest_name_campaign = (
            campaign_qs
            .filter(name__gt="")
            .annotate(name_length=Length("name"))
            .order_by("-name_length", "name")
            .first()
        )
        if longest_name_campaign:
            records.append({
                "title": "Longest campaign name",
                "value": f"{longest_name_campaign.name_length} characters",  # pyright: ignore[reportAttributeAccessIssue]
                "detail": longest_name_campaign.name,
                "url": _campaign_url(longest_name_campaign),
            })

        shortest_name_campaign = (
            campaign_qs
            .filter(name__gt="")
            .annotate(name_length=Length("name"))
            .order_by("name_length", "name")
            .first()
        )
        if shortest_name_campaign:
            records.append({
                "title": "Shortest campaign name",
                "value": f"{shortest_name_campaign.name_length} characters",  # pyright: ignore[reportAttributeAccessIssue]
                "detail": shortest_name_campaign.name,
                "url": _campaign_url(shortest_name_campaign),
            })

        longest_description_campaign = (
            campaign_qs
            .filter(description__gt="")
            .annotate(desc_length=Length("description"))
            .order_by("-desc_length", "name")
            .first()
        )
        if longest_description_campaign:
            records.append({
                "title": "Longest description",
                "value": f"{longest_description_campaign.desc_length} characters",  # pyright: ignore[reportAttributeAccessIssue]
                "detail": longest_description_campaign.name,
                "url": _campaign_url(longest_description_campaign),
            })

        org_most_campaigns = (
            Organization.objects
            .annotate(
                campaign_count=Count("games__drop_campaigns", distinct=True),
            )
            .order_by("-campaign_count", "name")
            .only("twitch_id", "name")
            .first()
        )
        if org_most_campaigns and org_most_campaigns.campaign_count:  # pyright: ignore[reportAttributeAccessIssue]
            records.append({
                "title": "Busiest organization",
                "value": org_most_campaigns.campaign_count,  # pyright: ignore[reportAttributeAccessIssue]
                "detail": org_most_campaigns.name,
                "url": _org_url(org_most_campaigns),
            })

        channel_most_campaigns = (
            Channel.objects
            .annotate(campaign_count=Count("allowed_campaigns"))
            .order_by("-campaign_count", "display_name")
            .only("twitch_id", "name", "display_name", "display_names")
            .first()
        )
        if channel_most_campaigns and channel_most_campaigns.campaign_count:  # pyright: ignore[reportAttributeAccessIssue]
            records.append({
                "title": "Busiest channel",
                "value": channel_most_campaigns.campaign_count,  # pyright: ignore[reportAttributeAccessIssue]
                "detail": channel_most_campaigns.names_display,
                "url": _channel_url(channel_most_campaigns),
            })

        # --- Leaderboards -----------------------------------------------------
        leaderboards: dict[str, list[dict[str, Any]]] = {
            "games_by_drops": [
                {
                    "name": game.get_game_name,
                    "count": game.drop_count,  # pyright: ignore[reportAttributeAccessIssue]
                    "url": _game_url(game),
                }
                for game in (
                    Game.objects
                    .annotate(
                        drop_count=Count(
                            "drop_campaigns__time_based_drops",
                            distinct=True,
                        ),
                    )
                    .order_by("-drop_count", "display_name")
                    .only("twitch_id", "display_name", "name", "slug")
                )[:5]
            ],
            "games_by_campaigns": [
                {
                    "name": game.get_game_name,
                    "count": game.campaign_count,  # pyright: ignore[reportAttributeAccessIssue]
                    "url": _game_url(game),
                }
                for game in (
                    Game.objects
                    .annotate(
                        campaign_count=Count("drop_campaigns", distinct=True),
                    )
                    .order_by("-campaign_count", "display_name")
                    .only("twitch_id", "display_name", "name", "slug")
                )[:5]
            ],
            "campaigns_by_rewards": [
                {
                    "name": campaign.name,
                    "count": campaign.benefit_count,  # pyright: ignore[reportAttributeAccessIssue]
                    "url": _campaign_url(campaign),
                }
                for campaign in (
                    campaign_qs.annotate(
                        benefit_count=Count(
                            "time_based_drops__benefits",
                            distinct=True,
                        ),
                    ).order_by("-benefit_count", "name")
                )[:5]
            ],
            "campaigns_by_drops": [
                {
                    "name": campaign.name,
                    "count": campaign.drop_count,  # pyright: ignore[reportAttributeAccessIssue]
                    "url": _campaign_url(campaign),
                }
                for campaign in (
                    campaign_qs.annotate(drop_count=Count("time_based_drops")).order_by(
                        "-drop_count",
                        "name",
                    )
                )[:5]
            ],
            "organizations_by_campaigns": [
                {
                    "name": org.name,
                    "count": org.campaign_count,  # pyright: ignore[reportAttributeAccessIssue]
                    "url": _org_url(org),
                }
                for org in (
                    Organization.objects
                    .annotate(
                        campaign_count=Count(
                            "games__drop_campaigns",
                            distinct=True,
                        ),
                    )
                    .order_by("-campaign_count", "name")
                    .only("twitch_id", "name")
                )[:5]
            ],
            "channels_by_campaigns": [
                {
                    "name": channel.names_display,
                    "count": channel.campaign_count,  # pyright: ignore[reportAttributeAccessIssue]
                    "url": _channel_url(channel),
                }
                for channel in (
                    Channel.objects
                    .annotate(campaign_count=Count("allowed_campaigns"))
                    .order_by("-campaign_count", "display_name")
                    .only("twitch_id", "name", "display_name", "display_names")
                )[:5]
            ],
        }

        return {
            "counters": counters,
            "records": records,
            "leaderboards": leaderboards,
        }

    @property
    def is_active(self) -> bool:
        """Check if the campaign is currently active."""
        now: datetime.datetime = timezone.now()
        if self.start_at is None or self.end_at is None:
            return False
        return self.start_at <= now <= self.end_at

    @property
    def reward_summary(self) -> str:
        """Human-readable sentence listing the campaign's rewards.

        The campaign name is included so the sentence stands on its own, for
        example in feeds and search results. Badge rewards get a "badge" suffix
        unless their name already ends with the word "badge".

        Returns:
            A summary sentence, or an empty string when there are no rewards.
        """
        reward_names: list[str] = []
        seen_names: set[str] = set()
        drops = sorted(
            self.time_based_drops.all(),  # pyright: ignore[reportAttributeAccessIssue]
            key=lambda drop: (drop.required_minutes_watched or 0, drop.twitch_id),
        )

        for drop in drops:
            for benefit in drop.benefits.all():  # pyright: ignore[reportAttributeAccessIssue]
                name: str = (
                    " "
                    .join(benefit.name.split())
                    .replace("\uff08", " (")
                    .replace("\uff09", ")")
                )
                name = " ".join(name.split())
                if not name:
                    continue

                if (
                    benefit.distribution_type == "BADGE"
                    and not name.casefold().endswith("badge")
                ):
                    name = f"{name} badge"

                key: str = name.casefold()
                if key in seen_names:
                    continue
                seen_names.add(key)
                reward_names.append(name)

        if not reward_names:
            return ""

        if len(reward_names) == 1:
            rewards_text: str = reward_names[0]
        else:
            rewards_text = f"{', '.join(reward_names[:-1])} and {reward_names[-1]}"

        campaign_name: str = " ".join((self.name or "").split())
        if not campaign_name:
            return f"Campaign gives {rewards_text}"

        campaign_suffix: str = (
            "" if campaign_name.casefold().endswith("campaign") else " campaign"
        )
        return f"{campaign_name}{campaign_suffix} gives {rewards_text}"

    @property
    def description_with_links(self) -> str:
        """Campaign description with known channel names linked to Twitch.

        Returns:
            The description with allowed channel names wrapped in profile links.
        """
        description: str = self.description or ""
        channels = getattr(self, "channels_ordered", None)
        if channels is None:
            channels = list(self.allow_channels.all())  # pyright: ignore[reportAttributeAccessIssue]

        min_linkable_channel_name_length = 2
        name_urls: dict[str, str] = {}
        for channel in channels:
            profile_name: str = channel.name or (
                channel.names[0] if channel.names else ""
            )
            if not profile_name:
                continue
            profile_url: str = f"https://www.twitch.tv/{profile_name}"
            variants = [
                channel.name,
                *channel.names,
            ]
            for variant in variants:
                if variant and len(variant) >= min_linkable_channel_name_length:
                    name_urls.setdefault(variant.casefold(), profile_url)

        if not description or not name_urls:
            return description

        ordered_names: list[str] = sorted(
            name_urls,
            key=len,
            reverse=True,
        )
        pattern = re.compile(
            r"(?<!\w)(?P<name>"
            + "|".join(re.escape(name) for name in ordered_names)
            + r")(?!\w)",
            re.IGNORECASE,
        )

        parts: list[str] = []
        last_index: int = 0
        for match in pattern.finditer(description):
            matched_name: str = match.group("name")
            profile_url = name_urls.get(matched_name.casefold(), "")
            if not profile_url:
                continue
            parts.extend((
                escape(description[last_index : match.start()]),
                format_html(
                    '<a href="{}" target="_blank" rel="noopener">{}</a>',
                    profile_url,
                    matched_name,
                ),
            ))
            last_index = match.end()

        if not parts:
            return description

        parts.append(escape(description[last_index:]))
        return mark_safe("".join(parts))  # ruff: ignore[suspicious-mark-safe-usage] - text is escaped above

    @property
    def clean_name(self) -> str:
        """The campaign name without the game name prefix.

        Only explicit separators are stripped. Names such as
        "EMPULSE Drops" keep the game name instead of becoming just "Drops".

        Examples:
            "Ravendawn - July 2" -> "July 2"
            "Skull & Bones - Closed Beta" -> "Closed Beta" (& is replaced
            with "and")
        """
        self_game: Game | None = self.game

        if not self_game or not self_game.display_name:
            return self.name

        game_variations: list[str] = [self_game.display_name]
        if "&" in self_game.display_name:
            game_variations.append(self_game.display_name.replace("&", "and"))
        if "and" in self_game.display_name:
            game_variations.append(self_game.display_name.replace("and", "&"))

        for game_name in game_variations:
            # Check for different separators after the game name
            for separator in [" - ", " | "]:
                prefix_to_check: str = game_name + separator

                name: str = self.name
                if name.startswith(prefix_to_check):
                    return name.removeprefix(prefix_to_check).strip()

        return self.name

    @property
    def dropscope_url(self) -> str:
        """DropScope URL for this campaign."""
        if not self.game:
            return ""
        game_slug: str = self.game.external_slug
        if not game_slug:
            return ""
        campaign_slug: str = _external_slug(self.name)
        campaign_suffix: str = self.twitch_id.replace("-", "")[-10:]
        if not campaign_slug or not campaign_suffix:
            return f"https://dropscope.games/games/{game_slug}"
        return (
            "https://dropscope.games/campaigns/"
            f"{game_slug}/{campaign_slug}-{campaign_suffix}"
        )

    @property
    def ttv_alerts_url(self) -> str:
        """ttv-alerts URL for this campaign."""
        if not self.game:
            return ""
        game_slug: str = self.game.external_slug
        if not game_slug or not self.twitch_id:
            return ""
        return f"https://ttv-alerts.com/en/drops/{game_slug}#campaign-{self.twitch_id}"

    @property
    def external_site_links(self) -> list[dict[str, str]]:
        """Links to external Twitch drops trackers for this campaign."""
        if not self.game:
            return []
        game_slug: str = self.game.external_slug
        if not game_slug:
            return []
        dropscope_url: str = (
            self.dropscope_url
            if self.is_active
            else f"https://dropscope.games/games/{game_slug}"
        )
        return _external_tracker_links(
            game_slug=game_slug,
            dropscope_url=dropscope_url,
            fenris_url=(
                f"https://twitch-drops.fenrisapps.com/campaigns/{self.twitch_id}/"
            ),
            ttv_alerts_url=self.ttv_alerts_url,
        )

    @property
    def single_reward_benefit(self) -> DropBenefit | None:
        """The only unique reward benefit for this campaign, if it has one."""
        benefits: list[DropBenefit] = []
        seen_benefit_keys: set[int | str] = set()

        for drop in self.time_based_drops.all():  # pyright: ignore[reportAttributeAccessIssue]
            for benefit in drop.benefits.all():  # pyright: ignore[reportAttributeAccessIssue]
                benefit_key: int | str = benefit.pk or benefit.twitch_id
                if benefit_key in seen_benefit_keys:
                    continue

                seen_benefit_keys.add(benefit_key)
                benefits.append(benefit)
                if len(benefits) > 1:
                    return None

        return benefits[0] if benefits else None

    @property
    def single_reward_image_best_url(self) -> str:
        """The best image URL for a campaign that has exactly one reward."""
        benefit: DropBenefit | None = self.single_reward_benefit
        if not benefit:
            return ""
        return benefit.image_best_url

    @property
    def meta_image_url(self) -> str:
        """The preferred campaign image URL for SEO metadata."""
        return self.single_reward_image_best_url or self.image_best_url

    @property
    def image_best_url(self) -> str:
        """The best URL for the campaign image.

        Priority:
        1. Local cached image file
        2. Campaign image URL
        3. First benefit image URL (if campaign has no image)
        """
        try:
            if self.image_file and getattr(self.image_file, "url", None):
                return self.image_file.url
        except (AttributeError, OSError, ValueError) as exc:
            logger.debug("Failed to resolve DropCampaign.image_file url: %s", exc)

        if self.image_url:
            campaign_image_url: str = normalize_twitch_image_url(self.image_url)
            if not _is_default_campaign_image_url(campaign_image_url):
                return campaign_image_url

        # If no campaign image, use the first benefit image
        for drop in self.time_based_drops.all():  # pyright: ignore[reportAttributeAccessIssue]
            for benefit in drop.benefits.all():  # pyright: ignore[reportAttributeAccessIssue]
                benefit_image_url: str = benefit.image_best_url
                if benefit_image_url:
                    return benefit_image_url

        return ""

    @property
    def listing_image_url(self) -> str:
        """A campaign image URL optimized for list views.

        This intentionally avoids traversing drops/benefits to prevent N+1 queries
        in list pages that render many campaigns.
        """
        try:
            if self.image_file and getattr(self.image_file, "url", None):
                return self.image_file.url
        except (AttributeError, OSError, ValueError) as exc:
            logger.debug("Failed to resolve DropCampaign.image_file url: %s", exc)
        campaign_image_url: str = normalize_twitch_image_url(self.image_url or "")
        if _is_default_campaign_image_url(campaign_image_url):
            return ""
        return campaign_image_url

    @property
    def dashboard_image_url(self) -> str:
        """Dashboard-safe campaign or single-reward image URL."""
        benefit: DropBenefit | None = self.single_reward_benefit
        if benefit and benefit.image_asset_url:
            return normalize_twitch_image_url(benefit.image_asset_url)
        campaign_image_url: str = normalize_twitch_image_url(self.image_url or "")
        if _is_default_campaign_image_url(campaign_image_url):
            return ""
        return campaign_image_url

    @property
    def duration_iso(self) -> str:
        """The campaign duration in ISO 8601 format (e.g., 'P3DT4H30M').

        This is used for the <time> element's datetime attribute to provide
        machine-readable duration. If start_at or end_at is missing, returns
        an empty string.
        """
        if not self.start_at or not self.end_at:
            return ""

        total_seconds: int = int((self.end_at - self.start_at).total_seconds())
        if total_seconds < 0:
            total_seconds = abs(total_seconds)

        days, remainder = divmod(total_seconds, 86400)
        hours, remainder = divmod(remainder, 3600)
        minutes, seconds = divmod(remainder, 60)

        time_parts: list[str] = []
        if hours:
            time_parts.append(f"{hours}H")
        if minutes:
            time_parts.append(f"{minutes}M")
        if seconds or not time_parts:
            time_parts.append(f"{seconds}S")

        if days and time_parts:
            return f"P{days}DT{''.join(time_parts)}"
        if days:
            return f"P{days}D"
        return f"PT{''.join(time_parts)}"

    @property
    def is_subscription_only(self) -> bool:
        """Determine if the campaign is subscription only based on its benefits."""
        return any(drop.required_subs > 0 for drop in self.time_based_drops.all())  # pyright: ignore[reportAttributeAccessIssue]

    @property
    def sorted_benefits(self) -> list[DropBenefit]:
        """A sorted list of benefits for the campaign."""
        benefits: list[DropBenefit] = []
        for drop in self.time_based_drops.all():  # pyright: ignore[reportAttributeAccessIssue]
            benefits.extend(drop.benefits.all())  # pyright: ignore[reportAttributeAccessIssue]
        return sorted(benefits, key=lambda benefit: benefit.name)

    @property
    def distinct_benefits(self) -> list[DropBenefit]:
        """List each benefit once when summarizing a campaign."""
        return list({benefit.pk: benefit for benefit in self.sorted_benefits}.values())


# MARK: DropBenefit
@_track_history()
class DropBenefit(auto_prefetch.Model):
    """Represents a benefit that can be earned from a drop."""

    twitch_id = models.TextField(
        help_text="The Twitch ID for this benefit.",
        editable=False,
        unique=True,
    )

    name = models.TextField(
        help_text="Name of the drop benefit.",
        default="N/A",
        blank=True,
    )

    image_asset_url = models.URLField(
        help_text="URL to the benefit's image asset.",
        max_length=500,
        blank=True,
        default="",
    )

    image_file = models.ImageField(
        help_text="Locally cached benefit image served from this site.",
        upload_to="benefits/images/",
        height_field="image_height",
        width_field="image_width",
        blank=True,
        null=True,
    )

    image_width = models.PositiveIntegerField(
        help_text="Width of cached image in pixels.",
        editable=False,
        blank=True,
        null=True,
    )

    image_height = models.PositiveIntegerField(
        help_text="Height of cached image in pixels.",
        editable=False,
        blank=True,
        null=True,
    )

    created_at = models.DateTimeField(
        help_text="Timestamp when the benefit was created. This is from Twitch API and not auto-generated.",
        null=True,
    )

    entitlement_limit = models.PositiveIntegerField(
        help_text="Maximum number of times this benefit can be earned.",
        default=1,
    )

    is_ios_available = models.BooleanField(
        help_text="Whether the benefit is available on iOS.",
        default=False,
    )

    distribution_type = models.TextField(
        help_text="Type of distribution for this benefit.",
        max_length=50,
        blank=True,
        default="",
    )

    kind = models.TextField(
        help_text="Raw reward kind reported by the source API.",
        max_length=50,
        blank=True,
        default="",
    )

    game = auto_prefetch.ForeignKey(
        help_text="Game associated with this benefit.",
        related_name="drop_benefits",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        to=Game,
    )

    owner_organization = auto_prefetch.ForeignKey(
        help_text="Organization that owns this benefit.",
        related_name="drop_benefits",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        to=Organization,
    )

    added_at = models.DateTimeField(
        help_text="Timestamp when this benefit record was created.",
        auto_now_add=True,
    )

    updated_at = models.DateTimeField(
        help_text="Timestamp when this benefit record was last updated.",
        auto_now=True,
    )

    class Meta(auto_prefetch.Model.Meta):
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["-created_at"]),
            models.Index(fields=["twitch_id"]),
            models.Index(fields=["name"]),
            models.Index(fields=["distribution_type"]),
            models.Index(fields=["is_ios_available"]),
            models.Index(fields=["game"]),
            models.Index(fields=["owner_organization"]),
            models.Index(fields=["added_at"]),
            models.Index(fields=["updated_at"]),
            # Composite index for badge award lookups (distribution_type="BADGE", name__in=titles)
            models.Index(fields=["distribution_type", "name"]),
        ]

    def __str__(self) -> str:
        """Return a string representation of the drop benefit."""
        return self.name

    @classmethod
    def with_facepunch_video(cls) -> models.QuerySet[DropBenefit]:
        """Return benefits with their latest archived reward media, when available."""
        return cls.objects.annotate(
            facepunch_video=Coalesce(
                FacepunchAsset.latest_video_for("twitch_benefits"),
                OverwatchAsset.latest_video_for("twitch_benefits"),
                PublisherAsset.latest_video_for("twitch_benefits"),
            ),
            overwatch_image=OverwatchAsset.latest_image_for("twitch_benefits"),
            publisher_image=PublisherAsset.latest_image_for("twitch_benefits"),
        )

    @classmethod
    def with_overwatch_image(cls) -> models.QuerySet[DropBenefit]:
        """Return benefits with their latest archived Overwatch artwork, when available."""
        return cls.with_facepunch_video()

    @classmethod
    def emotes_for_gallery(cls) -> list[dict[str, str | DropCampaign]]:
        """Return emote gallery entries with only fields needed by the template.

        The emote gallery needs benefit image URL and campaign name/twitch_id.
        """
        emote_benefits: QuerySet[DropBenefit, DropBenefit] = (
            cls.objects
            .filter(distribution_type="EMOTE")
            .only(
                "twitch_id",
                "image_asset_url",
                "image_file",
                "image_width",
                "image_height",
            )
            .prefetch_related(
                Prefetch(
                    "drops",
                    queryset=(
                        TimeBasedDrop.objects.select_related("campaign").only(
                            "campaign_id",
                            "campaign__twitch_id",
                            "campaign__name",
                        )
                    ),
                    to_attr="_emote_drops_for_gallery",
                ),
            )
        )

        emotes: list[dict[str, str | DropCampaign]] = []
        for benefit in emote_benefits:
            drop: TimeBasedDrop | None = next(
                (
                    drop
                    for drop in getattr(benefit, "_emote_drops_for_gallery", [])
                    if drop.campaign_id
                ),
                None,
            )
            if not drop:
                continue
            emotes.append({
                "image_url": benefit.image_best_url,
                "campaign": drop.campaign,
            })

        return emotes

    @property
    def image_best_url(self) -> str:
        """The best URL for the benefit image (archived artwork first)."""
        archive_image = getattr(self, "overwatch_image", "") or getattr(
            self,
            "publisher_image",
            "",
        )
        if archive_image:
            try:
                if default_storage.exists(archive_image):
                    return default_storage.url(archive_image)
            except (AttributeError, OSError, ValueError) as exc:
                logger.debug(
                    "Failed to resolve archived benefit image URL: %s",
                    exc,
                )
        try:
            if self.image_file:
                file_name: str = getattr(self.image_file, "name", "")
                if file_name and self.image_file.storage.exists(file_name):
                    file_url: str | None = getattr(self.image_file, "url", None)
                    if file_url:
                        return file_url
        except (AttributeError, OSError, ValueError) as exc:
            logger.debug("Failed to resolve DropBenefit.image_file url: %s", exc)
        return normalize_twitch_image_url(self.image_asset_url or "")

    @property
    def external_site_links(self) -> list[dict[str, str]]:
        """Links to external Twitch drops trackers for this benefit."""
        if self.distribution_type != "BADGE":
            return []
        slug: str = _external_slug(self.name)
        if not slug:
            return []
        return [
            {
                "name": "ttv-alerts",
                "url": f"https://ttv-alerts.com/en/badges/{slug}",
            },
        ]


# MARK: DropBenefitEdge
@_track_history()
class DropBenefitEdge(auto_prefetch.Model):
    """Link a TimeBasedDrop to a DropBenefit."""

    drop = auto_prefetch.ForeignKey(
        help_text="The time-based drop in this relationship.",
        to="twitch.TimeBasedDrop",
        on_delete=models.CASCADE,
    )

    benefit = auto_prefetch.ForeignKey(
        help_text="The benefit in this relationship.",
        on_delete=models.CASCADE,
        to=DropBenefit,
    )

    entitlement_limit = models.PositiveIntegerField(
        help_text="Max times this benefit can be claimed for this drop.",
        default=1,
    )

    claim_count = models.PositiveIntegerField(
        help_text="Number of times this benefit has been claimed, when reported by Twitch.",
        blank=True,
        null=True,
    )

    added_at = models.DateTimeField(
        help_text="Timestamp when this drop-benefit edge was created.",
        auto_now_add=True,
    )

    updated_at = models.DateTimeField(
        help_text="Timestamp when this drop-benefit edge was last updated.",
        auto_now=True,
    )

    class Meta(auto_prefetch.Model.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=("drop", "benefit"),
                name="unique_drop_benefit",
            ),
        ]
        indexes = [
            models.Index(fields=["drop"]),
            models.Index(fields=["benefit"]),
            models.Index(fields=["entitlement_limit"]),
            models.Index(fields=["added_at"]),
            models.Index(fields=["updated_at"]),
        ]

    def __str__(self) -> str:
        """Return a string representation of the drop benefit edge."""
        return f"{self.drop.name} - {self.benefit.name}"


# MARK: TimeBasedDrop
@_track_history()
class TimeBasedDrop(auto_prefetch.Model):
    """Represents a time-based drop in a drop campaign."""

    twitch_id = models.TextField(
        help_text="The Twitch ID for this time-based drop.",
        editable=False,
        unique=True,
    )

    name = models.TextField(
        help_text="Name of the time-based drop.",
    )

    required_minutes_watched = models.PositiveIntegerField(
        help_text="Minutes required to watch before earning this drop.",
        blank=True,
        null=True,
    )

    required_subs = models.PositiveIntegerField(
        help_text="Number of subscriptions required to unlock this drop.",
        default=0,
    )

    precondition_drops = models.JSONField(
        help_text="Raw precondition drops data returned by Twitch.",
        blank=True,
        null=True,
    )

    event_triggered = models.BooleanField(
        help_text="Whether this drop is triggered by an event.",
        default=False,
    )

    requires_drop_ids = models.JSONField(
        help_text="Drop IDs that must be earned before this drop unlocks.",
        default=list,
        blank=True,
    )

    repeat = models.BooleanField(
        help_text="Whether this drop repeats, when reported by the source API.",
        blank=True,
        null=True,
    )

    start_at = models.DateTimeField(
        help_text="Datetime when this drop becomes available.",
        blank=True,
        null=True,
    )

    end_at = models.DateTimeField(
        help_text="Datetime when this drop expires.",
        blank=True,
        null=True,
    )

    campaign = auto_prefetch.ForeignKey(
        help_text="The campaign this drop belongs to.",
        related_name="time_based_drops",
        on_delete=models.CASCADE,
        to=DropCampaign,
    )

    benefits = models.ManyToManyField(
        help_text="Benefits unlocked by this drop.",
        through=DropBenefitEdge,
        related_name="drops",
        to=DropBenefit,
    )

    added_at = models.DateTimeField(
        help_text="Timestamp when this time-based drop record was created.",
        auto_now_add=True,
    )

    updated_at = models.DateTimeField(
        help_text="Timestamp when this time-based drop record was last updated.",
        auto_now=True,
    )

    class Meta(auto_prefetch.Model.Meta):
        ordering = ["start_at"]
        indexes = [
            models.Index(fields=["start_at"]),
            models.Index(fields=["end_at"]),
            models.Index(fields=["campaign"]),
            models.Index(fields=["twitch_id"]),
            models.Index(fields=["name"]),
            models.Index(fields=["required_minutes_watched"]),
            models.Index(fields=["required_subs"]),
            models.Index(fields=["added_at"]),
            models.Index(fields=["updated_at"]),
            # Composite indexes for common queries
            models.Index(fields=["campaign", "start_at"]),
            models.Index(fields=["campaign", "required_minutes_watched"]),
            models.Index(fields=["start_at", "end_at"]),
        ]

    def __str__(self) -> str:
        """Return a string representation of the time-based drop."""
        return self.name


# MARK: RewardCampaign
@_track_history(exclude=["last_seen_at"])
class RewardCampaign(auto_prefetch.Model):
    """Represents a Twitch reward campaign (Quest rewards)."""

    twitch_id = models.TextField(
        help_text="The Twitch ID for this reward campaign.",
        editable=False,
        unique=True,
    )

    name = models.TextField(
        help_text="Name of the reward campaign.",
    )

    brand = models.TextField(
        help_text="Brand associated with the reward campaign.",
        blank=True,
        default="",
    )

    starts_at = models.DateTimeField(
        help_text="Datetime when the reward campaign starts.",
        null=True,
        blank=True,
    )

    ends_at = models.DateTimeField(
        help_text="Datetime when the reward campaign ends.",
        null=True,
        blank=True,
    )

    status = models.TextField(
        max_length=50,
        help_text="Status of the reward campaign.",
        default="UNKNOWN",
    )

    summary = models.TextField(
        help_text="Summary description of the reward campaign.",
        blank=True,
        default="",
    )

    instructions = models.TextField(
        help_text="Instructions for the reward campaign.",
        blank=True,
        default="",
    )

    external_url = models.URLField(
        max_length=500,
        help_text="External URL for the reward campaign.",
        blank=True,
        default="",
    )

    reward_value_url_param = models.TextField(
        help_text="URL parameter for reward value.",
        blank=True,
        default="",
    )

    about_url = models.URLField(
        max_length=500,
        help_text="About URL for the reward campaign.",
        blank=True,
        default="",
    )

    image_url = models.URLField(
        max_length=500,
        help_text="URL to an image representing the reward campaign.",
        blank=True,
        default="",
    )

    image_file = models.ImageField(
        help_text="Locally cached reward campaign image served from this site.",
        upload_to="reward_campaigns/images/",
        width_field="image_width",
        height_field="image_height",
        blank=True,
        null=True,
    )

    image_width = models.PositiveIntegerField(
        help_text="Width of cached image in pixels.",
        editable=False,
        blank=True,
        null=True,
    )

    image_height = models.PositiveIntegerField(
        help_text="Height of cached image in pixels.",
        editable=False,
        blank=True,
        null=True,
    )

    is_sitewide = models.BooleanField(
        help_text="Whether the reward campaign is sitewide.",
        default=False,
    )

    data_source = models.TextField(
        help_text="Identifies the origin tool/script that imported this reward campaign data.",
        max_length=50,
        choices=[
            ("TwitchDropsMiner", "TwitchDropsMiner"),
            ("SunkwiBOT/twitch-drops-api", "SunkwiBOT/twitch-drops-api"),
        ],
        default="TwitchDropsMiner",
    )

    last_seen_at = models.DateTimeField(
        help_text="Timestamp of the newest source observation applied to this reward campaign.",
        blank=True,
        null=True,
        db_index=True,
    )

    changed_at = models.DateTimeField(
        help_text="Timestamp when the source last reported this reward campaign as changed.",
        blank=True,
        null=True,
    )

    first_seen_at = models.DateTimeField(
        help_text="Timestamp when the source first observed this reward campaign.",
        blank=True,
        null=True,
    )

    version = models.PositiveIntegerField(
        help_text="Source-reported version number for this reward campaign.",
        blank=True,
        null=True,
    )

    web_url = models.URLField(
        max_length=2000,
        help_text="Source-provided web URL for this reward campaign.",
        blank=True,
        default="",
    )

    unlock_required_minutes = models.PositiveIntegerField(
        help_text="Minutes watched required to unlock this reward campaign.",
        blank=True,
        null=True,
    )

    unlock_required_subs = models.PositiveIntegerField(
        help_text="Subscriptions required to unlock this reward campaign.",
        blank=True,
        null=True,
    )

    unlock_required_events = models.PositiveIntegerField(
        help_text="Events required to unlock this reward campaign.",
        blank=True,
        null=True,
    )

    unlock_required_turbo_subs = models.PositiveIntegerField(
        help_text="Turbo subscriptions required to unlock this reward campaign.",
        blank=True,
        null=True,
    )

    game = auto_prefetch.ForeignKey(
        help_text="Game associated with this reward campaign (if any).",
        related_name="reward_campaigns",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        to=Game,
    )

    added_at = models.DateTimeField(
        help_text="Timestamp when this reward campaign record was created.",
        auto_now_add=True,
    )

    updated_at = models.DateTimeField(
        help_text="Timestamp when this reward campaign record was last updated.",
        auto_now=True,
    )

    class Meta(auto_prefetch.Model.Meta):
        ordering = ["-starts_at"]
        indexes = [
            models.Index(fields=["-starts_at"], name="tw_reward_starts_desc_idx"),
            models.Index(fields=["ends_at"]),
            models.Index(fields=["twitch_id"]),
            models.Index(fields=["name"]),
            models.Index(fields=["brand"]),
            models.Index(fields=["status"]),
            models.Index(fields=["is_sitewide"]),
            models.Index(fields=["game"]),
            models.Index(fields=["added_at"]),
            models.Index(fields=["updated_at"]),
            # Composite indexes for common queries
            models.Index(
                fields=["starts_at", "ends_at"],
                name="tw_reward_starts_ends_idx",
            ),
            models.Index(
                fields=["ends_at", "-starts_at"],
                name="tw_reward_ends_starts_idx",
            ),
            models.Index(fields=["status", "-starts_at"]),
        ]

    def __str__(self) -> str:
        """Return a string representation of the reward campaign."""
        return f"{self.brand}: {self.name}" if self.brand else self.name

    @classmethod
    def for_game(
        cls,
        game: Game | str,
    ) -> models.QuerySet[RewardCampaign]:
        """Return reward campaigns for a game or eligible category.

        Includes campaigns directly linked to the game and campaigns whose
        reward groups list the game or category as eligible.

        Args:
            game: Game instance or Twitch game/category ID.

        Returns:
            Distinct reward campaign queryset.
        """
        game_id: str = game.twitch_id if isinstance(game, Game) else game
        return cls.objects.filter(
            Q(game__twitch_id=game_id)
            | Q(reward_groups__categories__twitch_id=game_id),
        ).distinct()

    @classmethod
    def active_for_dashboard(
        cls,
        now: datetime.datetime,
    ) -> models.QuerySet[RewardCampaign]:
        """Return active reward campaigns with only dashboard-needed fields."""
        return (
            cls.objects
            .filter(starts_at__lte=now, ends_at__gte=now)
            .only(
                "twitch_id",
                "name",
                "brand",
                "summary",
                "external_url",
                "image_url",
                "image_file",
                "image_width",
                "image_height",
                "starts_at",
                "ends_at",
                "is_sitewide",
                "game",
                "game__twitch_id",
                "game__display_name",
            )
            .select_related("game")
            .prefetch_related("rewards", "reward_groups__rewards")
            .order_by("-starts_at")
        )

    @property
    def display_rewards(self) -> list[Reward]:
        """Direct rewards plus rewards linked through reward groups.

        Returns:
            Unique Reward instances belonging directly to the campaign or
            referenced by one of its reward groups.
        """
        rewards_by_id: dict[str, Reward] = {}
        for reward in self.rewards.all():  # pyright: ignore[reportAttributeAccessIssue]
            rewards_by_id.setdefault(reward.twitch_id, reward)
        for group in self.reward_groups.all():  # pyright: ignore[reportAttributeAccessIssue]
            for reward in group.rewards.all():  # pyright: ignore[reportAttributeAccessIssue]
                rewards_by_id.setdefault(reward.twitch_id, reward)
        return list(rewards_by_id.values())

    @property
    def is_active(self) -> bool:
        """Check if the reward campaign is currently active."""
        now: datetime.datetime = timezone.now()
        if self.starts_at is None or self.ends_at is None:
            return False
        return self.starts_at <= now <= self.ends_at

    @property
    def image_best_url(self) -> str:
        """The best URL for the reward campaign image (local first)."""
        try:
            if self.image_file and getattr(self.image_file, "url", None):
                return self.image_file.url
        except (AttributeError, OSError, ValueError) as exc:
            logger.debug("Failed to resolve RewardCampaign.image_file url: %s", exc)
        return normalize_twitch_image_url(self.image_url or "")


# MARK: Reward
@_track_history()
class Reward(auto_prefetch.Model):
    """Represents an individual reward inside a Twitch reward campaign."""

    twitch_id = models.TextField(
        help_text="The Twitch ID for this reward.",
        editable=False,
        unique=True,
    )

    reward_campaign = auto_prefetch.ForeignKey(
        help_text="The reward campaign this reward belongs to.",
        related_name="rewards",
        on_delete=models.CASCADE,
        to=RewardCampaign,
    )

    name = models.TextField(
        help_text="Name of the reward.",
    )

    banner_image_url = models.URLField(
        help_text="URL to the reward's banner image.",
        max_length=500,
        blank=True,
        default="",
    )

    thumbnail_image_url = models.URLField(
        help_text="URL to the reward's thumbnail image.",
        max_length=500,
        blank=True,
        default="",
    )

    image_file = models.ImageField(
        help_text="Locally cached reward image served from this site.",
        upload_to="rewards/images/",
        width_field="image_width",
        height_field="image_height",
        blank=True,
        null=True,
    )

    image_width = models.PositiveIntegerField(
        help_text="Width of cached image in pixels.",
        editable=False,
        blank=True,
        null=True,
    )

    image_height = models.PositiveIntegerField(
        help_text="Height of cached image in pixels.",
        editable=False,
        blank=True,
        null=True,
    )

    earnable_until = models.DateTimeField(
        help_text="Datetime until which the reward can be earned.",
        null=True,
        blank=True,
    )

    redemption_instructions = models.TextField(
        help_text="Instructions for redeeming the reward.",
        blank=True,
        default="",
    )

    redemption_url = models.URLField(
        help_text="URL to redeem the reward.",
        max_length=500,
        blank=True,
        default="",
    )

    added_at = models.DateTimeField(
        help_text="Timestamp when this reward record was created.",
        auto_now_add=True,
    )

    updated_at = models.DateTimeField(
        help_text="Timestamp when this reward record was last updated.",
        auto_now=True,
    )

    class Meta(auto_prefetch.Model.Meta):
        ordering = ["earnable_until", "name"]
        indexes = [
            models.Index(fields=["twitch_id"]),
            models.Index(fields=["reward_campaign"]),
            models.Index(fields=["earnable_until"]),
            models.Index(fields=["name"]),
            models.Index(fields=["reward_campaign", "earnable_until"]),
        ]

    def __str__(self) -> str:
        """Return a string representation of the reward."""
        return f"{self.reward_campaign}: {self.name}"

    @property
    def image_best_url(self) -> str:
        """The best URL for the reward image (local first, then thumbnail, then banner)."""
        try:
            if self.image_file and getattr(self.image_file, "url", None):
                return self.image_file.url
        except (AttributeError, OSError, ValueError) as exc:
            logger.debug("Failed to resolve Reward.image_file url: %s", exc)
        return normalize_twitch_image_url(
            self.thumbnail_image_url or self.banner_image_url or "",
        )


# MARK: RewardCampaignGroup
@_track_history()
class RewardCampaignGroup(auto_prefetch.Model):
    """A reward group within a Twitch reward campaign."""

    reward_campaign = auto_prefetch.ForeignKey(
        help_text="The reward campaign this group belongs to.",
        related_name="reward_groups",
        on_delete=models.CASCADE,
        to=RewardCampaign,
    )
    twitch_id = models.TextField(
        help_text="Source-provided ID for this reward group.",
        unique=True,
        editable=False,
    )
    position = models.PositiveIntegerField(
        help_text="Order of this group within the reward campaign.",
        default=0,
    )
    required_minutes = models.PositiveIntegerField(
        help_text="Minutes watched required for this group.",
        blank=True,
        null=True,
    )
    required_subs = models.PositiveIntegerField(
        help_text="Subscriptions required for this group.",
        blank=True,
        null=True,
    )
    required_events = models.PositiveIntegerField(
        help_text="Events required for this group.",
        blank=True,
        null=True,
    )
    required_turbo_subs = models.PositiveIntegerField(
        help_text="Turbo subscriptions required for this group.",
        blank=True,
        null=True,
    )
    repeat_every_hours = models.PositiveIntegerField(
        help_text="Repeat interval in hours for this group.",
        blank=True,
        null=True,
    )
    repeat_times = models.PositiveIntegerField(
        help_text="Number of repeats for this group.",
        blank=True,
        null=True,
    )
    categories = models.ManyToManyField(
        help_text="Twitch categories/games eligible for this group.",
        related_name="reward_campaign_groups",
        to=Game,
        blank=True,
    )
    rewards = models.ManyToManyField(
        help_text="Individual rewards included in this group.",
        related_name="reward_groups",
        to="twitch.Reward",
        blank=True,
    )
    added_at = models.DateTimeField(
        help_text="Timestamp when this reward group record was created.",
        auto_now_add=True,
    )
    updated_at = models.DateTimeField(
        help_text="Timestamp when this reward group record was last updated.",
        auto_now=True,
    )

    class Meta(auto_prefetch.Model.Meta):
        ordering = ["position", "twitch_id"]
        indexes = [
            models.Index(fields=["reward_campaign"]),
            models.Index(fields=["twitch_id"]),
            models.Index(fields=["reward_campaign", "position"]),
        ]

    def __str__(self) -> str:
        """Return a string representation of the reward group."""
        return f"{self.reward_campaign}: group {self.twitch_id}"


# MARK: ChatBadgeSet
class ChatBadgeSet(auto_prefetch.Model):
    """Represents a set of Twitch global chat badges (e.g., VIP, Subscriber, Bits)."""

    set_id = models.TextField(
        help_text="Identifier for this badge set (e.g., 'vip', 'subscriber', 'bits').",
        verbose_name="Set ID",
        unique=True,
    )

    added_at = models.DateTimeField(
        help_text="Timestamp when this badge set record was created.",
        verbose_name="Added At",
        auto_now_add=True,
        editable=False,
    )

    updated_at = models.DateTimeField(
        help_text="Timestamp when this badge set record was last updated.",
        verbose_name="Updated At",
        editable=False,
        auto_now=True,
    )

    class Meta(auto_prefetch.Model.Meta):
        ordering = ["set_id"]
        indexes = [
            models.Index(fields=["set_id"]),
            models.Index(fields=["added_at"]),
            models.Index(fields=["updated_at"]),
        ]

    def __str__(self) -> str:
        """Return a string representation of the badge set."""
        return self.set_id

    @property
    def external_site_links(self) -> list[dict[str, str]]:
        """Links to external Twitch badge trackers for this badge set."""
        slug: str = _external_slug(self.set_id)
        if not slug:
            return []
        return [
            {
                "name": "ttv-alerts",
                "url": f"https://ttv-alerts.com/en/badges/{slug}",
            },
        ]

    @classmethod
    def for_list_view(cls) -> QuerySet[ChatBadgeSet]:
        """Return all badge sets with badges prefetched, ordered by set_id."""
        return cls.objects.prefetch_related(
            Prefetch("badges", queryset=ChatBadge.objects.order_by("badge_id")),
        ).order_by("set_id")

    @classmethod
    def for_detail_view(cls, set_id: str) -> ChatBadgeSet:
        """Return a single badge set with badges prefetched."""
        return cls.objects.prefetch_related(
            Prefetch("badges", queryset=ChatBadge.objects.order_by("badge_id")),
        ).get(set_id=set_id)


# MARK: ChatBadge
class ChatBadge(auto_prefetch.Model):
    """Represents a specific version of a Twitch global chat badge."""

    badge_set = auto_prefetch.ForeignKey(
        help_text="The badge set this badge belongs to.",
        on_delete=models.CASCADE,
        verbose_name="Badge Set",
        related_name="badges",
        to=ChatBadgeSet,
    )

    badge_id = models.TextField(
        help_text="Version identifier for this badge (e.g., '1', 'Alliance', '10000').",
        verbose_name="Badge ID",
    )

    image_url_1x = models.URLField(
        help_text="URL to the small version (18px x 18px) of the badge.",
        verbose_name="Image URL (18px)",
        max_length=500,
    )

    image_url_2x = models.URLField(
        help_text="URL to the medium version (36px x 36px) of the badge.",
        verbose_name="Image URL (36px)",
        max_length=500,
    )

    image_url_4x = models.URLField(
        help_text="URL to the large version (72px x 72px) of the badge.",
        verbose_name="Image URL (72px)",
        max_length=500,
    )

    title = models.TextField(
        help_text="The title of the badge (e.g., 'VIP').",
        verbose_name="Title",
    )

    description = models.TextField(
        help_text="The description of the badge.",
        verbose_name="Description",
    )

    click_action = models.TextField(  # ruff:ignore[django-nullable-model-string-field]
        help_text="The action to take when clicking on the badge (e.g., 'visit_url').",
        verbose_name="Click Action",
        blank=True,
        null=True,
    )

    click_url = models.URLField(  # ruff:ignore[django-nullable-model-string-field]
        help_text="The URL to navigate to when clicking on the badge.",
        verbose_name="Click URL",
        max_length=500,
        blank=True,
        null=True,
    )

    first_seen_at = models.DateTimeField(
        help_text="Timestamp when the source first observed this badge.",
        blank=True,
        null=True,
    )

    changed_at = models.DateTimeField(
        help_text="Timestamp when the source last reported this badge as changed.",
        blank=True,
        null=True,
    )

    version = models.PositiveIntegerField(
        help_text="Source-reported version number for this badge.",
        blank=True,
        null=True,
    )

    web_url = models.URLField(
        help_text="Source-provided web URL for this badge.",
        max_length=2000,
        blank=True,
        default="",
    )

    availability_cost = models.TextField(
        help_text="Availability cost reported by the source (FREE/PAID).",
        max_length=50,
        blank=True,
        default="",
    )

    availability_status = models.TextField(
        help_text="Availability status reported by the source.",
        max_length=50,
        blank=True,
        default="",
    )

    availability_start_at = models.DateTimeField(
        help_text="Availability start timestamp.",
        blank=True,
        null=True,
    )

    availability_end_at = models.DateTimeField(
        help_text="Availability end timestamp.",
        blank=True,
        null=True,
    )

    availability_removed_at = models.DateTimeField(
        help_text="Availability removed timestamp.",
        blank=True,
        null=True,
    )

    availability_event_title = models.TextField(
        help_text="Event title associated with availability.",
        blank=True,
        default="",
    )

    availability_objectives = models.JSONField(
        help_text="Availability objective descriptions.",
        default=list,
        blank=True,
    )

    availability_rarity = models.JSONField(
        help_text="Availability rarity details (tier, rank, percentile, wearers).",
        default=dict,
        blank=True,
    )

    availability_watch_days = models.PositiveIntegerField(
        help_text="Number of days in the availability watch window.",
        blank=True,
        null=True,
    )

    availability_watch_minutes = models.PositiveIntegerField(
        help_text="Number of minutes in the availability watch window.",
        blank=True,
        null=True,
    )

    availability_evolves_from_set_id = models.TextField(
        help_text="Badge set ID this availability evolves from.",
        blank=True,
        default="",
    )

    availability_evolves_from_version_id = models.TextField(
        help_text="Badge version ID this availability evolves from.",
        blank=True,
        default="",
    )

    requirement_campaign_id = models.TextField(
        help_text="Campaign ID associated with earning this badge.",
        blank=True,
        default="",
    )

    requirement_campaign_image_url = models.URLField(
        help_text="Campaign image URL associated with earning this badge.",
        max_length=2000,
        blank=True,
        default="",
    )

    requirement_campaign_name = models.TextField(
        help_text="Campaign name associated with earning this badge.",
        blank=True,
        default="",
    )

    requirement_categories = models.JSONField(
        help_text="Category objects associated with earning this badge.",
        default=list,
        blank=True,
    )

    requirement_channel_count = models.PositiveIntegerField(
        help_text="Number of eligible channels in the badge requirement.",
        blank=True,
        null=True,
    )

    requirement_channels = models.JSONField(
        help_text="Eligible channel logins in the badge requirement.",
        default=list,
        blank=True,
    )

    requirement_collection_chest_size = models.PositiveIntegerField(
        help_text="Collection chest size for this badge.",
        blank=True,
        null=True,
    )

    requirement_collection_complete_all = models.BooleanField(
        help_text="Whether the badge collection requires completing all items.",
        blank=True,
        null=True,
    )

    requirement_end_at = models.DateTimeField(
        help_text="Requirement end timestamp.",
        blank=True,
        null=True,
    )

    requirement_start_at = models.DateTimeField(
        help_text="Requirement start timestamp.",
        blank=True,
        null=True,
    )

    requirement_evolves_from_set_id = models.TextField(
        help_text="Badge set ID this requirement evolves from.",
        blank=True,
        default="",
    )

    requirement_evolves_from_version_id = models.TextField(
        help_text="Badge version ID this requirement evolves from.",
        blank=True,
        default="",
    )

    requirement_game_id = models.TextField(
        help_text="Twitch game/category ID associated with this badge requirement.",
        blank=True,
        default="",
    )

    requirement_game_name = models.TextField(
        help_text="Twitch game/category name associated with this badge requirement.",
        blank=True,
        default="",
    )

    requirement_repeat_every_hours = models.PositiveIntegerField(
        help_text="Repeat interval in hours for this badge requirement.",
        blank=True,
        null=True,
    )

    requirement_repeat_times = models.PositiveIntegerField(
        help_text="Number of repeats for this badge requirement.",
        blank=True,
        null=True,
    )

    requirement_required_minutes = models.PositiveIntegerField(
        help_text="Minutes of watch time required for this badge.",
        blank=True,
        null=True,
    )

    requirement_required_subs = models.PositiveIntegerField(
        help_text="Subscriptions required for this badge.",
        blank=True,
        null=True,
    )

    requirement_source = models.TextField(
        help_text="Source of the badge requirement data.",
        max_length=50,
        blank=True,
        default="",
    )

    requirement_watch_time_only = models.BooleanField(
        help_text="Whether this badge requirement is watch-time only.",
        blank=True,
        null=True,
    )

    added_at = models.DateTimeField(
        help_text="Timestamp when this badge record was created.",
        verbose_name="Added At",
        auto_now_add=True,
        editable=False,
    )

    updated_at = models.DateTimeField(
        help_text="Timestamp when this badge record was last updated.",
        verbose_name="Updated At",
        editable=False,
        auto_now=True,
    )

    class Meta(auto_prefetch.Model.Meta):
        ordering = ["badge_set", "badge_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["badge_set", "badge_id"],
                name="unique_badge_set_id",
            ),
        ]
        indexes = [
            models.Index(fields=["badge_set"]),
            models.Index(fields=["badge_id"]),
            models.Index(fields=["title"]),
            models.Index(fields=["added_at"]),
            models.Index(fields=["updated_at"]),
        ]

    def __str__(self) -> str:
        """Return a string representation of the badge."""
        return f"{self.badge_set.set_id}/{self.badge_id}: {self.title}"

    @staticmethod
    def award_campaigns_by_title(titles: list[str]) -> dict[str, list[DropCampaign]]:
        """Batch-fetch DropCampaigns that award badges matching the given titles.

        Avoids N+1 queries: one query traverses DropBenefit → TimeBasedDrop → DropCampaign
        to get (benefit_name, campaign_pk) pairs, then one more query fetches the campaigns.

        Returns:
            Mapping of badge title to a list of DropCampaigns awarding it.
            Titles with no matching campaigns are omitted.
        """
        if not titles:
            return {}

        # Single JOIN query: (benefit_name, campaign_pk) via the M2M chain
        # DropBenefit -> DropBenefitEdge -> TimeBasedDrop -> DropCampaign (FK column)
        pairs: list[tuple[str, int | None]] = list(
            DropBenefit.objects
            .filter(distribution_type="BADGE", name__in=titles)
            .values_list("name", "drops__campaign_id")
            .distinct(),
        )

        title_to_campaign_pks: dict[str, set[int]] = {}
        for name, campaign_pk in pairs:
            if campaign_pk is not None:
                title_to_campaign_pks.setdefault(name, set()).add(campaign_pk)

        if not title_to_campaign_pks:
            return {}

        all_campaign_pks = {pk for pks in title_to_campaign_pks.values() for pk in pks}
        campaigns_by_pk: dict[int, DropCampaign] = {
            c.pk: c for c in DropCampaign.objects.filter(pk__in=all_campaign_pks)
        }
        return {
            title: [campaigns_by_pk[pk] for pk in sorted(pks) if pk in campaigns_by_pk]
            for title, pks in title_to_campaign_pks.items()
        }


# MARK: Through-model history
@pghistory.track(
    pghistory.InsertEvent("channel_added"),
    pghistory.DeleteEvent("channel_removed"),
    obj_field=None,
    meta={
        "indexes": [
            models.Index(fields=["-pgh_created_at"]),
        ],
    },
)
class DropCampaignAllowedChannel(DropCampaign.allow_channels.through):
    """Proxy used to track channel add/remove events for campaigns."""

    class Meta:
        """Configure the proxy model."""

        proxy = True


@pghistory.track(
    pghistory.InsertEvent("owner_added"),
    pghistory.DeleteEvent("owner_removed"),
    obj_field=None,
    meta={
        "indexes": [
            models.Index(fields=["-pgh_created_at"]),
        ],
    },
)
class GameOwner(Game.owners.through):
    """Proxy used to track game owner add/remove events."""

    class Meta:
        """Configure the proxy model."""

        proxy = True
