from __future__ import annotations

import csv
import datetime
import json
import logging
import operator
import re
from collections import OrderedDict
from typing import TYPE_CHECKING
from typing import Any
from typing import Literal
from urllib.parse import urlencode
from urllib.parse import urlsplit
from urllib.parse import urlunsplit

from django.core.paginator import EmptyPage
from django.core.paginator import Page
from django.core.paginator import PageNotAnInteger
from django.core.paginator import Paginator
from django.db.models import Case
from django.db.models import Count
from django.db.models import Max
from django.db.models import Min
from django.db.models import Q
from django.db.models import When
from django.db.models.query import QuerySet
from django.http import Http404
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.generic import DetailView
from django.views.generic import ListView

from core.base_url import build_absolute_uri
from core.campaign_timing import campaign_time_left_badge
from core.campaign_timing import campaign_timing_stats
from core.campaign_timing import format_minutes_range
from core.discord_embed import TWITCH_ACCENT_COLOR
from core.discord_embed import embed_buttons
from core.discord_embed import escape_markdown
from core.pagination import build_canonical_url
from core.pagination import paginate
from core.seo import MAX_META_DESCRIPTION_LENGTH
from core.seo import build_image_object
from core.seo import build_meta_description
from core.seo import truncate_description
from core.seo import truncate_title
from facepunch.links import recent_captures
from overwatch.links import recent_captures as recent_overwatch_captures
from publishers.models import Snapshot as PublisherSnapshot
from twitch.history import MODEL_FILTER_LABELS
from twitch.history import HistoryPage
from twitch.history import build_event_detail
from twitch.history import build_event_rows
from twitch.history import campaign_history_querysets
from twitch.history import channel_history_querysets
from twitch.history import event_detail_by_slug
from twitch.history import game_history_querysets
from twitch.history import history_page
from twitch.history import history_page_for_querysets
from twitch.history import organization_history_querysets
from twitch.history import reward_campaign_history_querysets
from twitch.models import Channel
from twitch.models import ChatBadge
from twitch.models import ChatBadgeSet
from twitch.models import DropBenefit
from twitch.models import DropBenefitEdge
from twitch.models import DropCampaign
from twitch.models import Game
from twitch.models import Organization
from twitch.models import Reward
from twitch.models import RewardCampaign
from twitch.models import RewardCampaignGroup
from twitch.models import TimeBasedDrop

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.db.models import QuerySet
    from django.http import HttpRequest

    from core.seo import SeoMeta

logger: logging.Logger = logging.getLogger("ttvdrops.views")

type HistoryEntity = DropCampaign | Game | Organization | Channel | RewardCampaign


def _selected_tab(
    request: HttpRequest,
    *,
    default: str,
    allowed: frozenset[str],
) -> str:
    """Return the server-rendered tab requested by the user.

    Args:
        request: The HTTP request.
        default: Tab to show when none or an unknown tab is requested.
        allowed: Tab names accepted by the page.

    Returns:
        A valid tab name.
    """
    tab: str = request.GET.get("tab", "")
    return tab if tab in allowed else default


def _gallery_items(
    items: Iterable[tuple[str, str]],
    *,
    exclude_url: str = "",
    limit: int = 6,
) -> list[dict[str, str]]:
    """Build deduplicated media gallery items for Discord component embeds.

    Args:
        items: ``(description, image_url)`` pairs.
        exclude_url: Image URL to skip, typically the embed thumbnail.
        limit: Maximum number of gallery items.

    Returns:
        list[dict[str, str]]: Gallery items with ``url`` and ``description``.
    """
    gallery: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for description, image_url in items:
        if not image_url or image_url == exclude_url or image_url in seen_urls:
            continue
        seen_urls.add(image_url)
        gallery.append({"url": image_url, "description": description})
        if len(gallery) >= limit:
            break
    return gallery


def _pick_owner(owners: list[Organization]) -> Organization | None:
    """Return the most relevant owner, skipping generic Twitch org names when possible.

    Args:
        owners: List of Organization objects associated with a game.

    Returns:
        The first non-generic owner, or the first owner if all are generic, or None.
    """
    if not owners:
        return None

    # Twitch Gaming is Twitch's own generic publishing label; when a game has multiple
    # owners we prefer the actual game publisher over it for attribution.
    generic_orgs: frozenset[str] = frozenset({"Twitch Gaming", "Twitch"})
    preferred: list[Organization] = [o for o in owners if o.name not in generic_orgs]

    return preferred[0] if preferred else owners[0]


def _build_image_object(
    request: HttpRequest,
    image_url: str,
    creator_name: str,
    creator_url: str,
    *,
    copyright_notice: str | None = None,
) -> dict[str, Any]:
    """Build a Schema.org ImageObject with attribution metadata.

    Args:
        request: The HTTP request used for absolute URL building.
        image_url: Relative or absolute image URL.
        creator_name: Human-readable creator/owner name.
        creator_url: URL for the creator organization or fallback owner page.
        copyright_notice: Optional copyright text.

    Returns:
        Dict with ImageObject fields used in structured data.
    """
    return build_image_object(
        image_url,
        creator_name,
        creator_url,
        copyright_notice=copyright_notice,
    )


def _truncate_description(
    text: str,
    max_length: int = MAX_META_DESCRIPTION_LENGTH,
) -> str:
    """Truncate text to a reasonable description length (for meta tags).

    Returns:
        Truncated text with ellipsis if needed.
    """
    return truncate_description(text, max_length)


def _meta_description(text: str | None) -> str:
    """Return a meta description long enough to be useful in search results."""
    default_description = "Archive of Twitch drops, campaigns, rewards, and more."
    padding = (
        "Explore the Twitch drops archive, follow new campaigns via RSS feeds, "
        "and query rewards with the free JSON API on ttvdrops."
    )
    return build_meta_description(
        text,
        default=default_description,
        padding=padding,
    )


def _format_campaign_date_range(
    start_at: datetime.datetime | None,
    end_at: datetime.datetime | None,
) -> str:
    """Return a compact human-readable campaign date range.

    Args:
        start_at: Campaign start time.
        end_at: Campaign end time.

    Returns:
        A date range like ``Dec 29 to 30, 2026``, or an empty string.
    """
    if start_at and end_at:
        start_date: str = f"{start_at:%b} {start_at.day}"
        end_date: str = f"{end_at:%b} {end_at.day}"
        if start_at.date() == end_at.date():
            return f"{start_date}, {start_at.year}"
        if start_at.year == end_at.year:
            if start_at.month == end_at.month:
                return f"{start_date}-{end_at.day}, {start_at.year}"
            return f"{start_date}-{end_date}, {start_at.year}"
        return f"{start_date}, {start_at.year}-{end_date}, {end_at.year}"
    if start_at:
        return f"{start_at:%b} {start_at.day}, {start_at.year}"
    if end_at:
        return f"{end_at:%b} {end_at.day}, {end_at.year}"
    return ""


def _campaign_drop_stats(
    enhanced_drops: list[dict[str, Any]],
) -> tuple[int, int, int]:
    """Return reward count and min/max watch time for campaign drops."""
    benefit_ids: set[int | str] = set()
    watch_minutes: list[int] = []
    for entry in enhanced_drops:
        drop: TimeBasedDrop = entry["drop"]
        benefit_ids.update(
            benefit.pk or benefit.twitch_id for benefit in drop.benefits.all()
        )
        if drop.required_minutes_watched and not drop.required_subs:
            watch_minutes.append(drop.required_minutes_watched)
    if not watch_minutes:
        return len(benefit_ids), 0, 0
    return len(benefit_ids), min(watch_minutes), max(watch_minutes)


def _campaign_meta_description(
    campaign: DropCampaign,
    enhanced_drops: list[dict[str, Any]],
    game_name: str,
    campaign_name: str,
) -> str:
    """Build a complete, campaign-specific search description.

    Args:
        campaign: Campaign being described.
        enhanced_drops: Drop entries with benefits and watch requirements.
        game_name: Game display name.
        campaign_name: Campaign display name.

    Returns:
        A complete description capped at the meta description limit.
    """
    reward_count, watch_min, watch_max = _campaign_drop_stats(enhanced_drops)
    date_range: str = _format_campaign_date_range(
        campaign.start_at,
        campaign.end_at,
    )
    description: str = f"{game_name} Twitch Drops: {campaign_name}"
    if date_range:
        description += f" runs {date_range}."
    else:
        description += "."

    facts: list[str] = []
    if reward_count:
        if reward_count < len(enhanced_drops):
            facts.append(
                f"{len(enhanced_drops)} drops across {reward_count} reward "
                f"type{'s' if reward_count != 1 else ''}",
            )
        else:
            facts.append(f"{reward_count} reward{'s' if reward_count != 1 else ''}")
    if watch_min:
        watch_text: str = (
            f"{watch_min} minutes"
            if watch_min == watch_max
            else f"{watch_min}-{watch_max} minutes"
        )
        facts.append(f"{watch_text} of watch time")
    if facts:
        description += f" {' and '.join(facts)}."

    return truncate_description(description, MAX_META_DESCRIPTION_LENGTH)


def _annotate_drop_benefits(
    enhanced_drops: list[dict[str, Any]],
    campaign_name: str,
) -> dict[int | str, str]:
    """Add unique display names and alt text to campaign drop benefits.

    Returns:
        Mapping of benefit keys to display names.
    """
    benefits_by_key: dict[int | str, DropBenefit] = {}
    name_counts: dict[str, int] = {}
    for entry in enhanced_drops:
        drop: TimeBasedDrop = entry["drop"]
        for benefit in drop.benefits.all():
            key: int | str = benefit.pk or benefit.twitch_id
            if key in benefits_by_key:
                continue
            benefits_by_key[key] = benefit
            cleaned_name: str = (benefit.name or "Reward").strip() or "Reward"
            folded: str = cleaned_name.casefold()
            name_counts[folded] = name_counts.get(folded, 0) + 1

    display_names: dict[int | str, str] = {}
    seen_counts: dict[str, int] = {}
    for key, benefit in benefits_by_key.items():
        cleaned_name = (benefit.name or "Reward").strip() or "Reward"
        folded = cleaned_name.casefold()
        if name_counts[folded] > 1:
            seen_counts[folded] = seen_counts.get(folded, 0) + 1
            display_names[key] = f"{cleaned_name} reward #{seen_counts[folded]}"
        else:
            display_names[key] = cleaned_name

    for entry in enhanced_drops:
        drop = entry["drop"]
        requirement: str = _drop_requirement_label(drop)
        display_benefits: list[dict[str, Any]] = []
        for benefit in drop.benefits.all():
            key = benefit.pk or benefit.twitch_id
            display_name: str = display_names.get(
                key,
                (benefit.name or "Reward").strip() or "Reward",
            )
            alt_text: str = f"{display_name} icon for {drop.name} in {campaign_name}"
            if requirement:
                alt_text = (
                    f"{display_name} icon, {requirement}, "
                    f"for {drop.name} in {campaign_name}"
                )
            display_benefits.append({
                "benefit": benefit,
                "display_name": display_name,
                "alt_text": alt_text,
            })
        entry["display_benefits"] = display_benefits
    return display_names


def _adjacent_campaigns(
    campaign: DropCampaign,
) -> tuple[DropCampaign | None, DropCampaign | None]:
    """Return the previous and next campaign for the same game."""
    if not campaign.start_at or not campaign.game_id:
        return None, None
    base_queryset = (
        DropCampaign.objects
        .filter(game_id=campaign.game_id)
        .exclude(pk=campaign.pk)
        .select_related("game")
        .only(
            "twitch_id",
            "name",
            "start_at",
            "end_at",
            "game__twitch_id",
            "game__display_name",
        )
    )
    previous_campaign: DropCampaign | None = (
        base_queryset
        .filter(start_at__lt=campaign.start_at)
        .order_by("-start_at", "-pk")
        .first()
    )
    next_campaign: DropCampaign | None = (
        base_queryset
        .filter(start_at__gt=campaign.start_at)
        .order_by("start_at", "pk")
        .first()
    )
    return previous_campaign, next_campaign


def _discord_timestamp(value: datetime.datetime | None, style: str = "F") -> str:
    """Return a Discord timestamp token for a datetime.

    Args:
        value: Datetime to format, or None when the date is unknown.
        style: Discord timestamp style flag, such as ``F`` or ``R``.

    Returns:
        str: Timestamp token like ``<t:1794427200:F>``, or an empty string.
    """
    if value is None:
        return ""
    return f"<t:{int(value.timestamp())}:{style}>"


def _drop_requirement_label(drop: TimeBasedDrop) -> str:
    """Return a compact requirement label for a drop.

    Args:
        drop: Time-based drop.

    Returns:
        str: Label such as ``"30 min watched + 1 sub"``.
    """
    parts: list[str] = []
    if drop.required_minutes_watched:
        parts.append(f"{drop.required_minutes_watched} min watched")
    if drop.required_subs:
        suffix: str = "" if drop.required_subs == 1 else "s"
        parts.append(f"{drop.required_subs} sub{suffix}")
    return " + ".join(parts)


def _drop_reward_names(drop: TimeBasedDrop) -> list[str]:
    """Return the reward names unlocked by a drop.

    Args:
        drop: Time-based drop.

    Returns:
        list[str]: Unique benefit names, falling back to the drop name.
    """
    names: list[str] = []
    for benefit in drop.benefits.all():
        name: str = (benefit.name or "").strip()
        if name and name not in names:
            names.append(name)
    if not names:
        name = (drop.name or "").strip()
        if name:
            names.append(name)
    return names


def _drop_availability_label(
    drop: TimeBasedDrop,
    campaign: DropCampaign,
) -> str:
    """Return a timestamp range when a drop's availability differs.

    Args:
        drop: Time-based drop.
        campaign: Campaign that owns the drop.

    Returns:
        str: Timestamp range, or an empty string when the drop uses the
        campaign's full window.
    """
    drop_start = drop.start_at
    drop_end = drop.end_at
    start_differs: bool = drop_start is not None and drop_start != campaign.start_at
    end_differs: bool = drop_end is not None and drop_end != campaign.end_at
    if not (start_differs or end_differs):
        return ""

    start: datetime.datetime | None = drop_start or campaign.start_at
    end: datetime.datetime | None = drop_end or campaign.end_at
    start_token: str = _discord_timestamp(start, "f")
    end_token: str = _discord_timestamp(end, "f")
    if start_token and end_token:
        return f"{start_token} - {end_token}"
    return start_token or end_token


def _campaign_embed_description(
    campaign: DropCampaign,
    drops: list[dict[str, Any]],
    channels: list[Channel],
) -> str:
    """Build a Discord markdown body with campaign dates, drops, and channels.

    Args:
        campaign: Campaign being rendered.
        drops: Enhanced drop entries from ``DropCampaign.enhanced_drops_for_detail``.
        channels: Channels allowed to award the campaign's drops.

    Returns:
        str: Markdown suitable for a Discord Text Display component.
    """
    blocks: list[str] = []

    start_absolute: str = _discord_timestamp(campaign.start_at, "F")
    end_absolute: str = _discord_timestamp(campaign.end_at, "F")
    date_lines: list[str] = []
    if start_absolute:
        date_lines.append(
            f"**Starts:** {start_absolute} ({_discord_timestamp(campaign.start_at, 'R')})",
        )
    if end_absolute:
        date_lines.append(
            f"**Ends:** {end_absolute} ({_discord_timestamp(campaign.end_at, 'R')})",
        )
    if date_lines:
        blocks.append("\n".join(date_lines))

    drop_lines: list[str] = []
    for entry in drops:
        drop: TimeBasedDrop = entry["drop"]
        requirement: str = _drop_requirement_label(drop)
        reward_names: list[str] = _drop_reward_names(drop)
        reward_text: str = ", ".join(
            escape_markdown(name) for name in reward_names
        ) or escape_markdown(drop.name or "Drop")
        drop_line: str = (
            f"- {requirement}: {reward_text}" if requirement else f"- {reward_text}"
        )
        availability: str = _drop_availability_label(drop, campaign)
        if availability:
            drop_line += f" ({availability})"
        drop_lines.append(drop_line)
    if drop_lines:
        blocks.append("**Drops**\n" + "\n".join(drop_lines))

    if channels:
        max_embed_channels = 8
        shown_channels: list[str] = [
            escape_markdown(channel.preferred_name)
            for channel in channels[:max_embed_channels]
        ]
        channel_text: str = ", ".join(shown_channels)
        hidden_count: int = len(channels) - len(shown_channels)
        if hidden_count > 0:
            channel_text += f" +{hidden_count} more"
        blocks.append("**Channels**\n" + channel_text)

    return "\n\n".join(blocks)


def _game_embed_description(
    *,
    game_name: str,
    owner_name: str,
    campaign_count: int,
    reward_count: int,
    campaigns: list[DropCampaign],
    active_campaigns: list[DropCampaign],
    upcoming_campaigns: list[DropCampaign],
    expired_campaigns: list[DropCampaign],
) -> str:
    """Build a Discord markdown summary for a game page embed.

    Lists active, upcoming, and past campaigns with relative timestamps instead
    of the truncated meta description used for search results.

    Args:
        game_name: Game display name.
        owner_name: Preferred owner name, or an empty string when unknown.
        campaign_count: Total number of drop campaigns for the game.
        reward_count: Number of reward campaigns for the game.
        campaigns: All drop campaigns, used as a fallback when dates are missing.
        active_campaigns: Campaigns currently running.
        upcoming_campaigns: Campaigns that have not started yet.
        expired_campaigns: Campaigns that have ended.

    Returns:
        str: Markdown description suitable for a Discord Text Display.
    """
    max_embed_campaigns = 5
    blocks: list[str] = []
    escaped_game_name: str = escape_markdown(game_name)
    owner_phrase: str = f" from {escape_markdown(owner_name)}" if owner_name else ""
    if campaign_count:
        campaign_word: str = "" if campaign_count == 1 else "s"
        summary: str = (
            f"{escaped_game_name}{owner_phrase} has {campaign_count} Twitch drop "
            f"campaign{campaign_word} in the archive"
        )
        if reward_count:
            reward_word: str = "" if reward_count == 1 else "s"
            summary += f" and {reward_count} reward campaign{reward_word}"
        summary += "."
    else:
        summary = (
            f"{escaped_game_name}{owner_phrase} has no Twitch drop campaigns in the "
            "TTVDrops archive yet."
        )
    blocks.append(summary)

    def _add_campaign_section(
        title: str,
        entries: list[DropCampaign],
        *,
        date_attr: str,
        verb: str,
    ) -> bool:
        """Append one campaign section and report whether anything was added.

        Returns:
            bool: True when the section had at least one campaign.
        """
        if not entries:
            return False
        lines: list[str] = [f"**{title}**"]
        shown = entries[:max_embed_campaigns]
        for campaign in shown:
            name: str = escape_markdown(campaign.clean_name or campaign.name)
            date: datetime.datetime | None = getattr(campaign, date_attr, None)
            if date is not None:
                lines.append(f"- {name} ({verb} {_discord_timestamp(date, 'R')})")
            else:
                lines.append(f"- {name}")
        hidden: int = len(entries) - len(shown)
        if hidden > 0:
            lines.append(f"- +{hidden} more")
        blocks.append("\n".join(lines))
        return True

    has_sections: bool = False
    has_sections = (
        _add_campaign_section(
            "Active campaigns",
            active_campaigns,
            date_attr="end_at",
            verb="ends",
        )
        or has_sections
    )
    has_sections = (
        _add_campaign_section(
            "Upcoming campaigns",
            upcoming_campaigns,
            date_attr="start_at",
            verb="starts",
        )
        or has_sections
    )
    has_sections = (
        _add_campaign_section(
            "Past campaigns",
            expired_campaigns,
            date_attr="end_at",
            verb="ended",
        )
        or has_sections
    )

    if not has_sections and campaigns:
        names: list[str] = []
        seen_names: set[str] = set()
        for campaign in campaigns:
            name = campaign.clean_name or campaign.name
            key: str = name.casefold()
            if key in seen_names:
                continue
            seen_names.add(key)
            names.append(escape_markdown(name))
        shown_names: list[str] = names[:max_embed_campaigns]
        lines = ["**Campaigns**", *(f"- {name}" for name in shown_names)]
        hidden_names: int = len(names) - len(shown_names)
        if hidden_names > 0:
            lines.append(f"- +{hidden_names} more")
        blocks.append("\n".join(lines))

    return "\n\n".join(blocks)


def _campaign_gallery_items(
    drops: list[dict[str, Any]],
    *,
    exclude_url: str = "",
) -> list[dict[str, str]]:
    """Build reward gallery items for a campaign's Discord embed.

    Args:
        drops: Enhanced drop entries from ``DropCampaign.enhanced_drops_for_detail``.
        exclude_url: Image URL to skip, normally the embed thumbnail.

    Returns:
        list[dict[str, str]]: Deduplicated gallery items.
    """
    items: list[tuple[str, str]] = []
    for entry in drops:
        drop: TimeBasedDrop = entry["drop"]
        requirement: str = _drop_requirement_label(drop)
        for benefit in drop.benefits.all():
            description: str = (
                f"{requirement}: {benefit.name}" if requirement else benefit.name
            )
            items.append((description, benefit.image_best_url))
    return _gallery_items(items, exclude_url=exclude_url)


def _build_seo_context(
    page_title: str = "ttvdrops",
    page_description: str | None = None,
    seo_meta: SeoMeta | None = None,
) -> dict[str, Any]:
    """Build SEO context for template rendering.

    Args:
        page_title: Page title (shown in browser tab, og:title).
        page_description: Page description (meta description, og:description).
            Short values are automatically extended to the minimum length.
        seo_meta: Optional typed SEO metadata with image, schema, breadcrumb,
            pagination, OpenGraph, and date fields.

    Returns:
        Dict with SEO context variables to pass to render().
    """
    context: dict[str, Any] = {
        "page_title": truncate_title(page_title),
        "page_description": _meta_description(page_description),
        "og_type": "website",
        "robots_directive": "index, follow",
        "discord_embed_accent_color": TWITCH_ACCENT_COLOR,
        "discord_embed_buttons": embed_buttons(
            ("Twitch", "https://www.twitch.tv/drops/campaigns"),
            ("Campaigns", "/twitch/campaigns/"),
            ("Games", "/twitch/games/"),
            ("Reward Campaigns", "/twitch/reward-campaigns/"),
        ),
    }
    if seo_meta:
        page_url = seo_meta.get("page_url")
        if page_url:
            context["page_url"] = page_url

        og_type = seo_meta.get("og_type")
        if og_type:
            context["og_type"] = og_type

        robots_directive = seo_meta.get("robots_directive")
        if robots_directive:
            context["robots_directive"] = robots_directive

        page_image = seo_meta.get("page_image")
        if page_image:
            context["page_image"] = build_absolute_uri(page_image)
            page_image_width = seo_meta.get("page_image_width")
            page_image_height = seo_meta.get("page_image_height")
            if page_image_width and page_image_height:
                context["page_image_width"] = page_image_width
                context["page_image_height"] = page_image_height

        schema_data = seo_meta.get("schema_data")
        if schema_data:
            context["schema_data"] = json.dumps(schema_data)

        breadcrumb_schema = seo_meta.get("breadcrumb_schema")
        if breadcrumb_schema:
            context["breadcrumb_schema"] = json.dumps(breadcrumb_schema)

        pagination_info = seo_meta.get("pagination_info")
        if pagination_info:
            context["pagination_info"] = pagination_info

        feed_links = seo_meta.get("feed_links")
        if feed_links:
            context["feed_links"] = feed_links

        published_date = seo_meta.get("published_date")
        if published_date:
            context["published_date"] = published_date

        modified_date = seo_meta.get("modified_date")
        if modified_date:
            context["modified_date"] = modified_date
    return context


def _webpage_schema(
    name: str,
    description: str,
    url: str,
    *,
    image: dict[str, Any] | str | None = None,
) -> dict[str, Any]:
    """Build a minimal WebPage schema for pages without a richer entity type.

    Args:
        name: Page name, usually the page title without the site suffix.
        description: Meta description used for the page.
        url: Absolute canonical URL of the page.
        image: Optional preferred image for the page.

    Returns:
        dict: JSON-LD WebPage schema.
    """
    schema: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "WebPage",
        "name": name,
        "description": description,
        "url": url,
    }
    if image:
        schema["image"] = image
        schema["primaryImageOfPage"] = image
    return schema


def _build_breadcrumb_schema(items: list[dict[str, str | int]]) -> dict[str, Any]:
    """Build a BreadcrumbList schema for structured data.

    Args:
        items: List of dicts with "name" and "url" keys.
               First item should be homepage.

    Returns:
        BreadcrumbList schema dict.
    """
    # TODO(TheLovinator): Replace dict with something more structured, like a dataclass or namedtuple, for better type safety and readability.  # ruff:ignore[missing-todo-link]

    breadcrumb_items: list[dict[str, str | int]] = []
    for position, item in enumerate(items, start=1):
        breadcrumb_items.append({
            "@type": "ListItem",
            "position": position,
            "name": item["name"],
            "item": item["url"],
        })

    return {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": breadcrumb_items,
    }


def _twitch_breadcrumb(
    items: list[tuple[str, str, list[str] | None]],
) -> dict[str, Any]:
    """Build a Twitch breadcrumb from human-readable names and route names.

    Args:
        items: Ordered ``(name, route_name, args)`` tuples. The last item is
            the current page.

    Returns:
        BreadcrumbList schema with absolute URLs.
    """
    return _build_breadcrumb_schema([
        {
            "name": name,
            "url": build_absolute_uri(reverse(route_name, args=args or None)),
        }
        for name, route_name, args in items
    ])


def _build_pagination_info(
    request: HttpRequest,
    page_obj: Page,
    base_url: str,
) -> list[dict[str, str]] | None:
    """Build pagination link info for rel="next"/"prev" tags.

    Args:
        request: HTTP request to build absolute URLs.
        page_obj: Django Page object from paginator.
        base_url: Base URL for pagination (e.g., "/campaigns/?status=active").

    Returns:
        List of dicts with rel and url, or None if no prev/next.
    """
    pagination_links: list[dict[str, str]] = []

    if page_obj.has_previous():
        prev_url: str = f"{base_url}?page={page_obj.previous_page_number()}"
        if "?" in base_url:
            prev_url = f"{base_url}&page={page_obj.previous_page_number()}"
        pagination_links.append({
            "rel": "prev",
            "url": build_absolute_uri(prev_url),
        })

    if page_obj.has_next():
        next_url: str = f"{base_url}?page={page_obj.next_page_number()}"
        if "?" in base_url:
            # Preserve existing query params
            next_url = f"{base_url}&page={page_obj.next_page_number()}"
        pagination_links.append({
            "rel": "next",
            "url": build_absolute_uri(next_url),
        })

    return pagination_links or None


def _feed_link(name: str, title: str, *args: str) -> dict[str, str]:
    """Build a rel="alternate" link for an RSS or Atom feed.

    Args:
        name: Name of the feed URL under the ``core`` namespace.
        title: Human-readable feed title.
        *args: Optional arguments, such as a game Twitch ID.

    Returns:
        dict: Feed link attributes for the SEO context.
    """
    feed_type: str = "application/atom+xml" if "atom" in name else "application/rss+xml"
    return {
        "rel": "alternate",
        "type": feed_type,
        "title": title,
        "href": build_absolute_uri(reverse(f"core:{name}", args=args or None)),
    }


# MARK: /twitch/
def dashboard_view(request: HttpRequest) -> HttpResponse:
    """Render the Twitch landing page.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered Twitch landing page.
    """
    now: datetime.datetime = timezone.now()

    campaign_stats: dict[str, Any] = DropCampaign.objects.aggregate(
        total=Count("pk"),
        active=Count("pk", filter=Q(start_at__lte=now, end_at__gte=now)),
        latest_added=Max("added_at"),
    )
    reward_stats: dict[str, Any] = RewardCampaign.objects.aggregate(
        active=Count("pk", filter=Q(starts_at__lte=now, ends_at__gte=now)),
        latest_added=Max("added_at"),
    )

    latest_campaign_added_at: datetime.datetime | None = max(
        (
            added_at
            for added_at in (
                campaign_stats["latest_added"],
                reward_stats["latest_added"],
            )
            if added_at is not None
        ),
        default=None,
    )

    # Show campaigns that are ending soonest first, so the landing page stays
    # useful for visitors looking for drops they can still earn.
    featured_campaigns: list[DropCampaign] = list(
        DropCampaign.active_for_dashboard(now).order_by("end_at")[:6],
    )
    featured_reward_campaigns: list[RewardCampaign] = list(
        RewardCampaign.active_for_dashboard(now).order_by("ends_at")[:3],
    )

    rare_badges: list[ChatBadge] = []
    for badge in ChatBadge.objects.select_related("badge_set").exclude(
        availability_rarity={},
    ):
        rarity = badge.availability_rarity
        if isinstance(rarity, dict) and rarity:
            rare_badges.append(badge)
    rare_badges.sort(
        key=lambda badge: (
            badge.availability_rarity.get("rank") is None,
            badge.availability_rarity.get("rank") or 0,
        ),
    )
    rare_badges = rare_badges[:6]

    counts: dict[str, int] = {
        "active_campaigns": campaign_stats["active"],
        "total_campaigns": campaign_stats["total"],
        "active_reward_campaigns": reward_stats["active"],
        "games": Game.objects.count(),
        "channels": Channel.objects.count(),
        "organizations": Organization.objects.count(),
        "badges": ChatBadge.objects.count(),
    }

    description: str = (
        "Track active Twitch drop campaigns, open reward campaigns, games, "
        "channels, and organizations. Browse the archive, subscribe via RSS, "
        "or use the free JSON API."
    )
    page_url: str = build_absolute_uri(reverse("twitch:dashboard"))
    dashboard_image: str = ""
    for campaign in featured_campaigns:
        dashboard_image = campaign.listing_image_url
        if dashboard_image:
            break
    if not dashboard_image:
        for reward_campaign in featured_reward_campaigns:
            dashboard_image = reward_campaign.image_best_url
            if dashboard_image:
                break
    dashboard_image_object: dict[str, Any] | None = (
        build_image_object(dashboard_image, "Twitch", "https://www.twitch.tv/")
        if dashboard_image
        else None
    )
    seo_context: dict[str, Any] = _build_seo_context(
        page_title="Twitch Drops, Campaigns & Rewards",
        page_description=description,
        seo_meta={
            "page_url": page_url,
            "page_image": build_absolute_uri(dashboard_image)
            if dashboard_image
            else None,
            "schema_data": _webpage_schema(
                "Twitch Drops, Campaigns & Rewards",
                description,
                page_url,
                image=dashboard_image_object,
            ),
            "breadcrumb_schema": _twitch_breadcrumb([
                ("Home", "core:dashboard", None),
                ("Twitch", "twitch:dashboard", None),
            ]),
        },
    )

    context: dict[str, Any] = {
        "now": now,
        "counts": counts,
        "featured_campaigns": featured_campaigns,
        "featured_reward_campaigns": featured_reward_campaigns,
        "rare_badges": rare_badges,
        "latest_campaign_added_at": latest_campaign_added_at,
        "selected_tab": _selected_tab(
            request,
            default="campaigns",
            allowed=frozenset({"campaigns", "rewards", "explore", "feeds"}),
        ),
        **seo_context,
    }
    return render(request, "twitch/dashboard.html", context)


def emote_gallery_view(request: HttpRequest) -> HttpResponse:
    """View to display all emote images.

    Emotes are associated with DropBenefits of type "EMOTE".

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered emote gallery page.
    """
    emotes: list[dict[str, str | DropCampaign]] = DropBenefit.emotes_for_gallery()

    description: str = (
        "Browse Twitch emotes earned as drop rewards in our archive. See which "
        "campaigns granted each emote, follow new rewards via RSS, or query "
        "the JSON API."
    )
    seo_context: dict[str, Any] = _build_seo_context(
        page_title="Twitch Emotes - Drop Rewards Archive",
        page_description=description,
        seo_meta={
            "page_url": build_absolute_uri(reverse("twitch:emote_gallery")),
            "schema_data": _webpage_schema(
                "Twitch Emotes",
                description,
                build_absolute_uri(reverse("twitch:emote_gallery")),
            ),
            "breadcrumb_schema": _twitch_breadcrumb([
                ("Home", "core:dashboard", None),
                ("Twitch", "twitch:dashboard", None),
                ("Emotes", "twitch:emote_gallery", None),
            ]),
        },
    )
    context: dict[str, Any] = {"emotes": emotes, **seo_context}
    return render(request, "twitch/emote_gallery.html", context)


# MARK: /organizations/
def org_list_view(request: HttpRequest) -> HttpResponse:
    """Function-based view for organization list.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered organization list page.
    """
    orgs: QuerySet[Organization] = Organization.for_list_view()
    description: str = (
        "Browse the Twitch organizations behind drop campaigns in our archive. "
        "Follow new publishers via RSS feeds or query games and rewards with "
        "the JSON API."
    )

    # CollectionPage schema for organizations list
    collection_schema: dict[str, str] = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": "Twitch Organizations",
        "description": description,
        "url": build_absolute_uri(reverse("twitch:org_list")),
    }

    seo_context: dict[str, Any] = _build_seo_context(
        page_title="Twitch Organizations - Drop Campaign Archive",
        page_description=description,
        seo_meta={
            "page_url": build_absolute_uri(reverse("twitch:org_list")),
            "schema_data": collection_schema,
            "breadcrumb_schema": _twitch_breadcrumb([
                ("Home", "core:dashboard", None),
                ("Twitch", "twitch:dashboard", None),
                ("Organizations", "twitch:org_list", None),
            ]),
        },
    )
    context: dict[str, Any] = {"orgs": orgs, **seo_context}

    return render(request, "twitch/org_list.html", context)


# MARK: /organizations/<twitch_id>/
def organization_detail_view(request: HttpRequest, twitch_id: str) -> HttpResponse:  # ruff:ignore[too-many-locals]
    """Function-based view for organization detail.

    Args:
        request: The HTTP request.
        twitch_id: The Twitch ID of the organization.

    Returns:
        HttpResponse: The rendered organization detail page.

    """
    organization: Organization = get_object_or_404(
        Organization.for_detail_view(),
        twitch_id=twitch_id,
    )

    games: list[Game] = list(getattr(organization, "games_for_detail", []))

    org_name: str = organization.name or organization.twitch_id
    games_count: int = len(games)
    now: datetime.datetime = timezone.now()
    campaigns: QuerySet[DropCampaign] = DropCampaign.objects.filter(
        game__owners=organization,
    )
    active_campaigns = campaigns.filter(start_at__lte=now, end_at__gte=now)
    campaign_stats: dict[str, Any] = campaigns.aggregate(
        first_campaign=Min("start_at", filter=Q(start_at__lte=now)),
        last_campaign=Max("start_at", filter=Q(start_at__lte=now)),
        active_campaigns=Count("pk", filter=Q(start_at__lte=now, end_at__gte=now)),
        upcoming_campaigns=Count("pk", filter=Q(start_at__gt=now)),
        expired_campaigns=Count("pk", filter=Q(end_at__lt=now)),
    )
    active_campaigns_pagination = paginate(
        request,
        list(
            active_campaigns
            .select_related("game")
            .only(
                "twitch_id",
                "name",
                "end_at",
                "game__twitch_id",
                "game__display_name",
                "game__name",
                "game__slug",
            )
            .order_by("end_at", "twitch_id"),
        ),
        param="active_page",
        per_page=12,
    )
    total_campaigns: int = sum(getattr(g, "campaign_count", 0) or 0 for g in games)
    active_count: int = campaign_stats["active_campaigns"]
    org_description: str = f"{org_name} Twitch Drops"
    if games:
        featured_games: str = " and ".join(game.get_game_name for game in games[:2])
        org_description += (
            f"{' for ' if games_count <= 2 else ', including '}{featured_games}"
        )
    org_description += "."
    if active_count:
        org_description += (
            f" {active_count} active campaign{'s' if active_count != 1 else ''}."
        )
    if total_campaigns:
        org_description += (
            f" Browse {total_campaigns} tracked campaign{'s' if total_campaigns != 1 else ''}"
            " and their rewards."
        )

    url: str = build_absolute_uri(
        reverse("twitch:organization_detail", args=[organization.twitch_id]),
    )
    organization_node: dict[str, Any] = {
        "@type": "Organization",
        "name": org_name,
        "url": url,
        "description": org_description,
    }
    webpage_node: dict[str, Any] = {
        "@type": "WebPage",
        "url": url,
        "datePublished": organization.added_at.isoformat(),
        "dateModified": organization.updated_at.isoformat(),
    }
    org_schema: dict[str, Any] = {
        "@context": "https://schema.org",
        "@graph": [
            organization_node,
            webpage_node,
        ],
    }

    # Breadcrumb schema
    breadcrumb_schema: dict[str, Any] = _twitch_breadcrumb([
        ("Home", "core:dashboard", None),
        ("Twitch", "twitch:dashboard", None),
        ("Organizations", "twitch:org_list", None),
        (
            org_name,
            "twitch:organization_detail",
            [organization.twitch_id],
        ),
    ])

    gallery_items: list[dict[str, str]] = []
    org_benefits: QuerySet[DropBenefit, DropBenefit] = (
        DropBenefit
        .with_facepunch_video()
        .filter(drops__campaign__game__owners=organization)
        .distinct()
        .only(
            "twitch_id",
            "name",
            "image_asset_url",
            "image_file",
            "image_width",
            "image_height",
        )
    )
    for benefit in org_benefits:
        benefit_image: str = benefit.image_best_url or benefit.image_asset_url
        if not benefit_image and not benefit.facepunch_video:
            continue
        gallery_items.append({
            "image_url": benefit_image,
            "video": benefit.facepunch_video or "",
            "title": benefit.name,
            "kind": "Benefit",
            "url": reverse(
                "twitch:benefit_detail",
                args=[benefit.twitch_id],
            ),
        })
    gallery_items.sort(key=lambda item: item["title"].casefold())
    games_pagination = paginate(
        request,
        games,
        param="games_page",
        per_page=48,
    )
    gallery_items_pagination = paginate(
        request,
        gallery_items,
        param="benefits_page",
        per_page=48,
    )
    canonical_url: str = build_canonical_url(
        url,
        {
            "games_page": games_pagination.page.number,
            "benefits_page": gallery_items_pagination.page.number,
            "active_page": active_campaigns_pagination.page.number,
        },
    )
    webpage_node["url"] = canonical_url
    seo_context: dict[str, Any] = _build_seo_context(
        page_title=f"{org_name} - Twitch Drops and Games",
        page_description=org_description,
        seo_meta={
            "page_url": canonical_url,
            "schema_data": org_schema,
            "breadcrumb_schema": breadcrumb_schema,
            "published_date": organization.added_at.isoformat(),
            "modified_date": organization.updated_at.isoformat(),
        },
    )
    seo_context["discord_embed_gallery"] = _gallery_items(
        ((org_game.display_name, org_game.box_art_best_url) for org_game in games),
    )

    technical_details: dict[str, Any] = {
        "twitch_id": organization.twitch_id,
        "name": organization.name,
        "added_at": (
            organization.added_at.isoformat() if organization.added_at else None
        ),
        "updated_at": (
            organization.updated_at.isoformat() if organization.updated_at else None
        ),
        "games": [
            {
                "twitch_id": game.twitch_id,
                "slug": game.slug,
                "name": game.name,
                "display_name": game.display_name,
                "box_art": game.box_art,
                "box_art_best_url": game.box_art_best_url,
                "campaign_count": getattr(game, "campaign_count", 0),
            }
            for game in games
        ],
        "campaign_stats": {
            key: value.isoformat() if hasattr(value, "isoformat") else value
            for key, value in campaign_stats.items()
        },
    }

    context: dict[str, Any] = {
        "organization": organization,
        "org_name": org_name,
        "games": games,
        "games_count": games_count,
        "total_campaigns": total_campaigns,
        "campaign_stats": campaign_stats,
        "active_campaigns_pagination": active_campaigns_pagination,
        "gallery_items": gallery_items,
        "games_pagination": games_pagination,
        "gallery_items_pagination": gallery_items_pagination,
        "selected_tab": _selected_tab(
            request,
            default="campaign",
            allowed=frozenset({"campaign", "benefits", "history", "json"}),
        ),
        "technical_details_json": json.dumps(
            technical_details,
            indent=2,
            ensure_ascii=False,
        ),
        **seo_context,
    }

    return render(request, "twitch/organization_detail.html", context)


# MARK: /campaigns/
def drop_campaign_list_view(request: HttpRequest) -> HttpResponse:  # ruff:ignore[too-many-locals, too-many-statements]
    """Function-based view for drop campaigns list.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered campaign list page.
    """
    game_filter: str | None = request.GET.get("game")
    status_filter: str | None = request.GET.get("status")
    search_query: str = request.GET.get("q", "").strip()
    per_page: int = 100
    now: datetime.datetime = timezone.now()

    queryset: QuerySet[DropCampaign] = DropCampaign.for_campaign_list(
        now,
        game_twitch_id=game_filter,
        status=status_filter,
    )
    if search_query:
        queryset = queryset.filter(
            Q(name__icontains=search_query)
            | Q(game__display_name__icontains=search_query)
            | Q(game__name__icontains=search_query)
            | Q(game__owners__name__icontains=search_query),
        ).distinct()
    if status_filter == "ios":
        queryset = queryset.filter(
            time_based_drops__benefits__is_ios_available=True,
        ).distinct()

    paginator: Paginator[DropCampaign] = Paginator(queryset, per_page)
    page: str | Literal[1] = request.GET.get("page") or 1
    try:
        campaigns: Page[DropCampaign] = paginator.page(page)
    except PageNotAnInteger:
        campaigns = paginator.page(1)
    except EmptyPage:
        campaigns = paginator.page(paginator.num_pages)

    status_descriptions: dict[str, str] = {
        "active": (
            "Browse active Twitch drops in our archive with rewards, watch "
            "requirements, and channels. Follow new campaigns via RSS feeds or "
            "query the free JSON API."
        ),
        "upcoming": (
            "See upcoming Twitch drop campaigns, start dates, rewards, and watch "
            "requirements. Track updates via RSS feeds or query our archive "
            "through the free JSON API."
        ),
        "expired": (
            "Explore expired Twitch drop campaigns in our archive with past "
            "rewards and requirements. Subscribe to RSS feeds or query historical "
            "drops via the JSON API."
        ),
    }
    title = "Twitch Drop Campaigns - Active, Upcoming and Archive"
    description = (
        "Browse active, upcoming, and past Twitch drop campaigns in our "
        "archive. Check rewards and watch requirements, subscribe via RSS, or "
        "use the JSON API."
    )
    if status_filter:
        title += f" ({status_filter.capitalize()})"
        description = status_descriptions.get(status_filter, description)
    if game_filter:
        try:
            game_name: str = (
                Game.objects
                .only("display_name")
                .values_list("display_name", flat=True)
                .get(twitch_id=game_filter)
            )
            title += f" - {game_name}"
        except Game.DoesNotExist:
            pass

    # Build base URL for pagination
    base_url = "/twitch/campaigns/"
    query_params: dict[str, str] = {
        key: value
        for key, value in (
            ("q", search_query),
            ("status", status_filter),
            ("game", game_filter),
        )
        if value
    }
    if query_params:
        base_url += "?" + urlencode(query_params)

    pagination_info: list[dict[str, str]] | None = _build_pagination_info(
        request,
        campaigns,
        base_url,
    )
    canonical_url: str = build_canonical_url(base_url, {"page": campaigns.number})

    campaigns_by_game: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for campaign in campaigns:
        game: Game = campaign.game
        game_id: str = game.twitch_id
        if game_id not in campaigns_by_game:
            campaigns_by_game[game_id] = {
                "name": game.display_name,
                "box_art": game.box_art_best_url,
                "url": reverse("twitch:game_detail", args=[game_id]),
                "owners": list(game.owners.all()),
                "campaigns": [],
            }

        seen_benefits: set[str] = set()
        benefits_list: list[dict[str, Any]] = []
        drops: list[TimeBasedDrop] = sorted(
            campaign.time_based_drops.all(),
            key=lambda drop: drop.required_minutes_watched or 0,
        )
        min_watch: int = 0
        max_watch: int = 0
        for drop in drops:
            if drop.required_minutes_watched is not None:
                if min_watch == 0 or drop.required_minutes_watched < min_watch:
                    min_watch = drop.required_minutes_watched
                max_watch = max(max_watch, drop.required_minutes_watched)
            for benefit in drop.benefits.all():
                if benefit.twitch_id not in seen_benefits:
                    seen_benefits.add(benefit.twitch_id)
                    benefits_list.append({
                        "benefit": benefit,
                        "url": reverse(
                            "twitch:benefit_detail",
                            args=[benefit.twitch_id],
                        ),
                        "watch_minutes": drop.required_minutes_watched,
                    })

        watch_range: str = ""
        if min_watch and max_watch:
            watch_range = format_minutes_range(min_watch, max_watch)

        campaign_url: str = reverse(
            "twitch:campaign_detail",
            args=[campaign.twitch_id],
        )
        campaigns_by_game[game_id]["campaigns"].append({
            "campaign": campaign,
            "url": campaign_url,
            "channels_url": f"{campaign_url}#allowed-channels",
            "allowed_channels": getattr(campaign, "channels_ordered", []),
            "benefits": benefits_list,
            "watch_range": watch_range,
        })

    campaign_page_image: str = ""
    for game_data in campaigns_by_game.values():
        campaign_page_image = game_data.get("box_art", "")
        if campaign_page_image:
            break
    if not campaign_page_image:
        for game_data in campaigns_by_game.values():
            for campaign_data in game_data["campaigns"]:
                for benefit_data in campaign_data["benefits"]:
                    campaign_page_image = benefit_data["benefit"].image_best_url or ""
                    if campaign_page_image:
                        break
                if campaign_page_image:
                    break
            if campaign_page_image:
                break
    campaign_image_object: dict[str, Any] | None = (
        build_image_object(
            campaign_page_image,
            "Twitch",
            "https://www.twitch.tv/",
        )
        if campaign_page_image
        else None
    )
    collection_schema: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": title,
        "description": description,
        "url": build_absolute_uri(canonical_url),
    }
    if campaign_image_object:
        collection_schema["image"] = campaign_image_object
        collection_schema["primaryImageOfPage"] = campaign_image_object
    seo_context: dict[str, Any] = _build_seo_context(
        page_title=title,
        page_description=description,
        seo_meta={
            "page_url": build_absolute_uri(canonical_url),
            "page_image": build_absolute_uri(campaign_page_image)
            if campaign_page_image
            else None,
            "pagination_info": pagination_info,
            "schema_data": collection_schema,
            "breadcrumb_schema": _twitch_breadcrumb([
                ("Home", "core:dashboard", None),
                ("Twitch", "twitch:dashboard", None),
                ("Campaigns", "twitch:campaign_list", None),
            ]),
        },
    )

    context: dict[str, Any] = {
        "campaigns": campaigns,
        "campaigns_by_game": campaigns_by_game,
        "page_obj": campaigns,
        "is_paginated": campaigns.has_other_pages(),
        "games": Game.objects.all().order_by("display_name"),
        "status_options": ["active", "upcoming", "expired"],
        "now": now,
        "selected_game": game_filter or "",
        "selected_per_page": per_page,
        "selected_query": search_query,
        "selected_status": status_filter or "",
        **seo_context,
    }
    return render(request, "twitch/campaign_list.html", context)


# MARK: /campaigns/<twitch_id>/
def drop_campaign_detail_view(request: HttpRequest, twitch_id: str) -> HttpResponse:  # ruff:ignore[too-many-locals, too-many-statements]
    """Function-based view for a drop campaign detail.

    Args:
        request: The HTTP request.
        twitch_id: The Twitch ID of the campaign.

    Returns:
        HttpResponse: The rendered campaign detail page.

    Raises:
        Http404: If the campaign is not found.
    """
    try:
        campaign: DropCampaign = DropCampaign.for_detail_view(twitch_id)
    except DropCampaign.DoesNotExist as exc:
        msg = "No campaign found matching the query"
        raise Http404(msg) from exc

    now: datetime.datetime = timezone.now()
    owners: list[Organization] = list(getattr(campaign.game, "owners_for_detail", []))
    campaign_name: str = campaign.name or campaign.clean_name or campaign.twitch_id
    game_name: str = (
        campaign.game.display_name or campaign.game.name or campaign.game.twitch_id
    )
    enhanced_drops: list[dict[str, Any]] = campaign.enhanced_drops_for_detail(now)
    benefit_display_names: dict[int | str, str] = _annotate_drop_benefits(
        enhanced_drops,
        campaign_name,
    )
    gallery_items: list[dict[str, str]] = []
    seen_benefit_ids: set[int | str] = set()
    for drop in campaign.time_based_drops.all():  # pyright: ignore[reportAttributeAccessIssue]
        for benefit in drop.benefits.all():  # pyright: ignore[reportAttributeAccessIssue]
            benefit_key: int | str = benefit.pk or benefit.twitch_id
            if benefit_key in seen_benefit_ids:
                continue
            seen_benefit_ids.add(benefit_key)
            benefit_image: str = benefit.image_best_url or benefit.image_asset_url
            if not benefit_image and not benefit.facepunch_video:
                continue
            display_name: str = benefit_display_names.get(
                benefit_key,
                benefit.name,
            )
            gallery_items.append({
                "image_url": benefit_image,
                "video": benefit.facepunch_video or "",
                "title": display_name,
                "alt_text": (
                    f"{display_name} Twitch drop reward for {campaign.clean_name}"
                ),
                "kind": "Benefit",
                "url": reverse(
                    "twitch:benefit_detail",
                    args=[benefit.twitch_id],
                ),
            })
    gallery_items.sort(key=lambda item: item["title"].casefold())
    if campaign.start_at and campaign.end_at:
        if campaign.start_at <= now <= campaign.end_at:
            campaign_status: str = "active"
        elif campaign.start_at > now:
            campaign_status = "upcoming"
        else:
            campaign_status = "expired"
    else:
        campaign_status = "unknown"

    game_campaign_count: int = DropCampaign.objects.filter(game=campaign.game).count()
    game_active_campaign_count: int = DropCampaign.objects.filter(
        game=campaign.game,
        start_at__lte=now,
        end_at__gte=now,
    ).count()
    campaign_progress_percent: int = 0
    if campaign.start_at and campaign.end_at and campaign.end_at > campaign.start_at:
        if now >= campaign.end_at:
            campaign_progress_percent = 100
        elif now > campaign.start_at:
            elapsed: float = (now - campaign.start_at).total_seconds()
            total: float = (campaign.end_at - campaign.start_at).total_seconds()
            campaign_progress_percent = round(elapsed / total * 100)

    def _iso(value: datetime.datetime | None) -> str | None:
        """Return an ISO timestamp for JSON output."""
        return value.isoformat() if value else None

    technical_details: dict[str, Any] = {
        "twitch_id": campaign.twitch_id,
        "name": campaign.name,
        "clean_name": campaign.clean_name,
        "description": campaign.description,
        "details_url": campaign.details_url,
        "account_link_url": campaign.account_link_url,
        "image_url": campaign.image_url,
        "image_best_url": campaign.image_best_url,
        "image_file": campaign.image_file.name if campaign.image_file else None,
        "image_width": campaign.image_width,
        "image_height": campaign.image_height,
        "image_size_bytes": campaign.image_size_bytes,
        "image_mime_type": campaign.image_mime_type,
        "start_at": _iso(campaign.start_at),
        "end_at": _iso(campaign.end_at),
        "changed_at": _iso(campaign.changed_at),
        "first_seen_at": _iso(campaign.first_seen_at),
        "version": campaign.version,
        "web_url": campaign.web_url,
        "allow_is_enabled": campaign.allow_is_enabled,
        "operation_names": campaign.operation_names,
        "added_at": _iso(campaign.added_at),
        "updated_at": _iso(campaign.updated_at),
        "data_source": campaign.data_source,
        "is_fully_imported": campaign.is_fully_imported,
        "last_seen_at": _iso(campaign.last_seen_at),
        "api_status": campaign.api_status,
        "is_account_connected": campaign.is_account_connected,
        "event_based_drops": campaign.event_based_drops,
        "owner": (
            {
                "twitch_id": campaign.owner.twitch_id,
                "name": campaign.owner.name,
            }
            if campaign.owner
            else None
        ),
        "game": {
            "twitch_id": campaign.game.twitch_id,
            "slug": campaign.game.slug,
            "name": campaign.game.name,
            "display_name": campaign.game.display_name,
            "box_art": campaign.game.box_art,
            "box_art_best_url": campaign.game.box_art_best_url,
            "box_art_width": campaign.game.box_art_width,
            "box_art_height": campaign.game.box_art_height,
            "added_at": _iso(campaign.game.added_at),
            "updated_at": _iso(campaign.game.updated_at),
        },
        "allowed_channels": [
            {
                "twitch_id": channel.twitch_id,
                "name": channel.name,
                "display_names": channel.names,
            }
            for channel in getattr(campaign, "channels_ordered", [])
        ],
        "drops": [
            {
                "twitch_id": drop.twitch_id,
                "name": drop.name,
                "required_minutes_watched": drop.required_minutes_watched,
                "required_subs": drop.required_subs,
                "event_triggered": drop.event_triggered,
                "requires_drop_ids": drop.requires_drop_ids,
                "start_at": _iso(drop.start_at),
                "end_at": _iso(drop.end_at),
                "benefits": [
                    {
                        "twitch_id": benefit.twitch_id,
                        "name": benefit.name,
                        "kind": benefit.kind,
                        "distribution_type": benefit.distribution_type,
                        "created_at": _iso(benefit.created_at),
                        "entitlement_limit": benefit.entitlement_limit,
                        "is_ios_available": benefit.is_ios_available,
                        "image_best_url": benefit.image_best_url,
                    }
                    for benefit in drop.benefits.all()
                ],
            }
            for drop in campaign.time_based_drops.all()
        ],
    }

    allowed_channels: list[Channel] = list(
        getattr(campaign, "channels_ordered", []),
    )
    allowed_channels_pagination = paginate(
        request,
        allowed_channels,
        param="channels_page",
        per_page=100,
    )
    watch_url: str = (
        campaign.game.twitch_directory_url if not campaign.allow_is_enabled else ""
    )
    campaign_path: str = reverse("twitch:campaign_detail", args=[campaign.twitch_id])
    also_on_links: list[dict[str, str]] = list(campaign.external_site_links)
    if campaign.web_url:
        also_on_links.append({
            "name": _external_source_name(campaign.web_url),
            "url": campaign.web_url,
        })
    also_on_links = _dedupe_external_links(also_on_links)
    previous_campaign, next_campaign = _adjacent_campaigns(campaign)
    time_left_badge, time_left_badge_class = campaign_time_left_badge(
        campaign.start_at,
        campaign.end_at,
        now,
    )
    campaign_clean_name: str = campaign.clean_name or campaign_name
    context: dict[str, Any] = {
        "campaign": campaign,
        "now": now,
        "drops": enhanced_drops,
        "gallery_items": gallery_items,
        "owners": owners,
        "previous_campaign": previous_campaign,
        "next_campaign": next_campaign,
        "connect_url": campaign.account_link_url or "",
        "watch_url": watch_url,
        "campaign_clean_name": campaign_clean_name,
        "allowed_channels": allowed_channels,
        "allowed_channels_pagination": allowed_channels_pagination,
        "campaign_status": campaign_status,
        "game_campaign_count": game_campaign_count,
        "game_active_campaign_count": game_active_campaign_count,
        "campaign_progress_percent": campaign_progress_percent,
        "time_left_badge": time_left_badge,
        "time_left_badge_class": time_left_badge_class,
        "also_on_links": also_on_links,
        "selected_tab": _selected_tab(
            request,
            default="campaign",
            allowed=frozenset({"campaign", "benefits", "history", "json"}),
        ),
        "technical_details_json": json.dumps(
            technical_details,
            indent=2,
            ensure_ascii=False,
        ),
    }

    campaign_description: str = _campaign_meta_description(
        campaign,
        enhanced_drops,
        game_name,
        campaign_clean_name,
    )
    campaign_embed_description: str = _campaign_embed_description(
        campaign,
        enhanced_drops,
        list(getattr(campaign, "channels_ordered", [])),
    )
    single_reward: DropBenefit | None = campaign.single_reward_benefit
    single_reward_image: str = single_reward.image_best_url if single_reward else ""
    campaign_image: str | None = single_reward_image or campaign.image_best_url
    campaign_image_width: int | None = None
    campaign_image_height: int | None = None
    if single_reward_image and single_reward and single_reward.image_file:
        campaign_image_width = single_reward.image_width
        campaign_image_height = single_reward.image_height
    elif not single_reward_image and campaign.image_file:
        campaign_image_width = campaign.image_width
        campaign_image_height = campaign.image_height

    url: str = build_absolute_uri(campaign_path)
    canonical_url: str = build_canonical_url(
        url,
        {"channels_page": allowed_channels_pagination.page.number},
    )

    # TODO(TheLovinator): If the campaign has specific allowed channels, we could list those as potential locations instead of just linking to Twitch homepage.  # ruff:ignore[missing-todo-link]
    campaign_event: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "Event",
        "name": campaign_name,
        "description": campaign_description,
        "url": url,
        "eventStatus": "https://schema.org/EventScheduled",
        "eventAttendanceMode": "https://schema.org/OnlineEventAttendanceMode",
        "location": {
            "@type": "VirtualLocation",
            "url": watch_url or "https://www.twitch.tv/",
        },
    }
    if campaign.start_at:
        campaign_event["startDate"] = campaign.start_at.isoformat()
    if campaign.end_at:
        campaign_event["endDate"] = campaign.end_at.isoformat()
    campaign_owner: Organization | None = _pick_owner(owners) if owners else None
    campaign_owner_name: str = (
        (campaign_owner.name or campaign_owner.twitch_id)
        if campaign_owner
        else "Twitch"
    )
    campaign_owner_url: str = (
        build_absolute_uri(
            reverse("twitch:organization_detail", args=[campaign_owner.twitch_id]),
        )
        if campaign_owner
        else "https://www.twitch.tv/"
    )
    if campaign_image:
        campaign_event["image"] = _build_image_object(
            request,
            campaign_image,
            campaign_owner_name,
            campaign_owner_url,
            copyright_notice=campaign_owner_name,
        )
    if campaign_owner:
        campaign_event["organizer"] = {
            "@type": "Organization",
            "name": campaign_owner_name,
        }
    webpage_node: dict[str, Any] = {
        "@type": "WebPage",
        "url": canonical_url,
        "datePublished": campaign.added_at.isoformat(),
        "dateModified": campaign.updated_at.isoformat(),
    }
    if "image" in campaign_event:
        webpage_node["primaryImageOfPage"] = campaign_event["image"]
    campaign_event["mainEntityOfPage"] = webpage_node
    campaign_schema: dict[str, Any] = campaign_event

    # Breadcrumb schema for navigation
    # TODO(TheLovinator): We should have a game.get_display_name() method that encapsulates the logic of choosing between display_name, name, and twitch_id.  # ruff:ignore[missing-todo-link]
    breadcrumb_schema: dict[str, Any] = _twitch_breadcrumb([
        ("Home", "core:dashboard", None),
        ("Twitch", "twitch:dashboard", None),
        ("Campaigns", "twitch:campaign_list", None),
        (game_name, "twitch:game_detail", [campaign.game.twitch_id]),
        (campaign_name, "twitch:campaign_detail", [campaign.twitch_id]),
    ])
    seo_context: dict[str, Any] = _build_seo_context(
        page_title=f"{game_name} Twitch Drops: {campaign_clean_name}",
        page_description=campaign_description,
        seo_meta={
            "page_url": canonical_url,
            "page_image": campaign_image,
            "page_image_width": campaign_image_width,
            "page_image_height": campaign_image_height,
            "schema_data": campaign_schema,
            "breadcrumb_schema": breadcrumb_schema,
            "published_date": campaign.added_at.isoformat()
            if campaign.added_at
            else None,
            "modified_date": campaign.updated_at.isoformat()
            if campaign.updated_at
            else None,
        },
    )
    seo_context["discord_embed_buttons"] = embed_buttons(
        ("Details", campaign.details_url),
        ("Connect", campaign.account_link_url),
        ("Twitch streams", watch_url),
        (
            "Allowed channels",
            f"{campaign_path}#allowed-channels"
            if campaign.allow_is_enabled and allowed_channels
            else "",
        ),
        (
            f"All {game_name} campaigns",
            reverse("twitch:game_detail", args=[campaign.game.twitch_id])
            if campaign.game
            else "",
        ),
    )
    if campaign_embed_description:
        seo_context["discord_embed_description"] = campaign_embed_description
        seo_context["discord_embed_description_is_markdown"] = True
    seo_context["discord_embed_gallery"] = _campaign_gallery_items(
        enhanced_drops,
        exclude_url=campaign_image or "",
    )
    context.update(seo_context)

    context["facepunch_snapshots"] = recent_captures(
        campaign.facepunch_snapshots,
        (
            benefit
            for drop in campaign.time_based_drops.all()
            for benefit in drop.benefits.all()
        ),
    )
    context["overwatch_snapshots"] = recent_overwatch_captures(
        campaign.overwatch_snapshots,
    )
    context["publisher_snapshots"] = campaign.publisher_snapshots.only(
        "title",
        "captured_at",
        "locale",
    )[:3]
    return render(request, "twitch/campaign_detail.html", context)


# MARK: /games/
class GamesGridView(ListView):
    """List view for games grouped by organization."""

    model = Game
    template_name = "twitch/games_grid.html"
    context_object_name = "games"

    def get_queryset(self) -> QuerySet[Game]:
        """Get queryset of all games, annotated with campaign counts.

        Returns:
            QuerySet: Annotated games queryset.
        """
        return Game.with_campaign_counts(
            timezone.now(),
            with_campaigns_only=True,
        )

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        """Add additional context data.

        Games are grouped by their owning organization.

        Args:
            **kwargs: Additional arguments.

        Returns:
            dict: Context data with games grouped by organization.
        """
        context: dict[str, Any] = super().get_context_data(**kwargs)
        games: QuerySet[Game] = context["games"]
        context["games_by_org"] = Game.grouped_by_owner_for_grid(
            games,
        )

        description: str = (
            "Explore Twitch games with drops in our archive, including active and "
            "expired campaigns. Follow new games via RSS feeds or browse all data "
            "with the JSON API."
        )

        # CollectionPage schema for games list
        collection_schema: dict[str, str] = {
            "@context": "https://schema.org",
            "@type": "CollectionPage",
            "name": "Twitch Games",
            "description": description,
            "url": build_absolute_uri(self.request.path),
        }
        breadcrumb_schema: dict[str, Any] = _build_breadcrumb_schema([
            {
                "name": "Home",
                "url": build_absolute_uri(reverse("core:dashboard")),
            },
            {
                "name": "Twitch",
                "url": build_absolute_uri(reverse("twitch:dashboard")),
            },
            {"name": "Games", "url": build_absolute_uri(self.request.path)},
        ])

        seo_context: dict[str, Any] = _build_seo_context(
            page_title="Twitch Games with Drops - Rewards Archive",
            page_description=description,
            seo_meta={
                "page_url": build_absolute_uri(self.request.path),
                "schema_data": collection_schema,
                "breadcrumb_schema": breadcrumb_schema,
            },
        )
        context.update(seo_context)

        return context


# MARK: /games/<twitch_id>/
class GameDetailView(DetailView):
    """Detail view for a game."""

    model = Game
    template_name = "twitch/game_detail.html"
    context_object_name = "game"
    slug_field = "twitch_id"
    slug_url_kwarg = "twitch_id"

    def get_queryset(self) -> QuerySet[Game]:
        """Return game queryset optimized for the game detail page."""
        return Game.for_detail_view()

    def get_context_data(self, **kwargs) -> dict[str, Any]:  # ruff:ignore[too-many-locals, too-many-statements]
        """Add additional context data.

        Args:
            **kwargs: Additional arguments.

        Returns:
            dict: Context data with active, upcoming, and expired
                campaigns. Expired campaigns are filtered based on
                either end date or status.
        """
        context: dict[str, Any] = super().get_context_data(**kwargs)
        game: Game = self.object  # pyright: ignore[reportAssignmentType]

        now: datetime.datetime = timezone.now()
        campaigns_list: list[DropCampaign] = list(DropCampaign.for_game_detail(game))
        active_campaigns, upcoming_campaigns, expired_campaigns = (
            DropCampaign.split_for_channel_detail(campaigns_list, now)
        )

        # Fetch reward campaigns for this game
        all_reward_campaigns: list[RewardCampaign] = list(
            RewardCampaign
            .for_game(game)
            .select_related("game")
            .prefetch_related("rewards")
            .order_by("-starts_at"),
        )
        active_rewards: list[RewardCampaign] = []
        upcoming_rewards: list[RewardCampaign] = []
        expired_rewards: list[RewardCampaign] = []
        for rc in all_reward_campaigns:
            if rc.starts_at is None or rc.ends_at is None:
                continue
            if rc.starts_at <= now <= rc.ends_at:
                active_rewards.append(rc)
            elif rc.starts_at > now:
                upcoming_rewards.append(rc)
            elif rc.ends_at < now:
                expired_rewards.append(rc)

        owners: list[Organization] = list(getattr(game, "owners_for_detail", []))

        gallery_items: list[dict[str, str]] = []
        seen_gallery_keys: set[tuple[str, str]] = set()

        def _add_gallery_item(
            image_url: str,
            title: str,
            kind: str,
            url: str,
            video: str = "",
        ) -> None:
            if not image_url and not video:
                return
            key = (image_url, url)
            if key in seen_gallery_keys:
                return
            seen_gallery_keys.add(key)
            gallery_items.append({
                "image_url": image_url,
                "video": video,
                "title": title,
                "kind": kind,
                "url": url,
            })

        seen_benefit_ids: set[int] = set()
        for campaign in campaigns_list:
            for drop in campaign.time_based_drops.all():  # pyright: ignore[reportAttributeAccessIssue]
                for benefit in drop.benefits.all():  # pyright: ignore[reportAttributeAccessIssue]
                    if benefit.pk in seen_benefit_ids:
                        continue
                    seen_benefit_ids.add(benefit.pk)
                    benefit_image: str = (
                        benefit.image_best_url or benefit.image_asset_url
                    )
                    _add_gallery_item(
                        benefit_image,
                        benefit.name,
                        "Benefit",
                        reverse(
                            "twitch:benefit_detail",
                            args=[benefit.twitch_id],
                        ),
                        video=benefit.facepunch_video or "",
                    )
        for reward_campaign in all_reward_campaigns:
            for reward in reward_campaign.rewards.all():  # pyright: ignore[reportAttributeAccessIssue]
                _add_gallery_item(
                    reward.image_best_url,
                    reward.name,
                    "Reward",
                    reverse("twitch:reward_detail", args=[reward.twitch_id]),
                )
        gallery_items.sort(key=lambda item: item["title"].casefold())

        active_campaigns_pagination = paginate(
            self.request,
            active_campaigns,
            param="active_page",
            per_page=25,
        )
        upcoming_campaigns_pagination = paginate(
            self.request,
            upcoming_campaigns,
            param="upcoming_page",
            per_page=25,
        )
        expired_campaigns_pagination = paginate(
            self.request,
            expired_campaigns,
            param="expired_page",
            per_page=25,
        )
        active_rewards_pagination = paginate(
            self.request,
            active_rewards,
            param="active_rewards_page",
            per_page=25,
        )
        upcoming_rewards_pagination = paginate(
            self.request,
            upcoming_rewards,
            param="upcoming_rewards_page",
            per_page=25,
        )
        expired_rewards_pagination = paginate(
            self.request,
            expired_rewards,
            param="expired_rewards_page",
            per_page=25,
        )
        gallery_items_pagination = paginate(
            self.request,
            gallery_items,
            param="benefits_page",
            per_page=48,
        )
        game_url: str = build_absolute_uri(
            reverse("twitch:game_detail", args=[game.twitch_id]),
        )
        canonical_url: str = build_canonical_url(
            game_url,
            {
                "active_page": active_campaigns_pagination.page.number,
                "upcoming_page": upcoming_campaigns_pagination.page.number,
                "expired_page": expired_campaigns_pagination.page.number,
                "active_rewards_page": active_rewards_pagination.page.number,
                "upcoming_rewards_page": upcoming_rewards_pagination.page.number,
                "expired_rewards_page": expired_rewards_pagination.page.number,
                "benefits_page": gallery_items_pagination.page.number,
            },
        )

        game_name: str = game.get_game_name
        campaign_count: int = len(campaigns_list)
        reward_count: int = len(all_reward_campaigns)
        available_count: int = len(active_campaigns) + len(active_rewards)
        upcoming_count: int = len(upcoming_campaigns) + len(upcoming_rewards)
        past_count: int = len(expired_campaigns) + len(expired_rewards)
        total_count: int = campaign_count + reward_count
        if available_count:
            availability: str = f"{available_count} active campaign{'s' if available_count != 1 else ''}."
        elif upcoming_count:
            availability = f"{upcoming_count} upcoming campaign{'s' if upcoming_count != 1 else ''}."
        else:
            availability = "No active campaigns."

        game_description: str = f"{game_name} Twitch Drops and rewards. {availability}"
        archive_summary: str = (
            f"Browse {total_count} tracked campaign{'s' if total_count != 1 else ''}, "
            "with rewards, dates, and watch requirements."
        )
        if total_count and len(game_description) + len(archive_summary) + 1 <= (
            MAX_META_DESCRIPTION_LENGTH
        ):
            game_description += f" {archive_summary}"
        game_description = truncate_description(
            game_description,
            MAX_META_DESCRIPTION_LENGTH,
        )
        game_image: str | None = game.box_art_best_url
        game_image_width: int | None = game.box_art_width if game.box_art_file else None
        game_image_height: int | None = (
            game.box_art_height if game.box_art_file else None
        )

        game_schema: dict[str, Any] = {
            "@context": "https://schema.org",
            "@type": "VideoGame",
            "name": game_name,
            "description": game_description,
            "url": game_url,
        }
        if game.added_at:
            game_schema["datePublished"] = game.added_at.isoformat()
        if game.updated_at:
            game_schema["dateModified"] = game.updated_at.isoformat()
        preferred_owner: Organization | None = _pick_owner(owners)
        owner_name: str = (
            (preferred_owner.name or preferred_owner.twitch_id)
            if preferred_owner
            else "Twitch"
        )
        owner_url: str = (
            build_absolute_uri(
                reverse("twitch:organization_detail", args=[preferred_owner.twitch_id]),
            )
            if preferred_owner
            else "https://www.twitch.tv/"
        )
        if game.box_art_best_url:
            game_schema["image"] = _build_image_object(
                self.request,
                game.box_art_best_url,
                owner_name,
                owner_url,
                copyright_notice=owner_name,
            )
        if owners:
            game_schema["publisher"] = {
                "@type": "Organization",
                "name": owner_name,
            }

        # Breadcrumb schema
        breadcrumb_schema: dict[str, Any] = _twitch_breadcrumb([
            ("Home", "core:dashboard", None),
            ("Twitch", "twitch:dashboard", None),
            ("Games", "twitch:games_grid", None),
            (game_name, "twitch:game_detail", [game.twitch_id]),
        ])

        seo_context: dict[str, Any] = _build_seo_context(
            page_title=f"{game_name} - Twitch Drops and Rewards",
            page_description=game_description,
            seo_meta={
                "page_url": canonical_url,
                "page_image": game_image,
                "page_image_width": game_image_width,
                "page_image_height": game_image_height,
                "schema_data": game_schema,
                "breadcrumb_schema": breadcrumb_schema,
                "feed_links": [
                    _feed_link(
                        "game_campaign_feed",
                        f"{game_name} drops (RSS)",
                        game.twitch_id,
                    ),
                    _feed_link(
                        "game_reward_feed",
                        f"{game_name} rewards (RSS)",
                        game.twitch_id,
                    ),
                ],
                "published_date": game.added_at.isoformat() if game.added_at else None,
                "modified_date": game.updated_at.isoformat()
                if game.updated_at
                else None,
            },
        )
        campaign_details_urls: set[str] = {
            campaign.details_url for campaign in campaigns_list if campaign.details_url
        }
        campaign_connect_urls: set[str] = {
            campaign.account_link_url
            for campaign in campaigns_list
            if campaign.account_link_url
        }
        common_details_url: str = (
            next(iter(campaign_details_urls))
            if campaigns_list
            and len(campaign_details_urls) == 1
            and all(campaign.details_url for campaign in campaigns_list)
            else ""
        )
        common_connect_url: str = (
            next(iter(campaign_connect_urls))
            if campaigns_list
            and len(campaign_connect_urls) == 1
            and all(campaign.account_link_url for campaign in campaigns_list)
            else ""
        )
        embed_button_options: list[tuple[str, str]] = [
            ("Twitch streams", game.twitch_directory_url),
            ("Twitch", "https://www.twitch.tv/drops/campaigns"),
        ]
        if common_details_url:
            embed_button_options.append(("Details", common_details_url))
        if common_connect_url:
            embed_button_options.append(("Connect", common_connect_url))
        seo_context["discord_embed_buttons"] = embed_buttons(*embed_button_options)
        seo_context["discord_embed_description"] = _game_embed_description(
            game_name=game_name,
            owner_name=owner_name,
            campaign_count=campaign_count,
            reward_count=reward_count,
            campaigns=campaigns_list,
            active_campaigns=active_campaigns,
            upcoming_campaigns=upcoming_campaigns,
            expired_campaigns=expired_campaigns,
        )
        seo_context["discord_embed_description_is_markdown"] = True
        started_campaigns = sorted(
            (
                (campaign.start_at, campaign)
                for campaign in campaigns_list
                if campaign.start_at is not None and campaign.start_at <= now
            ),
            key=lambda entry: (entry[0], entry[1].twitch_id),
        )
        first_campaign_date: datetime.datetime | None = (
            started_campaigns[0][0] if started_campaigns else None
        )
        last_campaign_date: datetime.datetime | None = (
            started_campaigns[-1][0] if started_campaigns else None
        )
        _, average_gap_days = campaign_timing_stats(
            (start_at, campaign.end_at) for start_at, campaign in started_campaigns
        )
        recent_campaigns: dict[str, DropCampaign] = {}
        for _, campaign in reversed(started_campaigns):
            recent_campaigns.setdefault(campaign.clean_name.casefold(), campaign)
            if len(recent_campaigns) == 3:
                break

        def _iso(value: datetime.datetime | None) -> str | None:
            """Return an ISO timestamp for JSON output."""
            return value.isoformat() if value else None

        technical_details: dict[str, Any] = {
            "twitch_id": game.twitch_id,
            "slug": game.slug,
            "name": game.name,
            "display_name": game.display_name,
            "box_art": game.box_art,
            "box_art_best_url": game.box_art_best_url,
            "box_art_width": game.box_art_width,
            "box_art_height": game.box_art_height,
            "added_at": _iso(game.added_at),
            "updated_at": _iso(game.updated_at),
            "owners": [
                {
                    "twitch_id": owner.twitch_id,
                    "name": owner.name,
                }
                for owner in owners
            ],
            "campaigns": [
                {
                    "twitch_id": campaign.twitch_id,
                    "name": campaign.name,
                    "clean_name": campaign.clean_name,
                    "start_at": _iso(campaign.start_at),
                    "end_at": _iso(campaign.end_at),
                }
                for campaign in campaigns_list
            ],
            "reward_campaigns": [
                {
                    "twitch_id": campaign.twitch_id,
                    "name": campaign.name,
                    "brand": campaign.brand,
                    "summary": campaign.summary,
                    "starts_at": _iso(campaign.starts_at),
                    "ends_at": _iso(campaign.ends_at),
                    "is_sitewide": campaign.is_sitewide,
                }
                for campaign in all_reward_campaigns
            ],
        }

        selected_status: str = self.request.GET.get("status", "")
        if selected_status not in {"active", "upcoming", "expired"}:
            selected_status = ""
        campaign_sections = [
            (status, kind, title, pagination)
            for status, kind, title, pagination in (
                (
                    "active",
                    "campaigns",
                    "Active Twitch Drops",
                    active_campaigns_pagination,
                ),
                ("active", "rewards", "Active Rewards", active_rewards_pagination),
                (
                    "upcoming",
                    "campaigns",
                    "Upcoming Twitch Drops",
                    upcoming_campaigns_pagination,
                ),
                (
                    "upcoming",
                    "rewards",
                    "Upcoming Rewards",
                    upcoming_rewards_pagination,
                ),
                (
                    "expired",
                    "campaigns",
                    "Past Twitch Drops",
                    expired_campaigns_pagination,
                ),
                ("expired", "rewards", "Past Rewards", expired_rewards_pagination),
            )
            if (not selected_status or status == selected_status)
            and pagination.page.object_list
        ]
        context.update({
            "selected_status": selected_status,
            "campaign_sections": campaign_sections,
            "available_count": available_count,
            "upcoming_count": upcoming_count,
            "past_count": past_count,
            "twitch_watch_url": game.twitch_directory_url
            if any(not campaign.allow_is_enabled for campaign in active_campaigns)
            else "",
            "active_campaigns": active_campaigns,
            "upcoming_campaigns": upcoming_campaigns,
            "expired_campaigns": expired_campaigns,
            "active_rewards": active_rewards,
            "upcoming_rewards": upcoming_rewards,
            "expired_rewards": expired_rewards,
            "active_campaigns_pagination": active_campaigns_pagination,
            "upcoming_campaigns_pagination": upcoming_campaigns_pagination,
            "expired_campaigns_pagination": expired_campaigns_pagination,
            "active_rewards_pagination": active_rewards_pagination,
            "upcoming_rewards_pagination": upcoming_rewards_pagination,
            "expired_rewards_pagination": expired_rewards_pagination,
            "gallery_items_pagination": gallery_items_pagination,
            "total_campaigns": campaign_count,
            "total_rewards": reward_count,
            "first_campaign_date": first_campaign_date,
            "last_campaign_date": last_campaign_date,
            "average_campaign_gap_days": average_gap_days,
            "recent_drop_campaigns": list(recent_campaigns.values()),
            "owner": owners[0] if owners else None,
            "owners": owners,
            "gallery_items": gallery_items,
            "common_details_url": common_details_url,
            "common_connect_url": common_connect_url,
            "now": now,
            "selected_tab": _selected_tab(
                self.request,
                default="campaign",
                allowed=frozenset({"campaign", "images", "history", "json"}),
            ),
            "technical_details_json": json.dumps(
                technical_details,
                indent=2,
                ensure_ascii=False,
            ),
            **seo_context,
        })

        return context


# MARK: /stats/
def stats_view(request: HttpRequest) -> HttpResponse:
    """View showing fun statistics about the Twitch drop archive.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered stats page.
    """
    now: datetime.datetime = timezone.now()
    stats_data: dict[str, Any] = DropCampaign.stats(now)

    counters: dict[str, int] = stats_data["counters"]
    totals: list[tuple[str, int]] = [
        ("Campaigns", counters["campaigns"]),
        ("Drops", counters["drops"]),
        ("Rewards", counters["benefits"]),
        ("Games", counters["games"]),
        ("Organizations", counters["organizations"]),
        ("Channels", counters["channels"]),
        ("Reward campaigns", counters["reward_campaigns"]),
        ("Active", counters["active_campaigns"]),
        ("Upcoming", counters["upcoming_campaigns"]),
        ("Past", counters["expired_campaigns"]),
    ]

    leaderboards_data: dict[str, list[dict[str, Any]]] = stats_data["leaderboards"]
    leaderboards: list[dict[str, Any]] = [
        {
            "title": "Top games by drops",
            "rows": leaderboards_data["games_by_drops"],
        },
        {
            "title": "Top games by campaigns",
            "rows": leaderboards_data["games_by_campaigns"],
        },
        {
            "title": "Top campaigns by rewards",
            "rows": leaderboards_data["campaigns_by_rewards"],
        },
        {
            "title": "Top campaigns by drops",
            "rows": leaderboards_data["campaigns_by_drops"],
        },
        {
            "title": "Top organizations by campaigns",
            "rows": leaderboards_data["organizations_by_campaigns"],
        },
        {
            "title": "Top channels by campaigns",
            "rows": leaderboards_data["channels_by_campaigns"],
        },
    ]

    description: str = (
        "Explore Twitch drops statistics in our archive: top games, longest "
        "campaigns, and reward totals. Query the data with our free JSON API."
    )
    seo_context: dict[str, Any] = _build_seo_context(
        page_title="Twitch Drops Stats and Leaderboards",
        page_description=description,
        seo_meta={
            "page_url": build_absolute_uri(reverse("twitch:stats")),
            "schema_data": _webpage_schema(
                "Twitch Drops Statistics",
                description,
                build_absolute_uri(reverse("twitch:stats")),
            ),
            "breadcrumb_schema": _twitch_breadcrumb([
                ("Home", "core:dashboard", None),
                ("Twitch", "twitch:dashboard", None),
                ("Stats", "twitch:stats", None),
            ]),
        },
    )
    context: dict[str, Any] = {
        "now": now,
        "stats": stats_data,
        "totals": totals,
        "leaderboards": leaderboards,
        **seo_context,
    }
    return render(request, "twitch/stats.html", context)


def _describe_reward_requirement(
    *,
    required_minutes: int | None,
    required_subs: int | None,
    required_events: int | None,
    required_turbo_subs: int | None,
    repeat_every_hours: int | None = None,
    repeat_times: int | None = None,
) -> str:
    """Return a readable sentence describing a reward group requirement.

    Args:
        required_minutes: Minutes of watch time required.
        required_subs: Subscriptions required.
        required_events: Events required.
        required_turbo_subs: Turbo subscriptions required.
        repeat_every_hours: Optional repeat interval in hours.
        repeat_times: Optional number of repeats.

    Returns:
        Human-readable requirement text.
    """
    parts: list[str] = []
    if required_minutes:
        minute_label = "minute" if required_minutes == 1 else "minutes"
        watch_text = f"watch {required_minutes} {minute_label}"
        if repeat_every_hours:
            watch_text += f" every {repeat_every_hours} hours"
            if repeat_times and repeat_times > 1:
                watch_text += f", {repeat_times} times"
        parts.append(watch_text)
    if required_subs:
        sub_label = "subscription" if required_subs == 1 else "subscriptions"
        parts.append(f"complete {required_subs} qualifying {sub_label}")
    if required_events:
        event_label = "event" if required_events == 1 else "events"
        parts.append(f"trigger {required_events} {event_label}")
    if required_turbo_subs:
        sub_label = "sub" if required_turbo_subs == 1 else "subs"
        parts.append(f"give {required_turbo_subs} Turbo gift {sub_label}")
    if not parts:
        return "No specific requirement"
    text = parts[0][0].upper() + parts[0][1:]
    if len(parts) > 1:
        text += " and " + " and ".join(parts[1:])
    return text


def _external_source_name(url: str) -> str:
    """Return a short site name for an external source URL.

    Args:
        url: External URL.

    Returns:
        Short site label such as ``ttv-alerts``.
    """
    host = urlsplit(url).netloc.removeprefix("www.")
    if not host:
        return "source"
    return host.split(".", 1)[0] or host


def _external_link_key(url: str) -> str:
    """Return a normalized key for comparing external links.

    Args:
        url: External URL.

    Returns:
        A key that ignores scheme, ``www.``, an English locale prefix, and
        trailing slashes while preserving the path, query, and fragment.
    """
    parsed = urlsplit(url)
    host = parsed.netloc.lower().removeprefix("www.")
    path = parsed.path
    if path.startswith("/en/"):
        path = path[3:]
    elif path == "/en":
        path = "/"
    path = path.rstrip("/") or "/"
    return urlunsplit(("", host, path, parsed.query, parsed.fragment))


def _dedupe_external_links(
    links: list[dict[str, str]],
) -> list[dict[str, str]]:
    """Remove duplicate external links while preserving their order.

    Args:
        links: External links with ``name`` and ``url`` keys.

    Returns:
        Deduplicated links.
    """
    seen: set[str] = set()
    deduped: list[dict[str, str]] = []
    for link in links:
        url: str = link.get("url", "")
        if not url:
            continue
        key: str = _external_link_key(url)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(link)
    return deduped


def _group_external_links(
    links: tuple[tuple[str, str], ...],
) -> list[dict[str, str]]:
    """Group external links with identical URLs into combined labels.

    Args:
        links: ``(url, label)`` pairs.

    Returns:
        Ordered link groups with combined labels like ``redeem / about``.
    """
    groups: list[dict[str, str]] = []
    labels_by_url: dict[str, list[str]] = {}
    for url, label in links:
        if not url:
            continue
        if url not in labels_by_url:
            labels_by_url[url] = []
            groups.append({"url": url, "label": ""})
        if label not in labels_by_url[url]:
            labels_by_url[url].append(label)
    for group in groups:
        group["label"] = " / ".join(labels_by_url[group["url"]])
    return groups


# MARK: /reward-campaigns/
def reward_campaign_list_view(request: HttpRequest) -> HttpResponse:  # ruff:ignore[too-many-locals, too-many-statements]
    """Function-based view for reward campaigns list.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered reward campaigns list page.
    """
    game_filter: str | None = request.GET.get("game")
    status_filter: str | None = request.GET.get("status")
    per_page: int = 100
    queryset: QuerySet[RewardCampaign] = (
        RewardCampaign.for_game(game_filter)
        if game_filter
        else RewardCampaign.objects.all()
    )
    now: datetime.datetime = timezone.now()
    active = Q(starts_at__lte=now, ends_at__gte=now)
    upcoming = Q(starts_at__gt=now) & (Q(ends_at__isnull=True) | Q(ends_at__gte=now))
    past = Q(ends_at__lt=now)
    status_filters = {"active": active, "upcoming": upcoming, "expired": past}
    if status_filter not in status_filters:
        status_filter = None

    counts = queryset.aggregate(
        total=Count("pk", distinct=True),
        active=Count("pk", filter=active, distinct=True),
        upcoming=Count("pk", filter=upcoming, distinct=True),
        past=Count("pk", filter=past, distinct=True),
    )
    status_tabs = [
        ("", "All", counts["total"]),
        ("active", "Active", counts["active"]),
        ("upcoming", "Upcoming", counts["upcoming"]),
        ("expired", "Past", counts["past"]),
    ]
    if status_filter:
        queryset = queryset.filter(status_filters[status_filter])
    queryset = (
        queryset
        .select_related("game")
        .prefetch_related("rewards", "reward_groups__rewards")
        .annotate(
            status_order=Case(
                When(active, then=0),
                When(upcoming, then=1),
                When(past, then=2),
                default=3,
            ),
            upcoming_date=Case(When(upcoming, then="starts_at")),
            active_deadline=Case(When(active, then="ends_at")),
        )
        .order_by(
            "status_order",
            "active_deadline",
            "upcoming_date",
            "-ends_at",
            "twitch_id",
        )
    )
    reward_campaigns = Paginator(queryset, per_page).get_page(request.GET.get("page"))
    page_campaigns: list[RewardCampaign] = list(reward_campaigns)
    campaign_sections: list[tuple[str, str, list[dict[str, Any]]]] = [
        ("active", "Active campaigns", []),
        ("upcoming", "Upcoming campaigns", []),
        ("past", "Past campaigns", []),
        ("undated", "Campaigns with unconfirmed dates", []),
    ]
    for campaign in page_campaigns:
        requirements = {
            (
                group.required_minutes or 0,
                group.required_subs or 0,
                group.required_events or 0,
                group.required_turbo_subs or 0,
                group.repeat_every_hours or 0,
                group.repeat_times or 0,
            )
            for group in campaign.reward_groups.all()  # pyright: ignore[reportAttributeAccessIssue]
        }
        unlock = (
            campaign.unlock_required_minutes or 0,
            campaign.unlock_required_subs or 0,
            campaign.unlock_required_events or 0,
            campaign.unlock_required_turbo_subs or 0,
            0,
            0,
        )
        if any(unlock) and not any(
            requirement[:4] == unlock[:4] for requirement in requirements
        ):
            requirements.add(unlock)
        campaign_sections[campaign.status_order][2].append({  # pyright: ignore[reportAttributeAccessIssue]
            "campaign": campaign,
            "requirements_vary": len(requirements) > 1,
            "requirement": next(iter(requirements)) if len(requirements) == 1 else (),
        })

    title: str = "Twitch Reward Campaigns"
    description: str = (
        "Find Twitch reward campaigns for watching streams or subscribing. "
        "Check deadlines, eligible games, and requirements for each offer."
    )
    if status_filter == "active":
        title = "Active Twitch Reward Campaigns"
    elif status_filter == "upcoming":
        title = "Upcoming Twitch Reward Campaigns"
        description = (
            "Find upcoming Twitch reward campaigns and see when each offer starts. "
            "Explore the rewards, eligible games, and requirements before each campaign begins."
        )
    elif status_filter == "expired":
        title = "Past Twitch Reward Campaigns"
        description = (
            "Browse past Twitch reward campaigns and the rewards they offered. "
            "Find campaign dates, eligible games, and the original requirements."
        )
    if counts["active"] and status_filter in {None, "active"}:
        active_count: int = counts["active"]
        description = (
            f"{active_count} active Twitch reward campaign{'s' if active_count != 1 else ''}. "
            "Find eligible games, deadlines, and watch or subscription requirements for each offer."
        )

    # Build base URL for pagination
    base_url: str = reverse("twitch:reward_campaign_list")
    query_params: dict[str, str] = {
        key: value
        for key, value in (
            ("status", status_filter),
            ("game", game_filter),
        )
        if value
    }
    if query_params:
        base_url += "?" + urlencode(query_params)

    pagination_info: list[dict[str, str]] | None = _build_pagination_info(
        request,
        reward_campaigns,
        base_url,
    )
    canonical_url: str = build_canonical_url(
        base_url,
        {"page": reward_campaigns.number},
    )

    reward_page_image: str = ""
    for campaign in page_campaigns:
        reward_page_image = campaign.image_best_url
        if reward_page_image:
            break
        for reward in campaign.rewards.all():
            reward_page_image = reward.image_best_url or ""
            if reward_page_image:
                break
        if reward_page_image:
            break
    reward_image_object: dict[str, Any] | None = (
        build_image_object(reward_page_image, "Twitch", "https://www.twitch.tv/")
        if reward_page_image
        else None
    )

    # CollectionPage schema for reward campaigns list
    collection_schema: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": title,
        "description": description,
        "url": build_absolute_uri(canonical_url),
    }
    if reward_image_object:
        collection_schema["image"] = reward_image_object
        collection_schema["primaryImageOfPage"] = reward_image_object

    seo_context: dict[str, Any] = _build_seo_context(
        page_title=title,
        page_description=description,
        seo_meta={
            "page_url": build_absolute_uri(canonical_url),
            "page_image": build_absolute_uri(reward_page_image)
            if reward_page_image
            else None,
            "pagination_info": pagination_info,
            "schema_data": collection_schema,
            "breadcrumb_schema": _twitch_breadcrumb([
                ("Home", "core:dashboard", None),
                ("Twitch", "twitch:dashboard", None),
                ("Reward Campaigns", "twitch:reward_campaign_list", None),
            ]),
        },
    )
    context: dict[str, Any] = {
        "reward_campaigns": reward_campaigns,
        "campaign_sections": [
            (status, heading, entries)
            for status, heading, entries in campaign_sections
            if entries
        ],
        "status_tabs": status_tabs,
        "active_count": counts["active"],
        "games": (
            Game.objects
            .filter(
                Q(reward_campaigns__isnull=False)
                | Q(reward_campaign_groups__isnull=False),
            )
            .distinct()
            .order_by("display_name")
        ),
        "selected_game": game_filter or "",
        "selected_per_page": per_page,
        "selected_status": status_filter or "",
        **seo_context,
    }
    return render(request, "twitch/reward_campaign_list.html", context)


# MARK: /reward-campaigns/<twitch_id>/
def reward_campaign_detail_view(request: HttpRequest, twitch_id: str) -> HttpResponse:  # ruff:ignore[too-many-locals, too-many-statements]
    """Function-based view for a reward campaign detail.

    Args:
        request: The HTTP request.
        twitch_id: The Twitch ID of the reward campaign.

    Returns:
        HttpResponse: The rendered reward campaign detail page.

    Raises:
        Http404: If the reward campaign is not found.
    """
    try:
        reward_campaign: RewardCampaign = (
            RewardCampaign.objects
            .select_related("game")
            .prefetch_related(
                "rewards",
                "reward_groups__categories",
                "reward_groups__rewards",
            )
            .get(twitch_id=twitch_id)
        )
    except RewardCampaign.DoesNotExist as exc:
        msg = "No reward campaign found matching the query"
        raise Http404(msg) from exc

    now: datetime.datetime = timezone.now()
    rewards: list[Reward] = reward_campaign.display_rewards
    redemption_urls: set[str] = {
        reward.redemption_url for reward in rewards if reward.redemption_url
    }
    common_redemption_url: str = (
        next(iter(redemption_urls))
        if rewards
        and len(redemption_urls) == 1
        and all(reward.redemption_url for reward in rewards)
        else ""
    )

    campaign_name: str = reward_campaign.name or reward_campaign.twitch_id
    reward_game_name: str = (
        reward_campaign.game.get_game_name if reward_campaign.game else ""
    )
    title_suffix: str = (
        f"{reward_game_name} Twitch Rewards"
        if reward_game_name
        else "Twitch Reward Campaign"
    )
    campaign_description: str = (
        _truncate_description(reward_campaign.summary)
        if reward_campaign.summary
        else (
            f"{campaign_name} is a Twitch reward campaign with free in-game "
            "rewards and bonuses in our archive. Follow new offers via RSS or "
            "query the JSON API."
        )
    )

    reward_progress_percent: int = 0
    if (
        reward_campaign.starts_at
        and reward_campaign.ends_at
        and reward_campaign.ends_at > reward_campaign.starts_at
    ):
        if now >= reward_campaign.ends_at:
            reward_progress_percent = 100
        elif now > reward_campaign.starts_at:
            elapsed: float = (now - reward_campaign.starts_at).total_seconds()
            total: float = (
                reward_campaign.ends_at - reward_campaign.starts_at
            ).total_seconds()
            reward_progress_percent = round(elapsed / total * 100)

    reward_url: str = build_absolute_uri(
        reverse("twitch:reward_campaign_detail", args=[reward_campaign.twitch_id]),
    )

    campaign_event: dict[str, Any] = {
        "@type": "Event",
        "name": campaign_name,
        "description": campaign_description,
        "url": reward_url,
        "eventStatus": "https://schema.org/EventScheduled",
        "eventAttendanceMode": "https://schema.org/OnlineEventAttendanceMode",
        "location": {"@type": "VirtualLocation", "url": "https://www.twitch.tv"},
    }
    if reward_campaign.starts_at:
        campaign_event["startDate"] = reward_campaign.starts_at.isoformat()
    if reward_campaign.ends_at:
        campaign_event["endDate"] = reward_campaign.ends_at.isoformat()
    reward_owner = None
    if reward_campaign.game and reward_campaign.game.owners.exists():
        reward_owner = reward_campaign.game.owners.first()
        campaign_event["organizer"] = {
            "@type": "Organization",
            "name": reward_owner.name or reward_owner.twitch_id,
        }
    reward_campaign_image: str = reward_campaign.image_best_url
    if not reward_campaign_image:
        reward_campaign_image = next(
            (reward.image_best_url for reward in rewards if reward.image_best_url),
            "",
        )
    reward_campaign_image_url: str = (
        build_absolute_uri(reward_campaign_image) if reward_campaign_image else ""
    )
    reward_owner_name: str = (
        (reward_owner.name or reward_owner.twitch_id) if reward_owner else "Twitch"
    )
    reward_owner_url: str = (
        build_absolute_uri(
            reverse("twitch:organization_detail", args=[reward_owner.twitch_id]),
        )
        if reward_owner
        else "https://www.twitch.tv/"
    )
    if reward_campaign_image:
        campaign_event["image"] = build_image_object(
            reward_campaign_image,
            reward_owner_name,
            reward_owner_url,
            copyright_notice=reward_owner_name,
        )

    webpage_node: dict[str, Any] = {
        "@type": "WebPage",
        "url": reward_url,
        "datePublished": reward_campaign.added_at.isoformat(),
        "dateModified": reward_campaign.updated_at.isoformat(),
    }
    if "image" in campaign_event:
        webpage_node["primaryImageOfPage"] = campaign_event["image"]

    campaign_schema = {
        "@context": "https://schema.org",
        "@graph": [
            campaign_event,
            webpage_node,
        ],
    }

    # Breadcrumb schema
    breadcrumb_schema: dict[str, Any] = _twitch_breadcrumb([
        ("Home", "core:dashboard", None),
        ("Twitch", "twitch:dashboard", None),
        ("Reward Campaigns", "twitch:reward_campaign_list", None),
        (
            campaign_name,
            "twitch:reward_campaign_detail",
            [reward_campaign.twitch_id],
        ),
    ])

    seo_context: dict[str, Any] = _build_seo_context(
        page_title=f"{campaign_name} - {title_suffix}",
        page_description=campaign_description,
        seo_meta={
            "page_url": reward_url,
            "page_image": reward_campaign_image_url,
            "schema_data": campaign_schema,
            "breadcrumb_schema": breadcrumb_schema,
            "published_date": reward_campaign.added_at.isoformat(),
            "modified_date": reward_campaign.updated_at.isoformat(),
        },
    )
    seo_context["discord_embed_gallery"] = _gallery_items(
        ((reward.name, reward.image_best_url) for reward in rewards),
        limit=10,
    )

    def _iso(value: datetime.datetime | None) -> str | None:
        """Return an ISO timestamp for JSON output."""
        return value.isoformat() if value else None

    def _requirement_rows(requirement: Any) -> list[dict[str, str]]:  # ruff:ignore[any-type]
        """Convert stored unlock requirements into display rows.

        Args:
            requirement: Raw unlock requirements dict, or None.

        Returns:
            List of label/value rows for display.
        """
        if not isinstance(requirement, dict):
            return []
        mappings: tuple[tuple[tuple[str, ...], str], ...] = (
            (
                ("minute_watched_goal", "minuteWatchedGoal", "requiredMinutes"),
                "Watch time",
            ),
            (("subs_goal", "subsGoal", "requiredSubs"), "Subscriptions"),
            (("event_trigger_goal", "eventTriggerGoal", "requiredEvents"), "Events"),
            (
                ("turbo_subs_goal", "turboSubsGoal", "requiredTurboSubs"),
                "Turbo subs",
            ),
        )
        rows: list[dict[str, str]] = []
        for keys, label in mappings:
            value: Any = next(
                (requirement[key] for key in keys if key in requirement),
                None,
            )
            if not value:
                continue
            display_value = f"{value} minutes" if label == "Watch time" else str(value)
            rows.append({"label": label, "value": display_value})
        return rows

    unlock_requirement_rows: list[dict[str, str]] = _requirement_rows({
        "minute_watched_goal": reward_campaign.unlock_required_minutes,
        "subs_goal": reward_campaign.unlock_required_subs,
        "event_trigger_goal": reward_campaign.unlock_required_events,
        "turbo_subs_goal": reward_campaign.unlock_required_turbo_subs,
    })
    reward_groups: list[RewardCampaignGroup] = list(
        reward_campaign.reward_groups.all(),  # pyright: ignore[reportAttributeAccessIssue]
    )
    grouped_reward_ids: set[str] = set()
    merged_groups: dict[tuple[Any, ...], dict[str, Any]] = {}
    merged_rewards: dict[tuple[Any, ...], set[str]] = {}
    for group in reward_groups:
        categories = list(group.categories.all())
        category_ids = tuple(sorted(game.twitch_id for game in categories))
        merge_key = (
            group.required_minutes or 0,
            group.required_subs or 0,
            group.required_events or 0,
            group.required_turbo_subs or 0,
            group.repeat_every_hours,
            group.repeat_times,
            category_ids,
        )
        entry: dict[str, Any] | None = merged_groups.get(merge_key)
        if entry is None:
            repeat_parts: list[str] = []
            if group.repeat_every_hours:
                repeat_parts.append(f"Every {group.repeat_every_hours}h")
            if group.repeat_times:
                repeat_parts.append(f"{group.repeat_times} times")
            entry = {
                "index": len(merged_groups) + 1,
                "id": group.twitch_id,
                "position": group.position,
                "categories": [
                    {
                        "twitch_id": game.twitch_id,
                        "name": game.get_game_name,
                        "url": reverse(
                            "twitch:game_detail",
                            args=[game.twitch_id],
                        ),
                    }
                    for game in categories
                ],
                "requirement_rows": _requirement_rows({
                    "minute_watched_goal": group.required_minutes,
                    "subs_goal": group.required_subs,
                    "event_trigger_goal": group.required_events,
                    "turbo_subs_goal": group.required_turbo_subs,
                }),
                "requirement_description": _describe_reward_requirement(
                    required_minutes=group.required_minutes,
                    required_subs=group.required_subs,
                    required_events=group.required_events,
                    required_turbo_subs=group.required_turbo_subs,
                    repeat_every_hours=group.repeat_every_hours,
                    repeat_times=group.repeat_times,
                ),
                "required_minutes": group.required_minutes,
                "required_subs": group.required_subs,
                "required_events": group.required_events,
                "required_turbo_subs": group.required_turbo_subs,
                "repeat_every_hours": group.repeat_every_hours,
                "repeat_times": group.repeat_times,
                "repeat": ", ".join(repeat_parts),
                "has_repeat": bool(
                    group.repeat_every_hours or group.repeat_times,
                ),
                "reward_count": 0,
                "rewards": [],
            }
            merged_groups[merge_key] = entry
            merged_rewards[merge_key] = set()
        for reward in group.rewards.all():
            grouped_reward_ids.add(reward.twitch_id)
            if reward.twitch_id in merged_rewards[merge_key]:
                continue
            merged_rewards[merge_key].add(reward.twitch_id)
            entry["rewards"].append({
                "twitch_id": reward.twitch_id,
                "name": reward.name,
                "image_url": reward.image_best_url,
                "url": reverse(
                    "twitch:reward_detail",
                    args=[reward.twitch_id],
                ),
            })
            entry["reward_count"] = len(entry["rewards"])
    reward_group_entries: list[dict[str, Any]] = list(merged_groups.values())
    ungrouped_rewards: list[Reward] = [
        reward for reward in rewards if reward.twitch_id not in grouped_reward_ids
    ]

    shared_reward_group_categories: list[dict[str, str]] = []
    if reward_group_entries:

        def _category_key(category: dict[str, str]) -> str:
            return category["twitch_id"] or category["name"]

        first_category_keys = {
            _category_key(category)
            for category in reward_group_entries[0]["categories"]
        }
        if first_category_keys and all(
            {_category_key(category) for category in group["categories"]}
            == first_category_keys
            for group in reward_group_entries
        ):
            shared_reward_group_categories = reward_group_entries[0]["categories"]

    def _requirement_signature(
        rows: list[dict[str, str]],
    ) -> tuple[tuple[str, str], ...]:
        return tuple((row["label"], row["value"]) for row in rows)

    group_requirement_signatures = {
        _requirement_signature(entry["requirement_rows"])
        for entry in reward_group_entries
    }
    campaign_requirement_signature = _requirement_signature(
        unlock_requirement_rows,
    )
    show_unlock_requirements: bool = bool(unlock_requirement_rows) and (
        not reward_group_entries
        or campaign_requirement_signature not in group_requirement_signatures
    )

    technical_details: dict[str, Any] = {
        "twitch_id": reward_campaign.twitch_id,
        "name": reward_campaign.name,
        "brand": reward_campaign.brand,
        "status": reward_campaign.status,
        "summary": reward_campaign.summary,
        "instructions": reward_campaign.instructions,
        "starts_at": _iso(reward_campaign.starts_at),
        "ends_at": _iso(reward_campaign.ends_at),
        "changed_at": _iso(reward_campaign.changed_at),
        "first_seen_at": _iso(reward_campaign.first_seen_at),
        "version": reward_campaign.version,
        "web_url": reward_campaign.web_url,
        "groups": [
            {
                "id": group.twitch_id,
                "position": group.position,
                "categories": [
                    {
                        "twitch_id": category.twitch_id,
                        "name": category.get_game_name,
                    }
                    for category in group.categories.all()
                ],
                "required_minutes": group.required_minutes,
                "required_subs": group.required_subs,
                "required_events": group.required_events,
                "required_turbo_subs": group.required_turbo_subs,
                "repeat_every_hours": group.repeat_every_hours,
                "repeat_times": group.repeat_times,
                "reward_ids": [reward.twitch_id for reward in group.rewards.all()],
            }
            for group in reward_groups
        ],
        "unlock_requirements": {
            "minute_watched_goal": reward_campaign.unlock_required_minutes,
            "subs_goal": reward_campaign.unlock_required_subs,
            "event_trigger_goal": reward_campaign.unlock_required_events,
            "turbo_subs_goal": reward_campaign.unlock_required_turbo_subs,
        },
        "external_url": reward_campaign.external_url,
        "about_url": reward_campaign.about_url,
        "reward_value_url_param": reward_campaign.reward_value_url_param,
        "image_url": reward_campaign.image_url,
        "image_best_url": reward_campaign.image_best_url,
        "is_sitewide": reward_campaign.is_sitewide,
        "data_source": reward_campaign.data_source,
        "added_at": _iso(reward_campaign.added_at),
        "updated_at": _iso(reward_campaign.updated_at),
        "game": (
            {
                "twitch_id": reward_campaign.game.twitch_id,
                "slug": reward_campaign.game.slug,
                "name": reward_campaign.game.name,
                "display_name": reward_campaign.game.display_name,
            }
            if reward_campaign.game
            else None
        ),
        "rewards": [
            {
                "twitch_id": reward.twitch_id,
                "name": reward.name,
                "earnable_until": _iso(reward.earnable_until),
                "redemption_url": reward.redemption_url,
                "redemption_instructions": reward.redemption_instructions,
                "banner_image_url": reward.banner_image_url,
                "thumbnail_image_url": reward.thumbnail_image_url,
                "image_best_url": reward.image_best_url,
            }
            for reward in rewards
        ],
    }

    external_link_groups = _group_external_links((
        (common_redemption_url, "redeem"),
        (reward_campaign.about_url, "about"),
        (reward_campaign.external_url, "more info"),
    ))

    campaign_requirement_description = _describe_reward_requirement(
        required_minutes=reward_campaign.unlock_required_minutes,
        required_subs=reward_campaign.unlock_required_subs,
        required_events=reward_campaign.unlock_required_events,
        required_turbo_subs=reward_campaign.unlock_required_turbo_subs,
    )
    reward_cards: list[dict[str, str]] = []
    for entry in reward_group_entries:
        subtitle: str = entry["requirement_description"]
        reward_cards.extend(
            {
                "twitch_id": reward_card["twitch_id"],
                "name": reward_card["name"],
                "image_url": reward_card["image_url"],
                "url": reward_card["url"],
                "subtitle": subtitle,
            }
            for reward_card in entry["rewards"]
        )
    ungrouped_subtitle: str = (
        campaign_requirement_description
        if campaign_requirement_description != "No specific requirement"
        else ""
    )
    reward_cards.extend(
        {
            "twitch_id": reward.twitch_id,
            "name": reward.name,
            "image_url": reward.image_best_url,
            "url": reverse("twitch:reward_detail", args=[reward.twitch_id]),
            "subtitle": ungrouped_subtitle,
        }
        for reward in ungrouped_rewards
    )

    overview_categories: list[dict[str, str]] = []
    seen_category_ids: set[str] = set()
    for entry in reward_group_entries:
        for category in entry["categories"]:
            if category["twitch_id"] in seen_category_ids:
                continue
            seen_category_ids.add(category["twitch_id"])
            overview_categories.append(category)

    time_left_badge, time_left_badge_class = campaign_time_left_badge(
        reward_campaign.starts_at,
        reward_campaign.ends_at,
        now,
    )

    campaign_type_label: str = (
        "Sitewide reward campaign"
        if reward_campaign.is_sitewide
        else ("Reward campaign" if reward_campaign.game else "Brand reward campaign")
    )
    about_reward_url: str = reward_campaign.about_url or reward_campaign.external_url
    show_about_reward_link: bool = bool(about_reward_url) and all(
        about_reward_url != group["url"] for group in external_link_groups
    )

    context: dict[str, Any] = {
        "reward_campaign": reward_campaign,
        "rewards": rewards,
        "common_redemption_url": common_redemption_url,
        "external_link_groups": external_link_groups,
        "source_site_name": _external_source_name(reward_campaign.web_url),
        "reward_cards": reward_cards,
        "time_left_badge": time_left_badge,
        "time_left_badge_class": time_left_badge_class,
        "campaign_type_label": campaign_type_label,
        "about_reward_url": about_reward_url,
        "show_about_reward_link": show_about_reward_link,
        "overview_categories": overview_categories,
        "unlock_requirement_rows": unlock_requirement_rows,
        "show_unlock_requirements": show_unlock_requirements,
        "ungrouped_rewards": ungrouped_rewards,
        "reward_group_entries": reward_group_entries,
        "shared_reward_group_categories": shared_reward_group_categories,
        "has_reward_group_repeat": any(
            entry["has_repeat"] for entry in reward_group_entries
        ),
        "now": now,
        "is_active": reward_campaign.is_active,
        "reward_progress_percent": reward_progress_percent,
        "selected_tab": _selected_tab(
            request,
            default="rewards",
            allowed=frozenset({"rewards", "history", "json"}),
        ),
        "technical_details_json": json.dumps(
            technical_details,
            indent=2,
            ensure_ascii=False,
        ),
        **seo_context,
    }

    return render(request, "twitch/reward_campaign_detail.html", context)


# MARK: /games/list/
class GamesListView(GamesGridView):
    """List view for games in simple list format."""

    template_name: str | None = "twitch/games_list.html"


# MARK: /channels/
class ChannelListView(ListView):
    """List view for channels."""

    model = Channel
    template_name = "twitch/channel_list.html"
    context_object_name = "channels"
    paginate_by = 200

    def get_queryset(self) -> QuerySet[Channel]:
        """Get queryset of channels.

        Returns:
            QuerySet: Filtered channels.
        """
        search_query: str | None = self.request.GET.get("search")
        return Channel.for_list_view(search_query)

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        """Add additional context data.

        Args:
            **kwargs: Additional arguments.

        Returns:
            dict: Context data.
        """
        context: dict[str, Any] = super().get_context_data(**kwargs)
        search_query: str = self.request.GET.get("search", "").strip()

        # Build pagination info
        query_string: str = urlencode({"search": search_query}) if search_query else ""
        base_url: str = reverse("twitch:channel_list")
        if query_string:
            base_url = f"{base_url}?{query_string}"

        page_obj: Page | None = context.get("page_obj")
        pagination_info: list[dict[str, str]] | None = (
            _build_pagination_info(self.request, page_obj, base_url)
            if isinstance(page_obj, Page)
            else None
        )
        page_number: int = page_obj.number if isinstance(page_obj, Page) else 1
        canonical_url: str = build_canonical_url(base_url, {"page": page_number})

        # CollectionPage schema for channels list
        collection_schema: dict[str, str | dict[str, str | dict[str, str]]] = {
            "@context": "https://schema.org",
            "@type": "CollectionPage",
            "name": "Twitch Channels",
            "description": "List of Twitch channels participating in drop campaigns.",
            "url": build_absolute_uri(canonical_url),
        }

        seo_context: dict[str, Any] = _build_seo_context(
            page_title="Twitch Channels - Drop Campaigns and Rewards",
            page_description=(
                "Browse Twitch channels in our drop archive with campaign history "
                "and rewards. Follow channel activity via RSS feeds or query the "
                "JSON API."
            ),
            seo_meta={
                "page_url": build_absolute_uri(canonical_url),
                "pagination_info": pagination_info,
                "schema_data": collection_schema,
                "breadcrumb_schema": _twitch_breadcrumb([
                    ("Home", "core:dashboard", None),
                    ("Twitch", "twitch:dashboard", None),
                    ("Channels", "twitch:channel_list", None),
                ]),
            },
        )
        context.update(seo_context)
        context["search_query"] = search_query
        return context


# MARK: /channels/<twitch_id>/
class ChannelDetailView(DetailView):
    """Detail view for a channel."""

    model = Channel
    template_name = "twitch/channel_detail.html"
    context_object_name = "channel"
    lookup_field = "twitch_id"

    def get_object(self, queryset: QuerySet[Channel] | None = None) -> Channel:
        """Get the channel object using twitch_id as the primary key lookup.

        Args:
            queryset: Optional queryset to use.

        Returns:
            Channel: The channel object.
        """
        queryset = queryset or Channel.for_detail_view()
        twitch_id: str = str(self.kwargs.get("twitch_id", ""))
        channel: Channel = get_object_or_404(queryset, twitch_id=twitch_id)
        return channel

    def get_context_data(self, **kwargs) -> dict[str, Any]:  # ruff:ignore[too-many-locals]
        """Add additional context data.

        Args:
            **kwargs: Additional arguments.

        Returns:
            dict: Context data with active, upcoming, and expired campaigns.
        """
        context: dict[str, Any] = super().get_context_data(**kwargs)
        channel: Channel = self.object  # pyright: ignore[reportAssignmentType]

        now: datetime.datetime = timezone.now()
        campaigns_list: list[DropCampaign] = list(
            DropCampaign.for_channel_detail(channel),
        )
        active_campaigns, upcoming_campaigns, expired_campaigns = (
            DropCampaign.split_for_channel_detail(campaigns_list, now)
        )
        active_campaigns_pagination = paginate(
            self.request,
            active_campaigns,
            param="active_page",
            per_page=25,
        )
        upcoming_campaigns_pagination = paginate(
            self.request,
            upcoming_campaigns,
            param="upcoming_page",
            per_page=25,
        )
        expired_campaigns_pagination = paginate(
            self.request,
            expired_campaigns,
            param="expired_page",
            per_page=25,
        )

        name: str = channel.preferred_name
        total_campaigns: int = len(campaigns_list)
        description: str = (
            f"{channel.detail_description(total_campaigns)} in our drops archive. "
            "Follow channel drops via RSS or query the free JSON API."
        )

        channel_url: str = build_absolute_uri(
            reverse("twitch:channel_detail", args=[channel.twitch_id]),
        )
        canonical_url: str = build_canonical_url(
            channel_url,
            {
                "active_page": active_campaigns_pagination.page.number,
                "upcoming_page": upcoming_campaigns_pagination.page.number,
                "expired_page": expired_campaigns_pagination.page.number,
            },
        )
        channel_node: dict[str, Any] = {
            "@type": "BroadcastChannel",
            "name": name,
            "description": description,
            "url": channel_url,
            "broadcastChannelId": channel.twitch_id,
            "providerName": "Twitch",
        }
        webpage_node: dict[str, Any] = {
            "@type": "WebPage",
            "url": canonical_url,
            "datePublished": channel.added_at.isoformat(),
            "dateModified": channel.updated_at.isoformat(),
        }
        channel_schema: dict[str, Any] = {
            "@context": "https://schema.org",
            "@graph": [
                channel_node,
                webpage_node,
            ],
        }

        # Breadcrumb schema
        breadcrumb_schema: dict[str, Any] = _twitch_breadcrumb([
            ("Home", "core:dashboard", None),
            ("Twitch", "twitch:dashboard", None),
            ("Channels", "twitch:channel_list", None),
            (name, "twitch:channel_detail", [channel.twitch_id]),
        ])

        seo_context: dict[str, Any] = _build_seo_context(
            page_title=f"{name} - Twitch Drops and Rewards",
            page_description=description,
            seo_meta={
                "page_url": canonical_url,
                "schema_data": channel_schema,
                "breadcrumb_schema": breadcrumb_schema,
                "published_date": channel.added_at.isoformat()
                if channel.added_at
                else None,
                "modified_date": channel.updated_at.isoformat()
                if channel.updated_at
                else None,
            },
        )
        seo_context["discord_embed_buttons"] = embed_buttons(
            ("Watch on Twitch", f"https://www.twitch.tv/{channel.name}"),
            ("All channels", "/twitch/channels/"),
            ("Twitch", "https://www.twitch.tv/drops/campaigns"),
        )

        def _iso(value: datetime.datetime | None) -> str | None:
            """Return an ISO timestamp for JSON output."""
            return value.isoformat() if value else None

        technical_details: dict[str, Any] = {
            "twitch_id": channel.twitch_id,
            "name": channel.name,
            "display_names": channel.names,
            "allowed_campaign_count": channel.allowed_campaign_count,
            "added_at": _iso(channel.added_at),
            "updated_at": _iso(channel.updated_at),
            "campaigns": [
                {
                    "twitch_id": campaign.twitch_id,
                    "name": campaign.name,
                    "clean_name": campaign.clean_name,
                    "start_at": _iso(campaign.start_at),
                    "end_at": _iso(campaign.end_at),
                    "game": {
                        "twitch_id": campaign.game.twitch_id,
                        "name": campaign.game.name,
                        "display_name": campaign.game.display_name,
                    },
                }
                for campaign in campaigns_list
            ],
        }

        context.update({
            "active_campaigns": active_campaigns,
            "upcoming_campaigns": upcoming_campaigns,
            "expired_campaigns": expired_campaigns,
            "active_campaigns_pagination": active_campaigns_pagination,
            "upcoming_campaigns_pagination": upcoming_campaigns_pagination,
            "expired_campaigns_pagination": expired_campaigns_pagination,
            "now": now,
            "selected_tab": _selected_tab(
                self.request,
                default="campaign",
                allowed=frozenset({"campaign", "history", "json"}),
            ),
            "technical_details_json": json.dumps(
                technical_details,
                indent=2,
                ensure_ascii=False,
            ),
            **seo_context,
        })

        return context


# MARK: /benefits/
def benefit_list_view(request: HttpRequest) -> HttpResponse:  # ruff:ignore[too-many-locals]
    """List Twitch drop benefits with campaign and drop counts.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered benefit list page.
    """
    search_query: str = (request.GET.get("search") or "").strip()
    sort: str = (request.GET.get("sort") or "created").strip()
    sort_order: dict[str, tuple[str, ...]] = {
        "campaigns": ("-campaign_count", "name"),
        "drops": ("-drop_count", "name"),
        "name": ("name",),
        "created": ("-created_at", "name"),
    }
    if sort not in sort_order:
        sort = "created"
    per_page: int = 200
    queryset: QuerySet[DropBenefit] = DropBenefit.with_facepunch_video().annotate(
        campaign_count=Count("drops__campaign", distinct=True),
        drop_count=Count("drops", distinct=True),
    )
    if search_query:
        queryset = queryset.filter(
            Q(name__icontains=search_query)
            | Q(twitch_id__icontains=search_query)
            | Q(distribution_type__icontains=search_query),
        )
    queryset = queryset.order_by(*sort_order[sort])

    paginator: Paginator[DropBenefit] = Paginator(queryset, per_page)
    page: str | Literal[1] = request.GET.get("page") or 1
    try:
        benefits: Page[DropBenefit] = paginator.page(page)
    except PageNotAnInteger:
        benefits = paginator.page(1)
    except EmptyPage:
        benefits = paginator.page(paginator.num_pages)

    base_url: str = reverse("twitch:benefit_list")
    query_params: dict[str, str] = {
        key: value
        for key, value in (
            ("search", search_query),
            ("sort", sort if sort != "created" else ""),
        )
        if value
    }
    if query_params:
        base_url += "?" + urlencode(query_params)
    pagination_info: list[dict[str, str]] | None = _build_pagination_info(
        request,
        benefits,
        base_url,
    )
    canonical_url: str = build_canonical_url(base_url, {"page": benefits.number})

    title: str = "Twitch Drop Benefits - Rewards Archive"
    description: str = (
        "Browse every reward offered by Twitch drop campaigns in our archive, "
        "including emotes, badges, skins, and in-game items. See which campaigns "
        "shared each benefit and open its full reward history."
    )
    benefit_page_image: str = next(
        (benefit.image_best_url for benefit in benefits if benefit.image_best_url),
        "",
    )
    benefit_image_object: dict[str, Any] | None = (
        build_image_object(benefit_page_image, "Twitch", "https://www.twitch.tv/")
        if benefit_page_image
        else None
    )
    collection_schema: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": title,
        "description": description,
        "url": build_absolute_uri(canonical_url),
    }
    if benefit_image_object:
        collection_schema["image"] = benefit_image_object
        collection_schema["primaryImageOfPage"] = benefit_image_object
    seo_context: dict[str, Any] = _build_seo_context(
        page_title=title,
        page_description=description,
        seo_meta={
            "page_url": build_absolute_uri(canonical_url),
            "page_image": build_absolute_uri(benefit_page_image)
            if benefit_page_image
            else None,
            "pagination_info": pagination_info,
            "schema_data": collection_schema,
            "breadcrumb_schema": _twitch_breadcrumb([
                ("Home", "core:dashboard", None),
                ("Twitch", "twitch:dashboard", None),
                ("Benefits", "twitch:benefit_list", None),
            ]),
        },
    )
    context: dict[str, Any] = {
        "benefits": benefits,
        "benefit_count": paginator.count,
        "search_query": search_query,
        "selected_sort": sort,
        **seo_context,
    }
    return render(request, "twitch/benefit_list.html", context)


# MARK: /benefits/<twitch_id>/
def benefit_detail_view(  # ruff:ignore[too-many-locals, too-many-statements]
    request: HttpRequest,
    twitch_id: str,
) -> HttpResponse:
    """Show a benefit and every campaign/drop it has appeared in.

    Args:
        request: The HTTP request.
        twitch_id: The Twitch ID of the benefit.

    Returns:
        HttpResponse: The rendered benefit detail page.

    Raises:
        Http404: If the benefit is not found.
    """
    try:
        benefit: DropBenefit = (
            DropBenefit
            .with_facepunch_video()
            .select_related("game")
            .get(
                twitch_id=twitch_id,
            )
        )
    except DropBenefit.DoesNotExist as exc:
        msg = "No benefit found matching the query"
        raise Http404(msg) from exc

    edges: list[DropBenefitEdge] = list(
        DropBenefitEdge.objects
        .filter(benefit=benefit)
        .select_related(
            "drop",
            "drop__campaign",
            "drop__campaign__game",
        )
        .order_by("-drop__campaign__start_at", "drop__start_at"),
    )

    now: datetime.datetime = timezone.now()
    campaign_entries_by_id: dict[int, dict[str, Any]] = {}
    next_ending_offer: dict[str, Any] | None = None
    for edge in edges:
        drop: TimeBasedDrop = edge.drop
        campaign: DropCampaign = drop.campaign
        start_at: datetime.datetime | None = drop.start_at or campaign.start_at
        end_at: datetime.datetime | None = drop.end_at or campaign.end_at
        status: str = ""
        if end_at and end_at < now:
            status = "ended"
        elif start_at and start_at > now:
            status = "upcoming"
        elif start_at and end_at:
            status = "available"
        entry: dict[str, Any] = campaign_entries_by_id.setdefault(
            int(campaign.pk),
            {
                "campaign": campaign,
                "drops": [],
                "available": False,
            },
        )
        offer: dict[str, Any] = {
            "drop": drop,
            "entitlement_limit": edge.entitlement_limit,
            "start_at": start_at,
            "end_at": end_at,
            "status": status,
        }
        entry["drops"].append(offer)
        if status == "available":
            entry["available"] = True
            if end_at and (
                next_ending_offer is None or end_at < next_ending_offer["end_at"]
            ):
                next_ending_offer = offer
    campaign_entries: list[dict[str, Any]] = list(campaign_entries_by_id.values())
    for entry in campaign_entries:
        statuses: set[str] = {offer["status"] for offer in entry["drops"]}
        if entry["available"]:
            entry["group"] = "Active campaigns"
        elif "upcoming" in statuses:
            entry["group"] = "Upcoming campaigns"
        elif statuses == {"ended"}:
            entry["group"] = "Past campaigns"
        else:
            entry["group"] = "Campaigns with unconfirmed dates"
    campaign_groups: tuple[str, ...] = (
        "Active campaigns",
        "Upcoming campaigns",
        "Past campaigns",
        "Campaigns with unconfirmed dates",
    )
    campaign_entries.sort(key=lambda entry: campaign_groups.index(entry["group"]))
    campaign_count: int = len(campaign_entries)
    drop_count: int = len(edges)
    available_campaign_count: int = sum(
        entry["available"] for entry in campaign_entries
    )

    games: dict[int, Game] = {
        entry["campaign"].game_id: entry["campaign"].game for entry in campaign_entries
    }
    game: Game | None = (
        next(iter(games.values()))
        if len(games) == 1
        else benefit.game
        if not games
        else None
    )
    subscription_counts: set[int] = {edge.drop.required_subs for edge in edges}
    required_subs: int = (
        next(iter(subscription_counts)) if len(subscription_counts) == 1 else 0
    )
    game_name: str = game.get_game_name if game else ""
    benefit_description: str = f"{benefit.name} is a Twitch Drop"
    if game_name:
        benefit_description += f" for {game_name}"
    benefit_description += "."
    if required_subs:
        benefit_description += f" Requires {required_subs} subscription{'s' if required_subs != 1 else ''}."
    if campaign_count:
        benefit_description += (
            f" See dates and eligibility for {campaign_count} linked "
            f"campaign{'s' if campaign_count != 1 else ''}."
        )
    benefit_url: str = build_absolute_uri(
        reverse("twitch:benefit_detail", args=[benefit.twitch_id]),
    )
    campaign_entries_pagination = paginate(
        request,
        campaign_entries,
        param="page",
        per_page=25,
    )
    canonical_url: str = build_canonical_url(
        benefit_url,
        {"page": campaign_entries_pagination.page.number},
    )
    benefit_image_url: str = (
        build_absolute_uri(benefit.image_best_url) if benefit.image_best_url else ""
    )
    benefit_image_width: int | None = None
    benefit_image_height: int | None = None
    if benefit.image_file:
        benefit_image_width = benefit.image_width
        benefit_image_height = benefit.image_height

    benefit_image_object: dict[str, Any] | None = (
        build_image_object(benefit_image_url, "Twitch", "https://www.twitch.tv/")
        if benefit_image_url
        else None
    )
    seo_context: dict[str, Any] = _build_seo_context(
        page_title=f"{benefit.name} - {game_name + ' ' if game_name else ''}Twitch Drop",
        page_description=benefit_description,
        seo_meta={
            "page_url": canonical_url,
            "page_image": benefit_image_url,
            "page_image_width": benefit_image_width,
            "page_image_height": benefit_image_height,
            "schema_data": _webpage_schema(
                benefit.name,
                benefit_description,
                canonical_url,
                image=benefit_image_object,
            ),
            "breadcrumb_schema": _twitch_breadcrumb([
                ("Home", "core:dashboard", None),
                ("Twitch", "twitch:dashboard", None),
                ("Benefits", "twitch:benefit_list", None),
                (benefit.name, "twitch:benefit_detail", [benefit.twitch_id]),
            ]),
            "published_date": benefit.added_at.isoformat(),
            "modified_date": benefit.updated_at.isoformat(),
        },
    )

    context: dict[str, Any] = {
        "benefit": benefit,
        "facepunch_snapshots": recent_captures(benefit.facepunch_snapshots, [benefit]),
        "overwatch_snapshots": recent_overwatch_captures(benefit.overwatch_snapshots),
        "publisher_snapshots": PublisherSnapshot.objects
        .filter(assets__twitch_benefits=benefit)
        .only(
            "title",
            "captured_at",
            "locale",
        )
        .distinct()[:3],
        "campaign_entries": campaign_entries,
        "campaign_entries_pagination": campaign_entries_pagination,
        "campaign_count": campaign_count,
        "drop_count": drop_count,
        "game": game,
        "available_campaign_count": available_campaign_count,
        "next_ending_offer": next_ending_offer,
        "required_subs": required_subs,
        **seo_context,
    }
    return render(request, "twitch/benefit_detail.html", context)


# MARK: /reward/<twitch_id>/
def reward_detail_view(  # ruff:ignore[too-many-locals, too-many-statements]
    request: HttpRequest,
    twitch_id: str,
) -> HttpResponse:
    """Show an individual reward, its campaign, and eligibility groups.

    Args:
        request: The HTTP request.
        twitch_id: The Twitch ID of the reward.

    Returns:
        HttpResponse: The rendered reward detail page.

    Raises:
        Http404: If the reward is not found.
    """
    try:
        reward: Reward = (
            Reward.objects
            .select_related("reward_campaign", "reward_campaign__game")
            .prefetch_related(
                "reward_groups__categories",
                "reward_groups__reward_campaign",
            )
            .get(twitch_id=twitch_id)
        )
    except Reward.DoesNotExist as exc:
        msg = "No reward found matching the query"
        raise Http404(msg) from exc

    reward_campaign: RewardCampaign = reward.reward_campaign

    group_entries: list[dict[str, Any]] = []
    merged_groups: dict[tuple[Any, ...], dict[str, Any]] = {}
    for group in reward.reward_groups.all():
        categories = list(group.categories.all())
        category_ids = tuple(sorted(category.twitch_id for category in categories))
        merge_key = (
            group.reward_campaign_id,
            group.required_minutes or 0,
            group.required_subs or 0,
            group.required_events or 0,
            group.required_turbo_subs or 0,
            group.repeat_every_hours,
            group.repeat_times,
            category_ids,
        )
        if merge_key in merged_groups:
            continue
        entry = {
            "group": group,
            "campaign": group.reward_campaign,
            "requirement_description": _describe_reward_requirement(
                required_minutes=group.required_minutes,
                required_subs=group.required_subs,
                required_events=group.required_events,
                required_turbo_subs=group.required_turbo_subs,
                repeat_every_hours=group.repeat_every_hours,
                repeat_times=group.repeat_times,
            ),
            "categories": categories,
            "sort_key": (
                0 if group.required_minutes else 1,
                group.required_minutes or 0,
                group.required_subs or 0,
                group.required_events or 0,
                group.required_turbo_subs or 0,
                group.repeat_every_hours or 0,
                group.repeat_times or 0,
            ),
        }
        merged_groups[merge_key] = entry
        group_entries.append(entry)

    group_entries.sort(key=operator.itemgetter("sort_key"))
    for entry in group_entries:
        entry["show_campaign"] = entry["group"].reward_campaign_id != reward_campaign.pk

    shared_categories: list[Game] = []
    if group_entries:
        first_category_ids = {
            category.twitch_id for category in group_entries[0]["categories"]
        }
        if first_category_ids and all(
            {category.twitch_id for category in entry["categories"]}
            == first_category_ids
            for entry in group_entries
        ):
            shared_categories = group_entries[0]["categories"]
    show_shared_categories: bool = bool(shared_categories) and not (
        len(shared_categories) == 1
        and reward_campaign.game is not None
        and shared_categories[0].twitch_id == reward_campaign.game.twitch_id
    )

    external_link_groups = _group_external_links((
        (reward.redemption_url, "redeem"),
        (reward_campaign.about_url, "about"),
        (reward_campaign.external_url, "more info"),
    ))

    now: datetime.datetime = timezone.now()
    starts_at: datetime.datetime | None = reward_campaign.starts_at
    deadline: datetime.datetime | None = (
        reward.earnable_until or reward_campaign.ends_at
    )
    if deadline and deadline < now:
        status: str = "past"
    elif starts_at and starts_at > now:
        status = "upcoming"
    elif starts_at and deadline:
        status = "active"
    else:
        status = ""

    single_requirement: str = ""
    watch_channel: str = ""
    if len(group_entries) == 1 and not group_entries[0]["show_campaign"]:
        group: RewardCampaignGroup = group_entries[0]["group"]
        if any((
            group.required_minutes,
            group.required_subs,
            group.required_events,
            group.required_turbo_subs,
        )):
            single_requirement = group_entries[0]["requirement_description"]
        if group.required_minutes and not any((
            group.required_subs,
            group.required_events,
            group.required_turbo_subs,
        )):
            channel_mentions = re.findall(
                r"\bwatch\s+(\d+)\s+minutes?\s+of\s+/([a-z0-9_]{2,25})\s+streaming\b",
                reward_campaign.summary,
                flags=re.IGNORECASE,
            )
            if (
                len(channel_mentions) == 1
                and int(channel_mentions[0][0]) == group.required_minutes
            ):
                watch_channel = channel_mentions[0][1]

    game_name: str = reward_campaign.game.get_game_name if reward_campaign.game else ""
    reward_title: str = (
        f"{reward.name} - {game_name + ' ' if game_name else ''}Twitch Reward"
    )
    campaign_label: str = reward_campaign.name
    if reward.name.casefold() == campaign_label.casefold():
        campaign_label = f"{campaign_label} campaign"
    reward_description: str = f"{reward.name} is a Twitch reward"
    if game_name:
        reward_description += f" for {game_name}"
    elif reward.name.casefold() != reward_campaign.name.casefold():
        reward_description += f" from {reward_campaign.name}"
    reward_description += "."
    if single_requirement and status != "past":
        reward_description += f" {single_requirement}"
        if watch_channel:
            reward_description += f" on {watch_channel}"
        reward_description += "."
    if deadline:
        deadline_label: str = "Ended" if status == "past" else "Available until"
        reward_description += (
            f" {deadline_label} {deadline:%b} {deadline.day}, {deadline.year}."
        )
    if len(reward_description) < 120:
        reward_description += " Check eligibility and redemption details."
    reward_url: str = build_absolute_uri(
        reverse("twitch:reward_detail", args=[reward.twitch_id]),
    )
    reward_image_url: str = (
        build_absolute_uri(reward.image_best_url) if reward.image_best_url else ""
    )
    reward_image_width: int | None = None
    reward_image_height: int | None = None
    if reward.image_file:
        reward_image_width = reward.image_width
        reward_image_height = reward.image_height
    reward_image_object: dict[str, Any] | None = (
        build_image_object(reward_image_url, "Twitch", "https://www.twitch.tv/")
        if reward_image_url
        else None
    )
    seo_context: dict[str, Any] = _build_seo_context(
        page_title=reward_title,
        page_description=reward_description,
        seo_meta={
            "page_url": reward_url,
            "page_image": reward_image_url,
            "page_image_width": reward_image_width,
            "page_image_height": reward_image_height,
            "schema_data": _webpage_schema(
                reward.name,
                reward_description,
                reward_url,
                image=reward_image_object,
            ),
            "breadcrumb_schema": _twitch_breadcrumb([
                ("Home", "core:dashboard", None),
                ("Twitch", "twitch:dashboard", None),
                ("Reward Campaigns", "twitch:reward_campaign_list", None),
                (
                    campaign_label,
                    "twitch:reward_campaign_detail",
                    [reward_campaign.twitch_id],
                ),
                (reward.name, "twitch:reward_detail", [reward.twitch_id]),
            ]),
            "published_date": reward.added_at.isoformat(),
            "modified_date": reward.updated_at.isoformat(),
        },
    )

    context: dict[str, Any] = {
        "reward": reward,
        "reward_campaign": reward_campaign,
        "group_entries": group_entries,
        "shared_categories": shared_categories,
        "show_shared_categories": show_shared_categories,
        "campaign_label": campaign_label,
        "single_requirement": single_requirement,
        "watch_channel": watch_channel,
        "deadline": deadline,
        "status": status,
        "external_link_groups": external_link_groups,
        "source_site_name": _external_source_name(reward_campaign.web_url),
        **seo_context,
    }
    return render(request, "twitch/reward_detail.html", context)


# MARK: /badges/
def badge_list_view(request: HttpRequest) -> HttpResponse:
    """List view for chat badge sets.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered badge list page.
    """
    badge_data: list[dict[str, Any]] = [
        {
            "set": badge_set,
            "badges": list(badge_set.badges.all()),  # pyright: ignore[reportAttributeAccessIssue]
        }
        for badge_set in ChatBadgeSet.for_list_view()
    ]

    # CollectionPage schema for badges list
    collection_schema: dict[str, str] = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": "Twitch chat badges",
        "description": "List of Twitch chat badges awarded through drop campaigns.",
        "url": build_absolute_uri(reverse("twitch:badge_list")),
    }

    seo_context: dict[str, Any] = _build_seo_context(
        page_title="Twitch Chat Badges - Drop Rewards Archive",
        page_description=(
            "Browse Twitch chat badges awarded through drop campaigns in our "
            "archive. Follow new badge rewards via RSS or query the JSON API."
        ),
        seo_meta={
            "page_url": build_absolute_uri(reverse("twitch:badge_list")),
            "schema_data": collection_schema,
            "breadcrumb_schema": _twitch_breadcrumb([
                ("Home", "core:dashboard", None),
                ("Twitch", "twitch:dashboard", None),
                ("Badges", "twitch:badge_list", None),
            ]),
        },
    )
    context: dict[str, Any] = {
        "badge_data": badge_data,
        "total_badges": sum(len(item["badges"]) for item in badge_data),
        **seo_context,
    }

    return render(request, "twitch/badge_list.html", context)


# MARK: /badges/<set_id>/
def badge_set_detail_view(request: HttpRequest, set_id: str) -> HttpResponse:
    """Detail view for a specific badge set.

    Args:
        request: The HTTP request.
        set_id: The ID of the badge set.

    Returns:
        HttpResponse: The rendered badge set detail page.

    Raises:
        Http404: If the badge set is not found.
    """
    try:
        badge_set: ChatBadgeSet = ChatBadgeSet.for_detail_view(set_id)
    except ChatBadgeSet.DoesNotExist as exc:
        msg = "No badge set found matching the query"
        raise Http404(msg) from exc

    # Sort badges treating pure-numeric badge_ids as integers, strings alphabetically after
    badges: list[ChatBadge] = sorted(
        badge_set.badges.all(),  # pyright: ignore[reportAttributeAccessIssue]
        key=lambda b: (0, int(b.badge_id)) if b.badge_id.isdigit() else (1, b.badge_id),
    )

    # Batch-fetch award campaigns for all badge titles (2 queries regardless of badge count)
    award_map: dict[str, list[DropCampaign]] = ChatBadge.award_campaigns_by_title(
        [b.title for b in badges],
    )
    for badge in badges:
        badge.award_campaigns = award_map.get(badge.title, [])  # pyright: ignore[reportAttributeAccessIssue]

    badge_set_name: str = badge_set.set_id
    badge_count: int = len(badges)
    badge_set_description: str = (
        f"Twitch chat badge set {badge_set_name} with {badge_count} "
        f"badge{'s' if badge_count != 1 else ''} awarded through drops in our "
        "archive. Follow new badges via RSS or query the JSON API."
    )

    badge_set_url: str = build_absolute_uri(
        reverse("twitch:badge_set_detail", args=[badge_set.set_id]),
    )
    badge_page_image: str = next(
        (badge.image_url_4x for badge in badges if badge.image_url_4x),
        "",
    )
    badge_image_object: dict[str, Any] | None = (
        build_image_object(badge_page_image, "Twitch", "https://www.twitch.tv/")
        if badge_page_image
        else None
    )
    badge_schema: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "ItemList",
        "name": badge_set_name,
        "description": badge_set_description,
        "url": badge_set_url,
    }
    if badge_image_object:
        badge_schema["image"] = badge_image_object

    seo_context: dict[str, Any] = _build_seo_context(
        page_title=f"{badge_set_name} - Twitch Chat Badge Set",
        page_description=badge_set_description,
        seo_meta={
            "page_url": badge_set_url,
            "page_image": build_absolute_uri(badge_page_image)
            if badge_page_image
            else None,
            "schema_data": badge_schema,
            "breadcrumb_schema": _twitch_breadcrumb([
                ("Home", "core:dashboard", None),
                ("Twitch", "twitch:dashboard", None),
                ("Badges", "twitch:badge_list", None),
                (
                    badge_set_name,
                    "twitch:badge_set_detail",
                    [badge_set.set_id],
                ),
            ]),
        },
    )
    context: dict[str, Any] = {
        "badge_set": badge_set,
        "badges": badges,
        "has_rarity": any(badge.availability_rarity for badge in badges),
        **seo_context,
    }

    return render(request, "twitch/badge_set_detail.html", context)


# MARK: Export Views
def export_campaigns_csv(request: HttpRequest) -> HttpResponse:
    """Export drop campaigns to CSV format.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: CSV file response.
    """
    # Get filters from query parameters
    game_filter: str | None = request.GET.get("game")
    status_filter: str | None = request.GET.get("status")

    queryset: QuerySet[DropCampaign] = DropCampaign.objects.all()

    if game_filter:
        queryset = queryset.filter(game__twitch_id=game_filter)

    queryset = queryset.prefetch_related("game__owners").order_by("-start_at")

    now: datetime.datetime = timezone.now()
    if status_filter == "active":
        queryset = queryset.filter(start_at__lte=now, end_at__gte=now)
    elif status_filter == "upcoming":
        queryset = queryset.filter(start_at__gt=now)
    elif status_filter == "expired":
        queryset = queryset.filter(end_at__lt=now)

    # Create CSV response
    response: HttpResponse = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = "attachment; filename=campaigns.csv"

    writer = csv.writer(response)
    writer.writerow([
        "Twitch ID",
        "Name",
        "Description",
        "Game",
        "Status",
        "Start Date",
        "End Date",
        "Details URL",
        "Created At",
        "Updated At",
    ])

    for campaign in queryset:
        # Determine campaign status
        if campaign.start_at and campaign.end_at:
            if campaign.start_at <= now <= campaign.end_at:
                status: str = "Active"
            elif campaign.start_at > now:
                status: str = "Upcoming"
            else:
                status: str = "Expired"
        else:
            status: str = "Unknown"

        writer.writerow([
            campaign.twitch_id,
            campaign.name,
            campaign.description or "",
            campaign.game.name if campaign.game else "",
            status,
            campaign.start_at.isoformat() if campaign.start_at else "",
            campaign.end_at.isoformat() if campaign.end_at else "",
            campaign.details_url,
            campaign.added_at.isoformat() if campaign.added_at else "",
            campaign.updated_at.isoformat() if campaign.updated_at else "",
        ])

    return response


def export_campaigns_json(request: HttpRequest) -> HttpResponse:
    """Export drop campaigns to JSON format.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: JSON file response.
    """
    # Get filters from query parameters
    game_filter: str | None = request.GET.get("game")
    status_filter: str | None = request.GET.get("status")

    queryset: QuerySet[DropCampaign] = DropCampaign.objects.all()

    if game_filter:
        queryset = queryset.filter(game__twitch_id=game_filter)

    queryset = queryset.prefetch_related("game__owners").order_by("-start_at")

    now: datetime.datetime = timezone.now()
    if status_filter == "active":
        queryset = queryset.filter(start_at__lte=now, end_at__gte=now)
    elif status_filter == "upcoming":
        queryset = queryset.filter(start_at__gt=now)
    elif status_filter == "expired":
        queryset = queryset.filter(end_at__lt=now)

    # Build data list
    campaigns_data: list[dict[str, Any]] = []
    for campaign in queryset:
        # Determine campaign status
        if campaign.start_at and campaign.end_at:
            if campaign.start_at <= now <= campaign.end_at:
                status: str = "Active"
            elif campaign.start_at > now:
                status: str = "Upcoming"
            else:
                status: str = "Expired"
        else:
            status: str = "Unknown"

        campaigns_data.append({
            "twitch_id": campaign.twitch_id,
            "name": campaign.name,
            "description": campaign.description,
            "game": campaign.game.name if campaign.game else None,
            "game_twitch_id": campaign.game.twitch_id if campaign.game else None,
            "status": status,
            "start_at": campaign.start_at.isoformat() if campaign.start_at else None,
            "end_at": campaign.end_at.isoformat() if campaign.end_at else None,
            "details_url": campaign.details_url,
            "account_link_url": campaign.account_link_url,
            "added_at": campaign.added_at.isoformat() if campaign.added_at else None,
            "updated_at": campaign.updated_at.isoformat(),
        })

    # Create JSON response
    response = HttpResponse(
        json.dumps(campaigns_data, indent=2),
        content_type="application/json",
    )
    response["Content-Disposition"] = "attachment; filename=campaigns.json"

    return response


def export_games_csv(request: HttpRequest) -> HttpResponse:
    """Export games to CSV format.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: CSV file response.
    """
    queryset: QuerySet[Game] = Game.objects.all().order_by("display_name")

    # Create CSV response
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = "attachment; filename=games.csv"

    writer = csv.writer(response)
    writer.writerow([
        "Twitch ID",
        "Name",
        "Display Name",
        "Slug",
        "Box Art URL",
        "Added At",
        "Updated At",
    ])

    for game in queryset:
        writer.writerow([
            game.twitch_id,
            game.name,
            game.display_name,
            game.slug,
            game.box_art_best_url,
            game.added_at.isoformat() if game.added_at else "",
            game.updated_at.isoformat() if game.updated_at else "",
        ])

    return response


def export_games_json(request: HttpRequest) -> HttpResponse:
    """Export games to JSON format.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: JSON file response.
    """
    queryset: QuerySet[Game] = Game.objects.all().order_by("display_name")

    # Build data list
    games_data: list[dict[str, Any]] = [
        {
            "twitch_id": game.twitch_id,
            "name": game.name,
            "display_name": game.display_name,
            "slug": game.slug,
            "box_art_url": game.box_art_best_url,
            "added_at": game.added_at.isoformat() if game.added_at else None,
            "updated_at": game.updated_at.isoformat() if game.updated_at else None,
        }
        for game in queryset
    ]

    # Create JSON response
    response = HttpResponse(
        json.dumps(games_data, indent=2),
        content_type="application/json",
    )
    response["Content-Disposition"] = "attachment; filename=games.json"

    return response


def export_organizations_csv(request: HttpRequest) -> HttpResponse:
    """Export organizations to CSV format.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: CSV file response.
    """
    queryset: QuerySet[Organization] = Organization.objects.all().order_by("name")

    # Create CSV response
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = "attachment; filename=organizations.csv"

    writer = csv.writer(response)
    writer.writerow(["Twitch ID", "Name", "Added At", "Updated At"])

    for org in queryset:
        writer.writerow([
            org.twitch_id,
            org.name,
            org.added_at.isoformat() if org.added_at else "",
            org.updated_at.isoformat() if org.updated_at else "",
        ])

    return response


def export_organizations_json(request: HttpRequest) -> HttpResponse:
    """Export organizations to JSON format.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: JSON file response.
    """
    queryset: QuerySet[Organization] = Organization.objects.all().order_by("name")

    # Build data list
    orgs_data: list[dict[str, Any]] = [
        {
            "twitch_id": org.twitch_id,
            "name": org.name,
            "added_at": org.added_at.isoformat() if org.added_at else None,
            "updated_at": org.updated_at.isoformat() if org.updated_at else None,
        }
        for org in queryset
    ]

    # Create JSON response
    response = HttpResponse(
        json.dumps(orgs_data, indent=2),
        content_type="application/json",
    )
    response["Content-Disposition"] = "attachment; filename=organizations.json"

    return response


# MARK: /sitewide/
def sitewide_rewards_view(request: HttpRequest) -> HttpResponse:
    """View to display all site-wide reward campaigns.

    Site-wide reward campaigns have is_sitewide=True and no specific game.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered site-wide rewards page.
    """
    now: datetime.datetime = timezone.now()

    # Fetch all reward campaigns that are site-wide
    sitewide_campaigns: QuerySet[RewardCampaign] = (
        RewardCampaign.objects
        .filter(is_sitewide=True)
        .select_related("game")
        .prefetch_related("rewards")
        .order_by("-starts_at")
    )

    # Split into active, upcoming, expired
    active_campaigns: list[RewardCampaign] = []
    upcoming_campaigns: list[RewardCampaign] = []
    expired_campaigns: list[RewardCampaign] = []

    for campaign in sitewide_campaigns:
        if campaign.starts_at is None or campaign.ends_at is None:
            continue
        if campaign.starts_at <= now <= campaign.ends_at:
            active_campaigns.append(campaign)
        elif campaign.starts_at > now:
            upcoming_campaigns.append(campaign)
        elif campaign.ends_at < now:
            expired_campaigns.append(campaign)

    title: str = "Twitch Site-wide Rewards and Bonuses"
    description: str = (
        "Explore Twitch site-wide reward campaigns in our archive, active and "
        "expired. Follow new bonuses via RSS feeds or query every reward with "
        "the JSON API."
    )

    url: str = build_absolute_uri(reverse("twitch:sitewide_rewards"))

    # CollectionPage schema
    collection_schema: dict[str, str] = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": title,
        "description": description,
        "url": url,
    }

    # Breadcrumb schema
    breadcrumb_schema: dict[str, Any] = _twitch_breadcrumb([
        ("Home", "core:dashboard", None),
        ("Twitch", "twitch:dashboard", None),
        ("Reward Campaigns", "twitch:reward_campaign_list", None),
        (title, "twitch:sitewide_rewards", None),
    ])

    seo_context: dict[str, Any] = _build_seo_context(
        page_title=title,
        page_description=description,
        seo_meta={
            "page_url": url,
            "schema_data": collection_schema,
            "breadcrumb_schema": breadcrumb_schema,
            "feed_links": [
                _feed_link("sitewide_reward_feed", "Site-wide rewards (RSS)"),
                _feed_link("sitewide_reward_feed_atom", "Site-wide rewards (Atom)"),
            ],
        },
    )
    context: dict[str, Any] = {
        "active_campaigns": active_campaigns,
        "upcoming_campaigns": upcoming_campaigns,
        "expired_campaigns": expired_campaigns,
        "now": now,
        **seo_context,
    }

    return render(request, "twitch/sitewide_rewards.html", context)


# MARK: /rewards/no-game/
def game_less_rewards_view(request: HttpRequest) -> HttpResponse:
    """View to display all reward campaigns with no game linked.

    Includes both site-wide (is_sitewide=True) and brand-specific campaigns
    that don't have a Twitch game associated with them.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered game-less rewards page.
    """
    now: datetime.datetime = timezone.now()

    # Fetch all reward campaigns without a game
    campaigns: QuerySet[RewardCampaign] = (
        RewardCampaign.objects
        .filter(game__isnull=True)
        .select_related("game")
        .prefetch_related("rewards")
        .order_by("-starts_at")
    )

    # Split into active, upcoming, expired
    active_campaigns: list[RewardCampaign] = []
    upcoming_campaigns: list[RewardCampaign] = []
    expired_campaigns: list[RewardCampaign] = []

    for campaign in campaigns:
        if campaign.starts_at is None or campaign.ends_at is None:
            continue
        if campaign.starts_at <= now <= campaign.ends_at:
            active_campaigns.append(campaign)
        elif campaign.starts_at > now:
            upcoming_campaigns.append(campaign)
        elif campaign.ends_at < now:
            expired_campaigns.append(campaign)

    title: str = "Twitch Brand Rewards and Site-wide Drops"
    description: str = (
        "Browse Twitch brand and site-wide reward campaigns in our archive, with no "
        "linked game. Follow new offers via RSS feeds or query the free JSON API."
    )

    url: str = build_absolute_uri(reverse("twitch:game_less_rewards"))

    # CollectionPage schema
    collection_schema: dict[str, str] = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": title,
        "description": description,
        "url": url,
    }

    # Breadcrumb schema
    breadcrumb_schema: dict[str, Any] = _twitch_breadcrumb([
        ("Home", "core:dashboard", None),
        ("Twitch", "twitch:dashboard", None),
        ("Reward Campaigns", "twitch:reward_campaign_list", None),
        (title, "twitch:game_less_rewards", None),
    ])

    seo_context: dict[str, Any] = _build_seo_context(
        page_title=title,
        page_description=description,
        seo_meta={
            "page_url": url,
            "schema_data": collection_schema,
            "breadcrumb_schema": breadcrumb_schema,
            "feed_links": [
                _feed_link("game_less_reward_feed", "Brand rewards (RSS)"),
                _feed_link("game_less_reward_feed_atom", "Brand rewards (Atom)"),
            ],
        },
    )
    context: dict[str, Any] = {
        "active_campaigns": active_campaigns,
        "upcoming_campaigns": upcoming_campaigns,
        "expired_campaigns": expired_campaigns,
        "now": now,
        **seo_context,
    }

    return render(request, "twitch/game_less_rewards.html", context)


# MARK: History
def _history_cursor(request: HttpRequest) -> tuple[str | None, str]:
    """Return the requested cursor and direction.

    Args:
        request: The HTTP request.

    Returns:
        Tuple of cursor string (or None) and direction.
    """
    older: str | None = request.GET.get("older")
    newer: str | None = request.GET.get("newer")
    if older:
        return older, "older"
    if newer:
        return newer, "newer"
    return None, "older"


def _paginate_history(
    request: HttpRequest,
    *,
    model_filter: str = "",
    action_filter: str = "",
    q: str = "",
    since: datetime.datetime | None = None,
    querysets: list[QuerySet] | None = None,
) -> tuple[HistoryPage, list[dict[str, Any]]]:
    """Build a materialized history page and presentation rows.

    Args:
        request: The HTTP request.
        model_filter: Optional model filter for global pages.
        action_filter: Optional action filter for global pages.
        q: Optional search string for global pages.
        since: Optional lower time bound for global pages.
        querysets: Per-model querysets for entity pages.

    Returns:
        Tuple of the history page and rendered event rows.
    """
    history_page_size = 100
    page: HistoryPage
    cursor: str | None
    direction: str
    cursor, direction = _history_cursor(request)
    if querysets is not None:
        page = history_page_for_querysets(
            querysets,
            cursor=cursor,
            direction=direction,
            per_page=history_page_size,
        )
    else:
        page = history_page(
            model_filter=model_filter,
            action_filter=action_filter,
            q=q,
            since=since,
            cursor=cursor,
            direction=direction,
            per_page=history_page_size,
        )
    return page, build_event_rows(page.rows)


def _history_since(period: str) -> datetime.datetime | None:
    history_period_days: dict[str, int] = {
        "24h": 1,
        "7d": 7,
        "30d": 30,
        "90d": 90,
    }
    days: int | None = history_period_days.get(period)
    if days is None:
        return None
    return timezone.now() - datetime.timedelta(days=days)


def _history_pagination_context(
    request: HttpRequest,
    page: HistoryPage,
    *,
    base_url: str,
) -> dict[str, Any]:
    """Build cursor pagination context for a history page.

    Args:
        request: The HTTP request.
        page: Materialized history page.
        base_url: Base URL preserving current filters.

    Returns:
        Template pagination context.
    """
    return {
        "history_base_url": base_url,
        "page_join": "&" if "?" in base_url else "?",
        "older_cursor": page.older_cursor,
        "newer_cursor": page.newer_cursor,
    }


def history_view(request: HttpRequest) -> HttpResponse:
    """Display the global SteamDB-style history browser.

    Args:
        request: The HTTP request.

    Returns:
        Rendered global history page.
    """
    model_filter: str = request.GET.get("model", "")
    action_filter: str = request.GET.get("action", "")
    period: str = request.GET.get("period", "7d")
    search: str = request.GET.get("q", "").strip()

    page, rows = _paginate_history(
        request,
        model_filter=model_filter,
        action_filter=action_filter,
        q=search,
        since=_history_since(period),
    )

    base_url: str = "/twitch/history/"
    query_params: dict[str, str] = {
        key: value
        for key, value in (
            ("model", model_filter),
            ("action", action_filter),
            ("period", period),
            ("q", search),
        )
        if value
    }
    if query_params:
        base_url += "?" + urlencode(query_params)

    model_options: list[dict[str, str]] = [
        {"value": value, "label": label} for value, label in MODEL_FILTER_LABELS.items()
    ]
    action_options: list[dict[str, str]] = [
        {"value": "", "label": "All actions"},
        {"value": "created", "label": "Created"},
        {"value": "updated", "label": "Updated"},
        {"value": "deleted", "label": "Deleted"},
        {"value": "membership_added", "label": "Membership added"},
        {"value": "membership_removed", "label": "Membership removed"},
    ]

    url: str = build_absolute_uri(base_url)
    description: str = (
        "Browse a timestamped history of every Twitch drop change in our "
        "archive. Follow updates via RSS feeds or query the data with the "
        "JSON API."
    )
    seo_context: dict[str, Any] = _build_seo_context(
        page_title="Twitch Drop Archive - Change History",
        page_description=description,
        seo_meta={
            "page_url": url,
            "schema_data": _webpage_schema(
                "Twitch Drop Archive History",
                description,
                url,
            ),
            "breadcrumb_schema": _twitch_breadcrumb([
                ("Home", "core:dashboard", None),
                ("Twitch", "twitch:dashboard", None),
                ("History", "twitch:history", None),
            ]),
        },
    )
    context: dict[str, Any] = {
        "events": rows,
        "history_title": "Twitch archive history",
        "history_description": (
            "Every tracked change to campaigns, drops, rewards, games, "
            "organizations and channels."
        ),
        "show_filters": True,
        "model_options": model_options,
        "action_options": action_options,
        "period_options": [
            {"value": "24h", "label": "Last 24 hours"},
            {"value": "7d", "label": "Last 7 days"},
            {"value": "30d", "label": "Last 30 days"},
            {"value": "90d", "label": "Last 90 days"},
            {"value": "all", "label": "All time"},
        ],
        "selected_model": model_filter,
        "selected_action": action_filter,
        "selected_period": period,
        "search_query": search,
        **_history_pagination_context(request, page, base_url=base_url),
        **seo_context,
    }
    return render(request, "twitch/history.html", context)


def _render_entity_history(
    request: HttpRequest,
    *,
    entity: HistoryEntity,
    entity_name: str,
    entity_url: str,
    title: str,
    description: str,
    querysets: list[QuerySet],
) -> HttpResponse:
    """Render a per-object history page.

    Args:
        request: The HTTP request.
        entity: The campaign, game, organization, channel, or reward campaign.
        entity_name: Human-readable object name.
        entity_url: Canonical object URL.
        title: Page title.
        description: Page description.
        querysets: Per-event-model querysets.

    Returns:
        Rendered history page.
    """
    page, rows = _paginate_history(request, querysets=querysets)
    base_url: str = request.path
    url: str = build_absolute_uri(base_url)
    breadcrumb_items: list[dict[str, str | int]] = [
        {"name": "Home", "url": build_absolute_uri(reverse("core:dashboard"))},
        {"name": "Twitch", "url": build_absolute_uri(reverse("twitch:dashboard"))},
        {"name": "History", "url": build_absolute_uri(reverse("twitch:history"))},
    ]
    if entity_name and entity_url:
        breadcrumb_items.append({
            "name": entity_name,
            "url": build_absolute_uri(entity_url),
        })
    seo_context: dict[str, Any] = _build_seo_context(
        page_title=title,
        page_description=description,
        seo_meta={
            "page_url": url,
            "schema_data": _webpage_schema(title, description, url),
            "breadcrumb_schema": _build_breadcrumb_schema(breadcrumb_items),
        },
    )
    context: dict[str, Any] = {
        "events": rows,
        "history_title": title,
        "history_description": description,
        "show_filters": False,
        "entity": entity,
        "entity_name": entity_name,
        "entity_url": entity_url,
        **_history_pagination_context(request, page, base_url=base_url),
        **seo_context,
    }
    return render(request, "twitch/history.html", context)


def drop_campaign_history_view(request: HttpRequest, twitch_id: str) -> HttpResponse:
    """Display the history of a drop campaign and its children.

    Args:
        request: The HTTP request.
        twitch_id: The campaign Twitch ID.

    Returns:
        Rendered campaign history page.
    """
    campaign: DropCampaign = get_object_or_404(DropCampaign, twitch_id=twitch_id)
    querysets: list[QuerySet] = campaign_history_querysets(campaign)
    entity_url: str = reverse("twitch:campaign_detail", args=[campaign.twitch_id])
    return _render_entity_history(
        request,
        entity=campaign,
        entity_name=campaign.name,
        entity_url=entity_url,
        title=f"{campaign.name} - Twitch Drop History",
        description=(
            f"Timestamped history of {campaign.name} in the Twitch drops archive. "
            "Follow changes via RSS feeds or query the full dataset with the "
            "JSON API."
        ),
        querysets=querysets,
    )


def _render_history_tab(
    request: HttpRequest,
    *,
    entity_name: str,
    full_history_url: str,
    querysets: list[QuerySet],
    empty_message: str,
) -> HttpResponse:
    """Render the lazily loaded history panel shared by detail pages.

    Args:
        request: The HTTP request.
        entity_name: Name shown in the panel description.
        full_history_url: Link to the full history page.
        querysets: Per-event-model querysets.
        empty_message: Message shown when no events exist.

    Returns:
        Rendered history panel fragment.
    """
    page: HistoryPage = history_page_for_querysets(querysets, per_page=20)
    return render(
        request,
        "twitch/includes/history_tab_panel.html",
        {
            "history_entity_name": entity_name,
            "history_full_url": full_history_url,
            "history_events": build_event_rows(page.rows),
            "history_empty_message": empty_message,
        },
    )


def game_history_tab_view(request: HttpRequest, twitch_id: str) -> HttpResponse:
    """Return the lazily loaded history panel for a game detail page.

    Args:
        request: The HTTP request.
        twitch_id: The game Twitch ID.

    Returns:
        Rendered history panel fragment.
    """
    game: Game = get_object_or_404(Game, twitch_id=twitch_id)
    return _render_history_tab(
        request,
        entity_name=game.get_game_name,
        full_history_url=reverse("twitch:game_history", args=[game.twitch_id]),
        querysets=game_history_querysets(game),
        empty_message="No changes have been recorded for this game yet.",
    )


def organization_history_tab_view(
    request: HttpRequest,
    twitch_id: str,
) -> HttpResponse:
    """Return the lazily loaded history panel for an organization detail page."""
    organization: Organization = get_object_or_404(
        Organization,
        twitch_id=twitch_id,
    )
    return _render_history_tab(
        request,
        entity_name=organization.name or organization.twitch_id,
        full_history_url=reverse(
            "twitch:organization_history",
            args=[organization.twitch_id],
        ),
        querysets=organization_history_querysets(organization),
        empty_message="No changes have been recorded for this organization yet.",
    )


def drop_campaign_history_tab_view(
    request: HttpRequest,
    twitch_id: str,
) -> HttpResponse:
    """Return the lazily loaded history panel for a campaign detail page."""
    campaign: DropCampaign = get_object_or_404(DropCampaign, twitch_id=twitch_id)
    return _render_history_tab(
        request,
        entity_name=campaign.clean_name or campaign.name,
        full_history_url=reverse(
            "twitch:campaign_history",
            args=[campaign.twitch_id],
        ),
        querysets=campaign_history_querysets(campaign),
        empty_message="No changes have been recorded for this campaign yet.",
    )


def channel_history_tab_view(
    request: HttpRequest,
    twitch_id: str,
) -> HttpResponse:
    """Return the lazily loaded history panel for a channel detail page."""
    channel: Channel = get_object_or_404(Channel, twitch_id=twitch_id)
    return _render_history_tab(
        request,
        entity_name=channel.names_display,
        full_history_url=reverse(
            "twitch:channel_history",
            args=[channel.twitch_id],
        ),
        querysets=channel_history_querysets(channel),
        empty_message="No changes have been recorded for this channel yet.",
    )


def reward_campaign_history_tab_view(
    request: HttpRequest,
    twitch_id: str,
) -> HttpResponse:
    """Return the lazily loaded history panel for a reward campaign detail page."""
    reward_campaign: RewardCampaign = get_object_or_404(
        RewardCampaign,
        twitch_id=twitch_id,
    )
    return _render_history_tab(
        request,
        entity_name=reward_campaign.name or reward_campaign.twitch_id,
        full_history_url=reverse(
            "twitch:reward_campaign_history",
            args=[reward_campaign.twitch_id],
        ),
        querysets=reward_campaign_history_querysets(reward_campaign),
        empty_message="No changes have been recorded for this reward campaign yet.",
    )


def game_history_view(request: HttpRequest, twitch_id: str) -> HttpResponse:
    """Display the history of a game and its campaigns/rewards.

    Args:
        request: The HTTP request.
        twitch_id: The game Twitch ID.

    Returns:
        Rendered game history page.
    """
    game: Game = get_object_or_404(Game, twitch_id=twitch_id)
    querysets: list[QuerySet] = game_history_querysets(game)
    entity_url: str = reverse("twitch:game_detail", args=[game.twitch_id])
    return _render_entity_history(
        request,
        entity=game,
        entity_name=game.get_game_name,
        entity_url=entity_url,
        title=f"{game.get_game_name} - Twitch Drop History",
        description=(
            f"Timestamped history of {game.get_game_name} in the Twitch drops "
            "archive. Follow changes via RSS feeds or query the full dataset "
            "with the JSON API."
        ),
        querysets=querysets,
    )


def organization_history_view(request: HttpRequest, twitch_id: str) -> HttpResponse:
    """Display the history of an organization and its games.

    Args:
        request: The HTTP request.
        twitch_id: The organization Twitch ID.

    Returns:
        Rendered organization history page.
    """
    organization: Organization = get_object_or_404(Organization, twitch_id=twitch_id)
    querysets: list[QuerySet] = organization_history_querysets(organization)
    entity_url: str = reverse(
        "twitch:organization_detail",
        args=[organization.twitch_id],
    )
    return _render_entity_history(
        request,
        entity=organization,
        entity_name=organization.name,
        entity_url=entity_url,
        title=f"{organization.name} - Twitch Drop History",
        description=(
            f"Timestamped history of {organization.name} in the Twitch drops "
            "archive. Follow changes via RSS feeds or query the full dataset "
            "with the JSON API."
        ),
        querysets=querysets,
    )


def channel_history_view(request: HttpRequest, twitch_id: str) -> HttpResponse:
    """Display the history of a channel and its campaign memberships.

    Args:
        request: The HTTP request.
        twitch_id: The channel Twitch ID.

    Returns:
        Rendered channel history page.
    """
    channel: Channel = get_object_or_404(Channel, twitch_id=twitch_id)
    querysets: list[QuerySet] = channel_history_querysets(channel)
    entity_url: str = reverse("twitch:channel_detail", args=[channel.twitch_id])
    names_display: str = channel.names_display
    return _render_entity_history(
        request,
        entity=channel,
        entity_name=names_display,
        entity_url=entity_url,
        title=f"{names_display} - Twitch Drop History",
        description=(
            f"Timestamped history of {names_display} in the Twitch drops archive. "
            "Follow changes via RSS feeds or query the full dataset with the "
            "JSON API."
        ),
        querysets=querysets,
    )


def reward_campaign_history_view(
    request: HttpRequest,
    twitch_id: str,
) -> HttpResponse:
    """Display the history of a reward campaign and its rewards.

    Args:
        request: The HTTP request.
        twitch_id: The reward campaign Twitch ID.

    Returns:
        Rendered reward campaign history page.
    """
    reward_campaign: RewardCampaign = get_object_or_404(
        RewardCampaign,
        twitch_id=twitch_id,
    )
    querysets: list[QuerySet] = reward_campaign_history_querysets(reward_campaign)
    entity_url: str = reverse(
        "twitch:reward_campaign_detail",
        args=[reward_campaign.twitch_id],
    )
    return _render_entity_history(
        request,
        entity=reward_campaign,
        entity_name=reward_campaign.name,
        entity_url=entity_url,
        title=f"{reward_campaign.name} - Twitch Drop History",
        description=(
            f"Timestamped history of {reward_campaign.name} in the Twitch drops "
            "archive. Follow changes via RSS feeds or query the full dataset "
            "with the JSON API."
        ),
        querysets=querysets,
    )


def history_event_detail_view(request: HttpRequest, slug: str) -> HttpResponse:
    """Display a single history event with before/after values.

    Args:
        request: The HTTP request.
        slug: Aggregate event slug.

    Returns:
        Rendered event detail page.

    Raises:
        Http404: If no event matches the slug.
    """
    event: dict[str, Any] | None = event_detail_by_slug(slug)
    if event is None:
        msg = "No history event found matching the query"
        raise Http404(msg)

    detail: dict[str, Any] = build_event_detail(event)
    title: str = f"{detail['object_name']} - {detail['label']}"
    description: str = (
        "A single timestamped change from the Twitch drops archive, with "
        "before and after values, source details, and a link to the full "
        "history."
    )
    url: str = build_absolute_uri(request.path)
    seo_context: dict[str, Any] = _build_seo_context(
        page_title=title,
        page_description=description,
        seo_meta={
            "page_url": url,
            "robots_directive": "noindex, follow",
            "schema_data": _webpage_schema(title, description, url),
            "breadcrumb_schema": _twitch_breadcrumb([
                ("Home", "core:dashboard", None),
                ("Twitch", "twitch:dashboard", None),
                ("History", "twitch:history", None),
                (
                    detail["object_name"],
                    "twitch:history_event_detail",
                    [slug],
                ),
            ]),
        },
    )
    context: dict[str, Any] = {
        "event": detail,
        **seo_context,
    }
    return render(request, "twitch/history_event.html", context)
