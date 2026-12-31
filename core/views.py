import datetime
import json
import logging
import operator
from collections import OrderedDict
from typing import TYPE_CHECKING
from typing import Any
from typing import TypedDict
from xml.sax.saxutils import escape as xml_escape

from django.conf import settings
from django.db.models import Max
from django.db.models import OuterRef
from django.db.models import Prefetch
from django.db.models import Q
from django.db.models import Subquery
from django.http import FileResponse
from django.http import Http404
from django.http import HttpResponse
from django.shortcuts import render
from django.template.defaultfilters import filesizeformat
from django.urls import reverse
from django.utils import timezone

from chzzk.models import ChzzkCampaign
from chzzk.models import ChzzkReward
from core.base_url import build_absolute_uri
from core.campaign_timing import format_minutes_range
from core.discord_embed import DEFAULT_ACCENT_COLOR
from core.discord_embed import embed_buttons
from core.mcp import documented_tools
from core.mcp import server_card
from core.seo import build_image_object
from core.seo import truncate_title
from kick.models import KickCategory
from kick.models import KickChannel
from kick.models import KickDropCampaign
from kick.models import KickOrganization
from kick.models import KickReward
from twitch.models import Channel
from twitch.models import ChatBadge
from twitch.models import ChatBadgeSet
from twitch.models import DropBenefit
from twitch.models import DropCampaign
from twitch.models import Game
from twitch.models import Organization
from twitch.models import Reward
from twitch.models import RewardCampaign
from twitch.models import TimeBasedDrop

if TYPE_CHECKING:
    from os import stat_result
    from pathlib import Path

    from django.db.models import QuerySet
    from django.http import HttpRequest


logger: logging.Logger = logging.getLogger("ttvdrops.views")


def _build_seo_context(  # ruff:ignore[too-many-positional-parameters]
    page_title: str = "ttvdrops",
    page_description: str | None = None,
    page_url: str | None = None,
    page_image: str | None = None,
    page_image_width: int | None = None,
    page_image_height: int | None = None,
    og_type: str = "website",
    schema_data: dict[str, Any] | None = None,
    breadcrumb_schema: dict[str, Any] | None = None,
    pagination_info: list[dict[str, str]] | None = None,
    published_date: str | None = None,
    modified_date: str | None = None,
    robots_directive: str = "index, follow",
) -> dict[str, Any]:
    """Build SEO context for template rendering.

    Args:
        page_title: Page title (shown in browser tab, og:title).
        page_description: Page description (meta description, og:description).
        page_url: Canonical absolute URL for the current page.
        page_image: Image URL for og:image meta tag.
        page_image_width: Width of the image in pixels.
        page_image_height: Height of the image in pixels.
        og_type: OpenGraph type (e.g., "website", "article").
        schema_data: Dict representation of Schema.org JSON-LD data.
        breadcrumb_schema: Breadcrumb schema dict for navigation hierarchy.
        pagination_info: List of dicts with "rel" (prev|next|first|last) and "url".
        published_date: ISO 8601 published date (e.g., "2025-01-01T00:00:00Z").
        modified_date: ISO 8601 modified date.
        robots_directive: Robots meta content (e.g., "index, follow" or "noindex").

    Returns:
        Dict with SEO context variables to pass to render().
    """
    if page_url and not page_url.startswith("http"):
        page_url = f"{settings.BASE_URL}{page_url}"

    # TODO(TheLovinator): Instead of having so many parameters,  # ruff:ignore[missing-todo-link]
    # consider having a single "seo_info" parameter that
    # can contain all of these optional fields. This would make
    # it easier to extend in the future without changing the
    # function signature.

    default_description = "Archive of Twitch drops, campaigns, rewards, and more."
    context: dict[str, Any] = {
        "page_title": truncate_title(page_title),
        "page_description": page_description or default_description,
        "og_type": og_type,
        "robots_directive": robots_directive,
        "discord_embed_accent_color": DEFAULT_ACCENT_COLOR,
        "discord_embed_buttons": embed_buttons(
            ("Twitch Drops", "/twitch/"),
            ("Kick Drops", "/kick/"),
            ("Datasets", "/datasets/"),
        ),
    }
    if page_url:
        context["page_url"] = page_url
    if page_image:
        context["page_image"] = page_image
        if page_image_width and page_image_height:
            context["page_image_width"] = page_image_width
            context["page_image_height"] = page_image_height
    if schema_data:
        context["schema_data"] = json.dumps(schema_data)
    if breadcrumb_schema:
        context["breadcrumb_schema"] = json.dumps(breadcrumb_schema)
    if pagination_info:
        context["pagination_info"] = pagination_info
    if published_date:
        context["published_date"] = published_date
    if modified_date:
        context["modified_date"] = modified_date
    return context


class SitemapImage(TypedDict, total=False):
    """Image metadata for the Google Image sitemap extension."""

    loc: str
    url: str
    title: str
    caption: str


class SitemapUrlEntry(TypedDict, total=False):
    """URL entry in a sitemap, with optional images."""

    loc: str
    url: str
    lastmod: str
    images: list[SitemapImage]


def _clean_sitemap_text(value: str | None) -> str:
    """Collapse whitespace for XML metadata fields.

    Returns:
        str: Normalized single-line text.
    """
    return " ".join((value or "").split())


def _add_sitemap_image(
    entry: SitemapUrlEntry,
    image_url: str | None,
    *,
    title: str = "",
    caption: str = "",
) -> None:
    """Attach a Google Images extension entry to a sitemap URL entry.

    Args:
        entry: Mutable sitemap URL dictionary.
        image_url: Absolute or relative image URL.
        title: Optional descriptive image title.
        caption: Optional descriptive image caption.
    """
    if not image_url:
        return
    absolute_url: str = build_absolute_uri(image_url)
    images: list[SitemapImage] | None = entry.get("images")
    if images is None:
        images = []
        entry["images"] = images
    if any(image.get("loc") == absolute_url for image in images):
        return
    if len(images) >= 10:
        return

    image: SitemapImage = {"loc": absolute_url}
    clean_title: str = _clean_sitemap_text(title)
    clean_caption: str = _clean_sitemap_text(caption)
    if clean_title:
        image["title"] = clean_title
    if clean_caption:
        image["caption"] = clean_caption
    images.append(image)


def _render_urlset_xml(
    url_entries: list[SitemapUrlEntry],
) -> str:
    """Render a <urlset> sitemap XML string from URL entries.

    Entries may include an ``images`` list, which is emitted using the Google
    Image sitemap extension so images can be discovered in Google Images.

    Args:
        url_entries: List of dictionaries containing URL entry data.

    Returns:
        A string containing the rendered XML.

    """
    image_sitemap_namespace = "http://www.google.com/schemas/sitemap-image/1.1"
    has_images: bool = any(entry.get("images") for entry in url_entries)
    xml = '<?xml version="1.0" encoding="UTF-8"?>\n'
    if has_images:
        xml += (
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
            f'xmlns:image="{image_sitemap_namespace}">\n'
        )
    else:
        xml += '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    for url_entry in url_entries:
        xml += "  <url>\n"
        loc: str | None = url_entry.get("loc") or url_entry.get(
            "url",
        )  # Handle both keys
        if loc:
            xml += f"    <loc>{xml_escape(str(loc))}</loc>\n"
        if "lastmod" in url_entry:
            xml += f"    <lastmod>{xml_escape(str(url_entry['lastmod']))}</lastmod>\n"
        for image in url_entry.get("images", []):
            image_loc: str | None = image.get("loc") or image.get("url")
            if not image_loc:
                continue
            xml += "    <image:image>\n"
            xml += f"      <image:loc>{xml_escape(str(image_loc))}</image:loc>\n"
            if image.get("title"):
                xml += (
                    f"      <image:title>{xml_escape(str(image['title']))}"
                    "</image:title>\n"
                )
            if image.get("caption"):
                xml += (
                    f"      <image:caption>{xml_escape(str(image['caption']))}"
                    "</image:caption>\n"
                )
            xml += "    </image:image>\n"
        xml += "  </url>\n"
    xml += "</urlset>\n"
    return xml


def _render_sitemap_index_xml(sitemap_entries: list[dict[str, str]]) -> str:
    """Render a <sitemapindex> XML string listing sitemap URLs.

    Args:
        sitemap_entries: List of dictionaries with "loc" and optional "lastmod".

    Returns:
        A string containing the rendered XML.
    """
    xml = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml += '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    for entry in sitemap_entries:
        xml += "  <sitemap>\n"
        xml += f"    <loc>{entry['loc']}</loc>\n"
        if entry.get("lastmod"):
            xml += f"    <lastmod>{entry['lastmod']}</lastmod>\n"
        xml += "  </sitemap>\n"
    xml += "</sitemapindex>"
    return xml


def _build_base_url() -> str:
    """Return the base URL for the site using settings.BASE_URL."""
    return getattr(settings, "BASE_URL", "https://ttvdrops.org")


# MARK: /sitemap.xml
def sitemap_view(request: HttpRequest) -> HttpResponse:
    """Sitemap index pointing to per-section sitemap files.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered sitemap index XML.
    """
    base_url: str = _build_base_url()

    # Compute last modified per-section so search engines can more intelligently crawl.
    # Do not fabricate a lastmod date if the section has no data.
    twitch_channels_lastmod: datetime.datetime | None = Channel.objects.aggregate(
        max=Max("updated_at"),
    )["max"]

    twitch_drops_lastmod: datetime.datetime | None = max(
        (
            dt
            for dt in [
                DropCampaign.objects.aggregate(max=Max("updated_at"))["max"],
                RewardCampaign.objects.aggregate(max=Max("updated_at"))["max"],
            ]
            if dt is not None
        ),
        default=None,
    )

    twitch_others_lastmod: datetime.datetime | None = max(
        (
            dt
            for dt in [
                Game.objects.aggregate(max=Max("updated_at"))["max"],
                Organization.objects.aggregate(max=Max("updated_at"))["max"],
                ChatBadgeSet.objects.aggregate(max=Max("updated_at"))["max"],
            ]
            if dt is not None
        ),
        default=None,
    )

    kick_lastmod: datetime.datetime | None = KickDropCampaign.objects.aggregate(
        max=Max("updated_at"),
    )["max"]

    chzzk_lastmod: datetime.datetime | None = ChzzkCampaign.objects.aggregate(
        max=Max("scraped_at"),
    )["max"]

    sitemap_entries: list[dict[str, str]] = [
        {"loc": f"{base_url}/sitemap-static.xml"},
        {"loc": f"{base_url}/sitemap-twitch-channels.xml"},
        {"loc": f"{base_url}/sitemap-twitch-drops.xml"},
        {"loc": f"{base_url}/sitemap-twitch-others.xml"},
        {"loc": f"{base_url}/sitemap-kick.xml"},
        {"loc": f"{base_url}/sitemap-chzzk.xml"},
        {"loc": f"{base_url}/sitemap-youtube.xml"},
    ]

    if twitch_channels_lastmod is not None:
        sitemap_entries[1]["lastmod"] = twitch_channels_lastmod.isoformat()
    if twitch_drops_lastmod is not None:
        sitemap_entries[2]["lastmod"] = twitch_drops_lastmod.isoformat()
    if twitch_others_lastmod is not None:
        sitemap_entries[3]["lastmod"] = twitch_others_lastmod.isoformat()
    if kick_lastmod is not None:
        sitemap_entries[4]["lastmod"] = kick_lastmod.isoformat()
    if chzzk_lastmod is not None:
        sitemap_entries[5]["lastmod"] = chzzk_lastmod.isoformat()

    xml_content: str = _render_sitemap_index_xml(sitemap_entries)
    return HttpResponse(xml_content, content_type="application/xml")


# MARK: /sitemap-static.xml
def sitemap_static_view(request: HttpRequest) -> HttpResponse:
    """Sitemap containing the main static pages.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered sitemap XML.
    """
    base_url: str = _build_base_url().rstrip("/")
    sitemap_urls: list[SitemapUrlEntry] = [
        {"loc": f"{base_url}{reverse('core:dashboard')}"},
        {"loc": f"{base_url}{reverse('core:search')}"},
        {"loc": f"{base_url}{reverse('core:dataset_backups')}"},
        {"loc": f"{base_url}{reverse('core:docs_rss')}"},
        {"loc": f"{base_url}{reverse('core:docs_mcp')}"},
        {"loc": f"{base_url}{reverse('core:llms_txt')}"},
        {"loc": f"{base_url}{reverse('core:llms_full_txt')}"},
        # Core RSS/Atom/Discord feeds
        {"loc": f"{base_url}{reverse('core:campaign_feed')}"},
        {"loc": f"{base_url}{reverse('core:game_feed')}"},
        {"loc": f"{base_url}{reverse('core:organization_feed')}"},
        {"loc": f"{base_url}{reverse('core:reward_campaign_feed')}"},
        {"loc": f"{base_url}{reverse('core:campaign_feed_atom')}"},
        {"loc": f"{base_url}{reverse('core:game_feed_atom')}"},
        {"loc": f"{base_url}{reverse('core:organization_feed_atom')}"},
        {"loc": f"{base_url}{reverse('core:reward_campaign_feed_atom')}"},
        {"loc": f"{base_url}{reverse('core:campaign_feed_discord')}"},
        {"loc": f"{base_url}{reverse('core:game_feed_discord')}"},
        {"loc": f"{base_url}{reverse('core:organization_feed_discord')}"},
        {"loc": f"{base_url}{reverse('core:reward_campaign_feed_discord')}"},
        # Twitch app pages
        {"loc": f"{base_url}{reverse('twitch:dashboard')}"},
        {"loc": f"{base_url}{reverse('twitch:campaign_list')}"},
        {"loc": f"{base_url}{reverse('twitch:benefit_list')}"},
        {"loc": f"{base_url}{reverse('twitch:games_grid')}"},
        {"loc": f"{base_url}{reverse('twitch:games_list')}"},
        {"loc": f"{base_url}{reverse('twitch:channel_list')}"},
        {"loc": f"{base_url}{reverse('twitch:badge_list')}"},
        {"loc": f"{base_url}{reverse('twitch:emote_gallery')}"},
        {"loc": f"{base_url}{reverse('twitch:org_list')}"},
        {"loc": f"{base_url}{reverse('twitch:reward_campaign_list')}"},
        {"loc": f"{base_url}{reverse('twitch:export_campaigns_csv')}"},
        {"loc": f"{base_url}{reverse('twitch:export_games_csv')}"},
        {"loc": f"{base_url}{reverse('twitch:export_organizations_csv')}"},
        {"loc": f"{base_url}{reverse('twitch:export_campaigns_json')}"},
        {"loc": f"{base_url}{reverse('twitch:export_games_json')}"},
        {"loc": f"{base_url}{reverse('twitch:export_organizations_json')}"},
        # Kick app pages and feeds
        {"loc": f"{base_url}{reverse('kick:dashboard')}"},
        {"loc": f"{base_url}{reverse('kick:campaign_list')}"},
        {"loc": f"{base_url}{reverse('kick:game_list')}"},
        {"loc": f"{base_url}{reverse('kick:organization_list')}"},
        {"loc": f"{base_url}{reverse('kick:campaign_feed')}"},
        {"loc": f"{base_url}{reverse('kick:game_feed')}"},
        {"loc": f"{base_url}{reverse('kick:organization_feed')}"},
        {"loc": f"{base_url}{reverse('kick:campaign_feed_atom')}"},
        {"loc": f"{base_url}{reverse('kick:game_feed_atom')}"},
        {"loc": f"{base_url}{reverse('kick:organization_feed_atom')}"},
        {"loc": f"{base_url}{reverse('kick:campaign_feed_discord')}"},
        {"loc": f"{base_url}{reverse('kick:game_feed_discord')}"},
        {"loc": f"{base_url}{reverse('kick:organization_feed_discord')}"},
        # Chzzk app pages and feeds
        {"loc": f"{base_url}{reverse('chzzk:dashboard')}"},
        {"loc": f"{base_url}{reverse('chzzk:campaign_list')}"},
        {"loc": f"{base_url}{reverse('chzzk:game_list')}"},
        {"loc": f"{base_url}{reverse('chzzk:game_list_table')}"},
        {"loc": f"{base_url}{reverse('chzzk:campaign_feed')}"},
        {"loc": f"{base_url}{reverse('chzzk:campaign_feed_atom')}"},
        {"loc": f"{base_url}{reverse('chzzk:campaign_feed_discord')}"},
        # YouTube
        {"loc": f"{base_url}{reverse('facepunch:list')}"},
        {"loc": f"{base_url}{reverse('overwatch:list')}"},
        {"loc": f"{base_url}{reverse('youtube:index')}"},
        # Misc/static
        {"loc": f"{base_url}/about/"},
        {"loc": f"{base_url}/privacy/"},
        {"loc": f"{base_url}/terms/"},
        {"loc": f"{base_url}/robots.txt"},
    ]
    xml_content: str = _render_urlset_xml(sitemap_urls)
    return HttpResponse(xml_content, content_type="application/xml")


# MARK: /sitemap-twitch-channels.xml
def sitemap_twitch_channels_view(request: HttpRequest) -> HttpResponse:
    """Sitemap containing Twitch channel pages.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered sitemap XML.
    """
    base_url: str = _build_base_url().rstrip("/")
    channel_detail_prefix: str = reverse("twitch:channel_list")
    sitemap_urls: list[SitemapUrlEntry] = []

    channels: QuerySet[Channel] = Channel.objects.only(
        "twitch_id",
        "updated_at",
    ).order_by()
    for channel in channels:
        full_url: str = f"{base_url}{channel_detail_prefix}{channel.twitch_id}/"
        entry: SitemapUrlEntry = {"loc": full_url}
        if channel.updated_at:
            entry["lastmod"] = channel.updated_at.isoformat()
        sitemap_urls.append(entry)

    xml_content: str = _render_urlset_xml(sitemap_urls)
    return HttpResponse(xml_content, content_type="application/xml")


# MARK: /sitemap-twitch-drops.xml
def sitemap_twitch_drops_view(request: HttpRequest) -> HttpResponse:
    """Sitemap containing Twitch drop campaign pages.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered sitemap XML.
    """
    base_url: str = _build_base_url().rstrip("/")
    campaign_detail_prefix: str = reverse("twitch:campaign_list")
    reward_campaign_detail_prefix: str = reverse("twitch:reward_campaign_list")
    sitemap_urls: list[SitemapUrlEntry] = []

    campaigns: QuerySet[DropCampaign] = (
        DropCampaign.objects
        .filter(
            is_fully_imported=True,
        )
        .only(
            "twitch_id",
            "name",
            "updated_at",
            "image_url",
            "image_file",
            "image_width",
            "image_height",
        )
        .order_by()
    )
    for campaign in campaigns:
        full_url: str = f"{base_url}{campaign_detail_prefix}{campaign.twitch_id}/"
        campaign_url_entry: SitemapUrlEntry = {"loc": full_url}
        if campaign.updated_at:
            campaign_url_entry["lastmod"] = campaign.updated_at.isoformat()
        _add_sitemap_image(
            campaign_url_entry,
            campaign.listing_image_url,
            title=f"{campaign.name} Twitch drop campaign",
            caption=campaign.name,
        )
        sitemap_urls.append(campaign_url_entry)

    reward_campaigns: QuerySet[RewardCampaign] = (
        RewardCampaign.objects
        .only(
            "twitch_id",
            "name",
            "brand",
            "summary",
            "updated_at",
            "image_url",
            "image_file",
            "image_width",
            "image_height",
        )
        .prefetch_related(
            Prefetch(
                "rewards",
                queryset=Reward.objects.only(
                    "id",
                    "reward_campaign_id",
                    "name",
                    "thumbnail_image_url",
                    "banner_image_url",
                    "image_file",
                    "image_width",
                    "image_height",
                ).order_by("name"),
            ),
        )
        .order_by()
    )
    for reward_campaign in reward_campaigns:
        full_url = (
            f"{base_url}{reward_campaign_detail_prefix}{reward_campaign.twitch_id}/"
        )
        reward_campaign_url_entry: SitemapUrlEntry = {"loc": full_url}
        if reward_campaign.updated_at:
            reward_campaign_url_entry["lastmod"] = (
                reward_campaign.updated_at.isoformat()
            )
        reward_campaign_name: str = (
            f"{reward_campaign.brand}: {reward_campaign.name}"
            if reward_campaign.brand
            else reward_campaign.name
        )
        _add_sitemap_image(
            reward_campaign_url_entry,
            reward_campaign.image_best_url,
            title=f"{reward_campaign_name} Twitch reward campaign",
            caption=reward_campaign.summary,
        )
        for reward in reward_campaign.rewards.all():
            _add_sitemap_image(
                reward_campaign_url_entry,
                reward.image_best_url,
                title=f"{reward.name} Twitch reward",
                caption=reward.name,
            )

        sitemap_urls.append(reward_campaign_url_entry)

    xml_content: str = _render_urlset_xml(sitemap_urls)
    return HttpResponse(xml_content, content_type="application/xml")


# MARK: /sitemap-twitch-others.xml
def sitemap_twitch_others_view(request: HttpRequest) -> HttpResponse:  # ruff:ignore[too-many-locals]
    """Sitemap containing other Twitch pages (games, organizations, benefits, rewards, badges, emotes).

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered sitemap XML.
    """
    base_url: str = _build_base_url().rstrip("/")
    game_detail_prefix: str = reverse("twitch:games_grid")
    organization_detail_prefix: str = reverse("twitch:org_list")
    badge_set_detail_prefix: str = reverse("twitch:badge_list")
    benefit_detail_prefix: str = f"{base_url}/twitch/benefits/"
    reward_detail_prefix: str = f"{base_url}/twitch/reward/"
    sitemap_urls: list[SitemapUrlEntry] = []

    games: QuerySet[Game] = Game.objects.only(
        "twitch_id",
        "name",
        "display_name",
        "updated_at",
        "box_art",
        "box_art_file",
        "box_art_width",
        "box_art_height",
    ).order_by()
    for game in games:
        full_url: str = f"{base_url}{game_detail_prefix}{game.twitch_id}/"
        entry: SitemapUrlEntry = {"loc": full_url}

        if game.updated_at:
            entry["lastmod"] = game.updated_at.isoformat()

        game_name: str = game.get_game_name
        _add_sitemap_image(
            entry,
            game.box_art_best_url,
            title=f"Box art for {game_name}",
            caption=f"{game_name} game artwork",
        )

        sitemap_urls.append(entry)

    orgs: QuerySet[Organization] = Organization.objects.only(
        "twitch_id",
        "updated_at",
    ).order_by()
    for org in orgs:
        full_url: str = f"{base_url}{organization_detail_prefix}{org.twitch_id}/"
        entry: SitemapUrlEntry = {"loc": full_url}

        if org.updated_at:
            entry["lastmod"] = org.updated_at.isoformat()

        sitemap_urls.append(entry)

    benefits: QuerySet[DropBenefit] = DropBenefit.objects.only(
        "twitch_id",
        "name",
        "updated_at",
        "image_asset_url",
        "image_file",
        "image_width",
        "image_height",
    ).order_by()
    for benefit in benefits:
        full_url = f"{benefit_detail_prefix}{benefit.twitch_id}/"
        entry: SitemapUrlEntry = {"loc": full_url}
        if benefit.updated_at:
            entry["lastmod"] = benefit.updated_at.isoformat()
        _add_sitemap_image(
            entry,
            benefit.image_best_url,
            title=f"Artwork for {benefit.name}",
            caption=f"{benefit.name} Twitch drop reward",
        )
        sitemap_urls.append(entry)

    rewards: QuerySet[Reward] = Reward.objects.only(
        "twitch_id",
        "name",
        "updated_at",
        "banner_image_url",
        "thumbnail_image_url",
        "image_file",
        "image_width",
        "image_height",
    ).order_by()
    for reward in rewards:
        full_url = f"{reward_detail_prefix}{reward.twitch_id}/"
        entry = {"loc": full_url}
        if reward.updated_at:
            entry["lastmod"] = reward.updated_at.isoformat()
        _add_sitemap_image(
            entry,
            reward.image_best_url,
            title=f"Artwork for {reward.name}",
            caption=f"{reward.name} Twitch reward",
        )
        sitemap_urls.append(entry)

    badge_sets: QuerySet[ChatBadgeSet] = ChatBadgeSet.objects.prefetch_related(
        Prefetch(
            "badges",
            queryset=ChatBadge.objects.only(
                "badge_set_id",
                "badge_id",
                "title",
                "description",
                "image_url_4x",
            ).order_by("badge_id"),
        ),
    ).order_by()
    for badge_set in badge_sets:
        full_url = f"{base_url}{badge_set_detail_prefix}{badge_set.set_id}/"
        entry: SitemapUrlEntry = {"loc": full_url}
        for badge in badge_set.badges.all():
            _add_sitemap_image(
                entry,
                badge.image_url_4x,
                title=f"{badge.title} Twitch chat badge",
                caption=badge.description,
            )
        sitemap_urls.append(entry)

    # Emotes currently don't have individual detail pages, but keep a listing here.
    sitemap_urls.append({"loc": f"{base_url}/emotes/"})

    xml_content: str = _render_urlset_xml(sitemap_urls)
    return HttpResponse(xml_content, content_type="application/xml")


# MARK: /sitemap-kick.xml
def sitemap_kick_view(request: HttpRequest) -> HttpResponse:
    """Sitemap containing Kick drops and related pages.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered sitemap XML.
    """
    base_url: str = _build_base_url().rstrip("/")
    kick_campaign_detail_prefix: str = reverse("kick:campaign_list")
    sitemap_urls: list[SitemapUrlEntry] = []

    kick_campaigns: QuerySet[KickDropCampaign] = (
        KickDropCampaign.objects
        .filter(
            is_fully_imported=True,
        )
        .select_related("category", "organization")
        .prefetch_related(
            Prefetch(
                "rewards",
                queryset=KickReward.objects.only(
                    "id",
                    "campaign_id",
                    "name",
                    "required_units",
                    "image_url",
                    "image_file",
                    "image_width",
                    "image_height",
                ).order_by("required_units", "name"),
                to_attr="rewards_ordered",
            ),
        )
        .order_by()
    )
    for campaign in kick_campaigns:
        full_url: str = f"{base_url}{kick_campaign_detail_prefix}{campaign.kick_id}/"
        entry: SitemapUrlEntry = {"loc": full_url}
        if campaign.updated_at:
            entry["lastmod"] = campaign.updated_at.isoformat()
        _add_sitemap_image(
            entry,
            campaign.image_url,
            title=f"{campaign.name} Kick drop campaign",
            caption=campaign.rule_name or campaign.name,
        )
        for reward in getattr(campaign, "rewards_ordered", []):
            _add_sitemap_image(
                entry,
                reward.image_best_url,
                title=f"{reward.name} Kick drop reward",
                caption=reward.name,
            )
        sitemap_urls.append(entry)

    kick_categories: QuerySet[KickCategory] = KickCategory.objects.order_by()
    for category in kick_categories:
        full_url = f"{base_url}{reverse('kick:game_detail', args=[category.kick_id])}"
        entry = {"loc": full_url}
        if category.updated_at:
            entry["lastmod"] = category.updated_at.isoformat()
        _add_sitemap_image(
            entry,
            category.image_url,
            title=f"{category.name} Kick game artwork",
            caption=f"{category.name} Kick category",
        )
        sitemap_urls.append(entry)

    kick_organizations: QuerySet[KickOrganization] = KickOrganization.objects.order_by()
    for org in kick_organizations:
        full_url = (
            f"{base_url}{reverse('kick:organization_detail', args=[org.kick_id])}"
        )
        entry = {"loc": full_url}
        if org.updated_at:
            entry["lastmod"] = org.updated_at.isoformat()
        _add_sitemap_image(
            entry,
            org.logo_url,
            title=f"{org.name} logo",
            caption=f"{org.name} Kick organization",
        )
        sitemap_urls.append(entry)

    xml_content: str = _render_urlset_xml(sitemap_urls)
    return HttpResponse(xml_content, content_type="application/xml")


# MARK: /sitemap-chzzk.xml
def sitemap_chzzk_view(request: HttpRequest) -> HttpResponse:
    """Sitemap containing Chzzk campaign, game, and category pages.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered sitemap XML.
    """
    base_url: str = _build_base_url().rstrip("/")
    sitemap_urls: list[SitemapUrlEntry] = []

    campaigns: QuerySet[ChzzkCampaign] = (
        ChzzkCampaign.objects
        .exclude(state="TESTING")
        .only(
            "campaign_no",
            "title",
            "scraped_at",
            "image_url",
            "image_file",
            "image_width",
            "image_height",
        )
        .prefetch_related(
            Prefetch(
                "rewards",
                queryset=ChzzkReward.objects.only(
                    "id",
                    "campaign_id",
                    "reward_no",
                    "title",
                    "image_url",
                    "image_file",
                    "image_width",
                    "image_height",
                ).order_by("reward_no"),
            ),
        )
        .order_by()
    )
    for campaign in campaigns:
        campaign_path: str = reverse(
            "chzzk:campaign_detail",
            args=[campaign.campaign_no],
        )
        entry: SitemapUrlEntry = {"loc": f"{base_url}{campaign_path}"}
        if campaign.scraped_at:
            entry["lastmod"] = campaign.scraped_at.isoformat()
        _add_sitemap_image(
            entry,
            campaign.image_best_url,
            title=f"{campaign.title} Chzzk drop campaign",
            caption=campaign.title,
        )
        for reward in campaign.rewards.all():
            _add_sitemap_image(
                entry,
                reward.image_best_url,
                title=f"{reward.title} Chzzk drop reward",
                caption=reward.title,
            )
        sitemap_urls.append(entry)

    latest_campaign = (
        ChzzkCampaign.objects
        .filter(
            category_type=OuterRef("category_type"),
            category_id=OuterRef("category_id"),
        )
        .exclude(state="TESTING")
        .order_by("-start_date")
    )
    categories = (
        ChzzkCampaign.objects
        .exclude(state="TESTING")
        .values("category_type", "category_id")
        .annotate(
            lastmod=Max("scraped_at"),
            latest_image_url=Subquery(latest_campaign.values("image_url")[:1]),
            latest_image_file=Subquery(latest_campaign.values("image_file")[:1]),
            latest_title=Subquery(latest_campaign.values("title")[:1]),
        )
        .order_by()
    )
    for category in categories:
        category_type: str = category["category_type"] or ""
        category_id: str = category["category_id"] or ""
        if not category_type or not category_id:
            continue

        if category_type.casefold() == "game":
            path: str = reverse("chzzk:game_detail", args=[category_id])
        else:
            path = reverse(
                "chzzk:category_detail",
                args=[category_type, category_id],
            )
        entry: SitemapUrlEntry = {"loc": f"{base_url}{path}"}
        if category["lastmod"]:
            entry["lastmod"] = category["lastmod"].isoformat()
        latest_image_file: str = category["latest_image_file"] or ""
        latest_image_url: str = category["latest_image_url"] or ""
        category_image: str = (
            f"{settings.MEDIA_URL.rstrip('/')}/{latest_image_file.lstrip('/')}"
            if latest_image_file
            else latest_image_url
        )
        latest_title: str = category["latest_title"] or category_id
        _add_sitemap_image(
            entry,
            category_image,
            title=f"{latest_title} Chzzk drop campaign",
            caption=f"{category_id} Chzzk category artwork",
        )
        sitemap_urls.append(entry)

    xml_content: str = _render_urlset_xml(sitemap_urls)
    return HttpResponse(xml_content, content_type="application/xml")


# MARK: /sitemap-youtube.xml
def sitemap_youtube_view(request: HttpRequest) -> HttpResponse:
    """Sitemap containing the YouTube page(s).

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered sitemap XML.
    """
    base_url: str = _build_base_url()
    sitemap_urls: list[SitemapUrlEntry] = [
        {"loc": f"{base_url}{reverse('youtube:index')}"},
    ]

    xml_content: str = _render_urlset_xml(sitemap_urls)
    return HttpResponse(xml_content, content_type="application/xml")


# MARK: /about/
def about_view(request: HttpRequest) -> HttpResponse:
    """Static about page with project description and contact information.

    Args:
        request: The HTTP request object.

    Returns:
        HttpResponse: The rendered about page.
    """
    about_url: str = build_absolute_uri(reverse("core:about"))
    seo_context: dict[str, Any] = _build_seo_context(
        page_title="About TTVDrops - Twitch, Kick and Chzzk Drops Archive",
        page_description=(
            "Track limited-time free rewards across Twitch, Kick, Chzzk, and YouTube."
        ),
        page_url=about_url,
        robots_directive="index, follow",
        schema_data={
            "@context": "https://schema.org",
            "@type": "AboutPage",
            "name": "About TTVDrops",
            "url": about_url,
            "description": (
                "Track limited-time free rewards across Twitch, Kick, Chzzk, "
                "and YouTube."
            ),
        },
    )

    return render(
        request,
        "core/about.html",
        seo_context,
    )


# MARK: /privacy/
def privacy_view(request: HttpRequest) -> HttpResponse:
    """Static privacy policy page.

    Args:
        request: The HTTP request object.

    Returns:
        HttpResponse: The rendered privacy policy page.
    """
    privacy_url: str = build_absolute_uri(reverse("core:privacy"))
    site_url: str = build_absolute_uri("/")
    seo_context: dict[str, Any] = _build_seo_context(
        page_title="Privacy Policy - TTVDrops",
        page_description=(
            "TTVDrops has no accounts, analytics, ads, or tracking cookies. See "
            "what technical logs, Cloudflare, Sentry, and third-party embeds may "
            "process."
        ),
        page_url=privacy_url,
        robots_directive="index, follow",
        schema_data={
            "@context": "https://schema.org",
            "@type": "WebPage",
            "@id": privacy_url,
            "name": "Privacy Policy",
            "url": privacy_url,
            "description": (
                "TTVDrops has no accounts, analytics, ads, or tracking cookies. "
                "The policy covers technical logs, error reporting, and "
                "third-party embeds."
            ),
            "inLanguage": "en",
            "dateModified": "2026-12-26",
            "isPartOf": {
                "@type": "WebSite",
                "@id": f"{site_url}#website",
                "name": "TTVDrops",
                "url": site_url,
            },
        },
        breadcrumb_schema={
            "@context": "https://schema.org",
            "@type": "BreadcrumbList",
            "itemListElement": [
                {
                    "@type": "ListItem",
                    "position": 1,
                    "name": "Home",
                    "item": site_url,
                },
                {
                    "@type": "ListItem",
                    "position": 2,
                    "name": "Privacy Policy",
                    "item": privacy_url,
                },
            ],
        },
    )

    return render(
        request,
        "core/privacy.html",
        seo_context,
    )


# MARK: /terms/
def terms_view(request: HttpRequest) -> HttpResponse:
    """Static terms of service page.

    Args:
        request: The HTTP request object.

    Returns:
        HttpResponse: The rendered terms of service page.
    """
    terms_url: str = build_absolute_uri(reverse("core:terms"))
    site_url: str = build_absolute_uri("/")
    seo_context: dict[str, Any] = _build_seo_context(
        page_title="Terms of Service - TTVDrops",
        page_description=(
            "Plain-language terms for TTVDrops: an independent archive with CC0 "
            "data, MIT code, datasets for bulk use, and campaign information "
            "provided as-is."
        ),
        page_url=terms_url,
        robots_directive="index, follow",
        schema_data={
            "@context": "https://schema.org",
            "@type": "WebPage",
            "@id": terms_url,
            "name": "Terms of Service",
            "url": terms_url,
            "description": (
                "Plain-language terms for TTVDrops: independent archive, CC0 "
                "data, MIT code, datasets for bulk use, and information "
                "provided as-is."
            ),
            "inLanguage": "en",
            "dateModified": "2026-12-26",
            "isPartOf": {
                "@type": "WebSite",
                "@id": f"{site_url}#website",
                "name": "TTVDrops",
                "url": site_url,
            },
        },
        breadcrumb_schema={
            "@context": "https://schema.org",
            "@type": "BreadcrumbList",
            "itemListElement": [
                {
                    "@type": "ListItem",
                    "position": 1,
                    "name": "Home",
                    "item": site_url,
                },
                {
                    "@type": "ListItem",
                    "position": 2,
                    "name": "Terms of Service",
                    "item": terms_url,
                },
            ],
        },
    )

    return render(
        request,
        "core/terms.html",
        seo_context,
    )


# MARK: /site.webmanifest
def web_app_manifest_view(request: HttpRequest) -> HttpResponse:
    """Serve the web app manifest with the MIME type browsers require.

    Args:
        request: The HTTP request object.

    Returns:
        HttpResponse: The manifest as JSON.
    """
    manifest_path: Path = settings.BASE_DIR / "static" / "site.webmanifest"
    response = HttpResponse(
        manifest_path.read_bytes(),
        content_type="application/manifest+json",
    )
    # Browsers cache manifests aggressively and an installed app can keep the
    # old icon URLs for a long time. Always revalidate so fixes reach users.
    response["Cache-Control"] = "no-cache"
    return response


# MARK: /robots.txt
def robots_txt_view(request: HttpRequest) -> HttpResponse:
    """Serve the robots.txt crawl rules from the site root.

    Args:
        request: The HTTP request object.

    Returns:
        HttpResponse: The robots.txt plain-text document.
    """
    robots_path: Path = settings.BASE_DIR / "static" / "robots.txt"
    response = HttpResponse(
        robots_path.read_bytes(),
        content_type="text/plain",
    )
    response["Cache-Control"] = "public, max-age=3600"
    return response


# MARK: /sw.js
def service_worker_view(request: HttpRequest) -> HttpResponse:
    """Serve the service worker that powers offline support and app installation.

    Args:
        request: The HTTP request object.

    Returns:
        HttpResponse: The service worker JavaScript.
    """
    response = render(
        request,
        "sw.js",
        {"release": settings.PAGE_CACHE_RELEASE},
        content_type="text/javascript",
    )
    # Browsers must revalidate the service worker so updates are picked up.
    response["Cache-Control"] = "no-cache"
    response["Service-Worker-Allowed"] = "/"
    return response


# MARK: /offline/
def offline_view(request: HttpRequest) -> HttpResponse:
    """Serve the offline fallback page cached by the service worker.

    Args:
        request: The HTTP request object.

    Returns:
        HttpResponse: The rendered offline page.
    """
    return render(request, "core/offline.html")


# MARK: /docs/rss/
def docs_rss_view(request: HttpRequest) -> HttpResponse:
    """View for /docs/rss that lists all available feeds and explains how to use them.

    Args:
        request: The HTTP request object.

    Returns:
        HttpResponse: The rendered documentation page.
    """
    now: datetime.datetime = timezone.now()
    sample_game: Game | None = (
        Game.objects
        .filter(drop_campaigns__start_at__lte=now, drop_campaigns__end_at__gte=now)
        .distinct()
        .first()
    )

    seo_context: dict[str, Any] = _build_seo_context(
        page_title="RSS and Atom Feed Documentation for TTVDrops",
        page_description="Documentation for the RSS feeds available on ttvdrops.org, including how to use them and what data they contain.",
        page_url=build_absolute_uri(reverse("core:docs_rss")),
    )

    return render(
        request,
        "core/docs_rss.html",
        {
            "game": sample_game,
            **seo_context,
        },
    )


# MARK: /docs/mcp/
def docs_mcp_view(request: HttpRequest) -> HttpResponse:
    """View for /docs/mcp that documents the MCP server and its tools.

    Args:
        request: The HTTP request object.

    Returns:
        HttpResponse: The rendered documentation page.
    """
    seo_context: dict[str, Any] = _build_seo_context(
        page_title="MCP Server Documentation - TTVDrops",
        page_description=(
            "Connect AI clients to the TTVDrops MCP server at /mcp. Search "
            "Twitch, Kick, and Chzzk drops, rewards, games, and organizations."
        ),
        page_url=build_absolute_uri(reverse("core:docs_mcp")),
    )

    return render(
        request,
        "core/docs_mcp.html",
        {
            "mcp_url": build_absolute_uri("/mcp"),
            "mcp_server_card_url": build_absolute_uri(
                reverse("core:mcp_server_card"),
            ),
            "mcp_tools": documented_tools(),
            **seo_context,
        },
    )


# MARK: /.well-known/api-catalog
def api_catalog_view(request: HttpRequest) -> HttpResponse:
    """Serve an RFC 9727 API catalog for automated API discovery.

    Args:
        request: The HTTP request object.

    Returns:
        HttpResponse: The API catalog as an application/linkset+json document.
    """
    catalog: dict[str, list[dict[str, Any]]] = {
        "linkset": [
            {
                "anchor": build_absolute_uri("/api/v1/"),
                "service-desc": [
                    {
                        "href": build_absolute_uri("/api/v1/openapi.json"),
                        "type": "application/json",
                    },
                ],
                "service-doc": [
                    {
                        "href": build_absolute_uri("/api/v1/docs/"),
                        "type": "text/html",
                    },
                ],
            },
            {
                "anchor": build_absolute_uri("/mcp"),
                "service-desc": [
                    {
                        "href": build_absolute_uri(
                            reverse("core:mcp_server_card"),
                        ),
                        "type": "application/json",
                    },
                ],
                "service-doc": [
                    {
                        "href": build_absolute_uri(reverse("core:docs_mcp")),
                        "type": "text/html",
                    },
                ],
            },
        ],
    }
    response = HttpResponse(
        json.dumps(catalog, indent=2),
        content_type="application/linkset+json",
    )
    response["Access-Control-Allow-Origin"] = "*"
    response["Access-Control-Allow-Methods"] = "GET, HEAD"
    response["Access-Control-Allow-Headers"] = "Content-Type"
    response["Cache-Control"] = "public, max-age=3600"
    response["Link"] = (
        f'<{build_absolute_uri("/.well-known/api-catalog")}>; rel="api-catalog"'
    )
    return response


# MARK: /.well-known/mcp/server-card.json
def mcp_server_card_view(request: HttpRequest) -> HttpResponse:
    """Serve a machine-readable MCP server card for discovery clients.

    Args:
        request: The HTTP request object.

    Returns:
        HttpResponse: The server card as JSON.
    """
    response = HttpResponse(
        json.dumps(server_card(), indent=2),
        content_type="application/json",
    )
    response["Access-Control-Allow-Origin"] = "*"
    response["Access-Control-Allow-Methods"] = "GET"
    response["Access-Control-Allow-Headers"] = "Content-Type"
    response["Cache-Control"] = "public, max-age=3600"
    return response


# MARK: /llms.txt
def _llms_index_text() -> str:
    """Build the concise llms.txt index for LLM and agent discovery.

    Returns:
        Markdown text following the llms.txt convention.
    """
    tools: str = ", ".join(tool["name"] for tool in documented_tools())
    lines: list[str] = [
        "# TTVDrops",
        "",
        (
            "> TTVDrops tracks limited-time free drops, rewards, and campaigns "
            "across Twitch, Kick, and Chzzk. It keeps a searchable historical "
            "archive and publishes RSS/Atom feeds, a JSON API, an MCP server, "
            "and CC0 datasets."
        ),
        "",
        (
            "TTVDrops is a public, read-only resource. No API key or "
            "authentication is required. Prefer the JSON API, MCP server, "
            "feeds, or datasets for structured access instead of scraping HTML."
        ),
        "",
        "## Documentation",
        "",
        (
            f"- [About]({build_absolute_uri(reverse('core:about'))}): "
            "What the site tracks, licensing, and contact information."
        ),
        (
            f"- [RSS and Atom feeds]({build_absolute_uri(reverse('core:docs_rss'))}): "
            "Feed formats, Discord-flavoured feeds, options, and every feed URL."
        ),
        (
            f"- [MCP server documentation]({build_absolute_uri(reverse('core:docs_mcp'))}): "
            "How to connect an MCP client and the available tools."
        ),
        (
            f"- [API v1 documentation]({build_absolute_uri(reverse('api-v1:openapi-view'))}): "
            "Interactive Swagger documentation for the JSON API."
        ),
        (
            f"- [OpenAPI schema]({build_absolute_uri(reverse('api-v1:openapi-json'))}): "
            "Machine-readable OpenAPI description of API v1."
        ),
        (
            f"- [API catalog]({build_absolute_uri(reverse('core:api_catalog'))}): "
            "RFC 9727 linkset describing the API and MCP server."
        ),
        (
            f"- [Datasets]({build_absolute_uri(reverse('core:dataset_backups'))}): "
            "Downloadable historical dataset backups released under CC0."
        ),
        (
            f"- [Full documentation]({build_absolute_uri(reverse('core:llms_full_txt'))}): "
            "Complete LLM-oriented reference with all tools, endpoints, feeds, "
            "data sources, and related projects."
        ),
        "",
        "## Key facts",
        "",
        "- Read-only; no authentication or API key is required.",
        "- API requests: keep automated traffic to about one request per second.",
        "- Prefer MCP, JSON API, feeds, or datasets over scraping HTML.",
        "- Dates are ISO 8601; timestamps are UTC unless an offset is supplied.",
        "- Campaign status values: `active`, `upcoming`, `expired`, `unknown`.",
        "- Campaign metadata is CC0; source code is MIT.",
        "",
        "## MCP server",
        "",
        (
            f"- [MCP endpoint]({build_absolute_uri('/mcp')}): "
            "Read-only Streamable HTTP MCP server. Tools: "
            f"{tools}."
        ),
        (
            f"- [MCP server card]({build_absolute_uri(reverse('core:mcp_server_card'))}): "
            "Machine-readable server metadata for discovery clients."
        ),
        "",
        "## Data access",
        "",
        (
            f"- [JSON API v1]({build_absolute_uri('/api/v1/')}): "
            "Campaigns, games, benefits, organizations, channels, and rewards "
            "for Twitch, Kick, and Chzzk."
        ),
        (
            f"- [Campaign feed (RSS)]({build_absolute_uri(reverse('core:campaign_feed'))}): "
            "All active Twitch campaigns. Atom and Discord-flavoured variants exist."
        ),
        (
            f"- [Kick campaign feed (RSS)]({build_absolute_uri(reverse('kick:campaign_feed'))}) "
            "and "
            f"[Chzzk campaign feed (RSS)]({build_absolute_uri(reverse('chzzk:campaign_feed'))})."
        ),
        (
            f"- [Datasets]({build_absolute_uri(reverse('core:dataset_backups'))}): "
            "Compressed SQL/JSON backups for bulk historical analysis."
        ),
        "",
        "## Data sources",
        "",
        (
            "- Twitch drops and reward campaigns: "
            "[SunkwiBOT/twitch-drops-api](https://github.com/SunkwiBOT/twitch-drops-api) "
            "(`drops.json`, `rewards.json`, and historical commits), plus Twitch "
            "Helix API data for chat badges and community TwitchDropsMiner history."
        ),
        (
            "- Kick drops: public "
            "[Kick campaigns API](https://web.kick.com/api/v1/drops/campaigns)."
        ),
        (
            "- Chzzk drops: public Chzzk drops API endpoints at "
            "`api.chzzk.naver.com` (v1 and v2)."
        ),
        "",
        "## Similar projects",
        "",
        "- [twitchdrops.app](https://twitchdrops.app/)",
        "- [Twitch Drops by Fenris Apps](https://twitch-drops.fenrisapps.com/)",
        (
            "- [twitch-drops-api]"
            "(https://github.com/SunkwiBOT/twitch-drops-api) "
            "(also an upstream data source)"
        ),
        "- [Drop Hunter](https://drophunter.app/?src=ttvdrops.org)",
        "- [BadgeEmoteHQ](https://badgeemotehq.hipdiscovery.com/twitch)",
        "- [Drop Lookout](https://www.botscabin.com/drop-lookout)",
        "- [DropScope](https://www.dropscope.games/)",
        "- [ttv-alerts](https://ttv-alerts.com/)",
        "- [kick-alerts](https://kick-alerts.com/)",
        "",
        "## Optional",
        "",
        f"- [Privacy Policy]({build_absolute_uri(reverse('core:privacy'))})",
        f"- [Terms of Service]({build_absolute_uri(reverse('core:terms'))})",
        ("- [Source code](https://github.com/TheLovinator1/ttvdrops): MIT licensed."),
        (
            "- Contact: [tlovinator@gmail.com](mailto:tlovinator@gmail.com) "
            "or [TheLovinator on Discord]"
            "(https://discord.com/users/126462229892694018)"
        ),
        "",
    ]
    return "\n".join(lines)


def _llms_full_text() -> str:
    """Build the extended llms-full.txt reference for LLMs and agents.

    Returns:
        Markdown text with the complete site, API, feed, MCP, dataset, source,
        and related-project reference.
    """
    base: str = build_absolute_uri("/")
    lines: list[str] = [
        "# TTVDrops - Full Reference",
        "",
        (
            "> TTVDrops tracks limited-time free drops, rewards, and campaigns "
            "across Twitch, Kick, and Chzzk, including past campaigns in a "
            "searchable historical archive."
        ),
        "",
        (
            f"Website: [ttvdrops.org]({base})\n"
            "Source code (MIT): "
            "[GitHub repository](https://github.com/TheLovinator1/ttvdrops)\n"
            "Data license: CC0 1.0 Universal\n"
            "Contact: [tlovinator@gmail.com](mailto:tlovinator@gmail.com), "
            "[TheLovinator on Discord]"
            "(https://discord.com/users/126462229892694018)"
        ),
        "",
        "## Overview",
        "",
        (
            "Streaming platforms publish limited-time drop campaigns containing "
            "free in-game items, channel perks, and other rewards. Each campaign "
            "has start and end dates and requirements such as watching a "
            "streamer for a set number of minutes or subscribing to a channel. "
            "TTVDrops collects campaigns from Twitch, Kick, and Chzzk, keeps "
            "expired campaigns searchable, and exposes the data through HTML "
            "pages, RSS/Atom/Discord feeds, a JSON API, an MCP server, and "
            "downloadable datasets."
        ),
        "",
        "## Using the data",
        "",
        "- Read-only and unauthenticated: no API key, token, or account is needed.",
        (
            "- Prefer the MCP server, JSON API, feeds, or datasets for structured "
            "access; avoid scraping HTML pages."
        ),
        "- Keep automated API traffic to about one request per second.",
        "- Feeds have no strict rate limit, but avoid excessive polling.",
        (
            "- Dates are ISO 8601. Timestamps are UTC unless an explicit offset "
            "is supplied, and date fields can be `null` when the upstream source "
            "does not provide them."
        ),
        (
            "- Personal data is minimal; collections, caching, and privacy "
            "practices are described in the privacy policy and terms of service."
        ),
        (
            "- Data comes from public upstream sources and may contain mistakes "
            "or gaps. Linked images, logos, and trademarks may be subject to "
            "separate rights."
        ),
        "",
        "## Key concepts",
        "",
        (
            "- **Drop campaign**: A Twitch drop campaign (or the equivalent Kick "
            "or Chzzk campaign) with start/end dates, a game/category, an "
            "optional organization, allowed channels, drops/rewards, and "
            "watch or subscription requirements."
        ),
        (
            "- **Reward campaign**: A Twitch campaign type with rewards, "
            "represented separately from drop campaigns in the API and feeds."
        ),
        (
            "- **Site-wide reward / brand reward**: Reward campaigns not tied to "
            "a specific game; site-wide rewards are their own feed, and reward "
            "campaigns without a game (brand rewards) have another feed."
        ),
        (
            "- **Drop / reward / benefit**: A campaign contains time-based drops "
            "or rewards; drops are linked to benefits (the actual items) with "
            "requirements such as watch time, subscriptions, or badges."
        ),
        (
            "- **Game / category**: Twitch calls them games; Kick and Chzzk "
            "expose them as categories or games depending on the API."
        ),
        (
            "- **Organization**: Publisher, developer, or brand associated with "
            "a game or campaign."
        ),
        (
            "- **Channel**: A streaming channel that can be eligible for a "
            "campaign or associated with a reward."
        ),
        (
            "- **Chat badges**: Twitch chat badge sets tracked separately and "
            "available through the Twitch API endpoints and badge pages."
        ),
        (
            "- **Status values**: `active` (running now), `upcoming` (starts in "
            "the future), `expired` (ended), and `unknown` (missing or "
            "incomplete dates). Unknown-status campaigns are excluded from "
            "status-based API filters."
        ),
        "",
        "### Main pages",
        "",
        f"- [Dashboard]({build_absolute_uri(reverse('core:dashboard'))})",
        f"- [Search]({build_absolute_uri(reverse('core:search'))})",
        f"- [Twitch]({build_absolute_uri(reverse('twitch:dashboard'))})",
        f"- [Kick]({build_absolute_uri(reverse('kick:dashboard'))})",
        f"- [Chzzk]({build_absolute_uri(reverse('chzzk:dashboard'))})",
        f"- [Facepunch archive]({build_absolute_uri(reverse('facepunch:list'))})",
        f"- [Overwatch rewards archive]({build_absolute_uri(reverse('overwatch:list'))})",
        f"- [YouTube]({build_absolute_uri(reverse('youtube:index'))})",
        (
            f"- [Datasets]({build_absolute_uri(reverse('core:dataset_backups'))}): "
            "Downloadable historical dataset backups under CC0."
        ),
        f"- [About]({build_absolute_uri(reverse('core:about'))})",
        f"- [Privacy]({build_absolute_uri(reverse('core:privacy'))})",
        f"- [Terms]({build_absolute_uri(reverse('core:terms'))})",
        "",
        "### Canonical page URL patterns",
        "",
        "- Twitch campaign: `/twitch/campaigns/{twitch_id}/`",
        "- Twitch reward campaign: `/twitch/reward-campaigns/{twitch_id}/`",
        "- Twitch game: `/twitch/games/{twitch_id}/`",
        "- Twitch organization: `/twitch/organizations/{twitch_id}/`",
        "- Twitch channel: `/twitch/channels/{twitch_id}/`",
        "- Twitch benefit: `/twitch/benefits/{twitch_id}/`",
        "- Twitch chat badge set: `/twitch/badges/{set_id}/`",
        "- Kick campaign: `/kick/campaigns/{kick_id}/`",
        "- Kick game/category: `/kick/games/{kick_id}/`",
        "- Kick organization: `/kick/organizations/{kick_id}/`",
        "- Chzzk campaign: `/chzzk/campaigns/{campaign_no}/`",
        "- Chzzk game: `/chzzk/games/{category_id}/`",
        "- Chzzk category: `/chzzk/categories/{category_type}/{category_id}/`",
        "",
        "## JSON API v1",
        "",
        f"- [Base URL]({build_absolute_uri('/api/v1/')})",
        (f"- [Documentation]({build_absolute_uri(reverse('api-v1:openapi-view'))})"),
        (f"- [OpenAPI schema]({build_absolute_uri(reverse('api-v1:openapi-json'))})"),
        (f"- [API catalog]({build_absolute_uri(reverse('core:api_catalog'))})"),
        "",
        (
            "The API is read-only and unauthenticated. Keep automated requests "
            "to about one request per second, and use the CC0 datasets for bulk "
            "analysis. List responses generally use the shape "
            "`{total, page, page_size, items}` and accept `page` and "
            "`page_size` (minimum 1, maximum 500). Use the OpenAPI schema for "
            "complete parameter and response field definitions."
        ),
        "",
        "### Cross-platform API endpoints",
        "",
        "- `GET /api/v1/latest-drop/` - the most recently added drop or reward campaign and when it was added; optional `platform` filter: `all`, `twitch`, `kick`, `chzzk`.",
        (
            "- `GET /api/v1/campaign-urls/` - all distinct external campaign URLs, "
            "including source websites. By default, each item has a `url` and its "
            "`sources` with campaign IDs and fields. Add `?urls_only=true` or "
            "`?urls_only` for a JSON array of URL strings. All URL lists include expired campaigns, "
            "return all results in one response and accept the same `platform` "
            "filter as `latest-drop`."
        ),
        "- `GET /api/v1/campaign-urls/details/` - official details pages, including Chzzk desktop and mobile links.",
        "- `GET /api/v1/campaign-urls/connect/` - account linking pages.",
        "- `GET /api/v1/campaign-urls/rewards/` - Twitch reward information and redemption pages.",
        "",
        "### Twitch API endpoints",
        "",
        "- [Twitch API base]({twitch_base})".format(
            twitch_base=build_absolute_uri("/api/v1/twitch/"),
        ),
        (
            "- `GET /api/v1/twitch/campaigns/` - paginated drop campaigns; "
            "filters: `page`, `page_size`, `game` (Twitch game ID), `status`."
        ),
        "- `GET /api/v1/twitch/campaigns/{twitch_id}/` - one campaign with drops, benefits, channels, and requirements.",
        (
            "- `GET /api/v1/twitch/benefits/` - paginated benefits; filters: "
            "`page`, `page_size`, `search`, `distribution_type`, `game`, "
            "`sort` (`created`, `name`, `campaigns`, `drops`)."
        ),
        "- `GET /api/v1/twitch/benefits/{twitch_id}/` - one benefit with campaigns and drops.",
        "- `GET /api/v1/twitch/games/` and `GET /api/v1/twitch/games/{twitch_id}/` - games with campaign counts and details.",
        "- `GET /api/v1/twitch/organizations/` and `GET /api/v1/twitch/organizations/{twitch_id}/` - organizations and their games/campaigns.",
        "- `GET /api/v1/twitch/channels/` (supports `search`) and `GET /api/v1/twitch/channels/{twitch_id}/` - channels and campaigns.",
        "- `GET /api/v1/twitch/reward-campaigns/` (filters: `page`, `page_size`, `game`, `status`) and `GET /api/v1/twitch/reward-campaigns/{twitch_id}/` - reward campaigns.",
        "- `GET /api/v1/twitch/badges/` and `GET /api/v1/twitch/badges/{set_id}/` - chat badge sets and details.",
        "",
        "### Kick API endpoints",
        "",
        "- [Kick API base]({kick_base})".format(
            kick_base=build_absolute_uri("/api/v1/kick/"),
        ),
        "- `GET /api/v1/kick/` - aggregate campaign, organization, category, and channel counts.",
        (
            "- `GET /api/v1/kick/campaigns/` - paginated campaigns; filters: "
            "`page`, `page_size`, `status`, `game` (Kick category ID), "
            "`organization` (Kick organization ID), `search`."
        ),
        "- `GET /api/v1/kick/campaigns/{kick_id}/` - one campaign with channels and rewards.",
        "- `GET /api/v1/kick/games/` (supports `search`) and `GET /api/v1/kick/games/{kick_id}/` - categories/games and campaigns.",
        "- `GET /api/v1/kick/organizations/` (supports `search`) and `GET /api/v1/kick/organizations/{kick_id}/` - organizations and campaigns.",
        "",
        "### Chzzk API endpoints",
        "",
        "- [Chzzk API base]({chzzk_base})".format(
            chzzk_base=build_absolute_uri("/api/v1/chzzk/"),
        ),
        "- `GET /api/v1/chzzk/` - aggregate campaign and reward counts.",
        (
            "- `GET /api/v1/chzzk/campaigns/` - paginated campaigns; filters: "
            "`page`, `page_size`, `status`, `category_type`, `category_id`, "
            "`search`."
        ),
        "- `GET /api/v1/chzzk/campaigns/{campaign_no}/` - one campaign with its rewards.",
        "",
        "### Facepunch API endpoints",
        "",
        f"- [Rust campaign archive]({build_absolute_uri(reverse('facepunch:list'))})",
        "- `GET /api/v1/facepunch/` - capture totals and unique file and video counts.",
        (
            "- `GET /api/v1/facepunch/snapshots/` - newest captures first. "
            "Use `page`, `page_size` and filters for `platform`, `campaign` "
            "(platform ID), `benefit` (Twitch ID) or `reward` (Kick ID)."
        ),
        "- `GET /api/v1/facepunch/snapshots/latest/` - latest capture matching the same filters.",
        (
            "- `GET /api/v1/facepunch/snapshots/{snapshot_id}/` - one capture with "
            "claim counts, campaign IDs and links to the original HTML and saved files."
        ),
        "",
        "### Overwatch API endpoints",
        "",
        f"- [Overwatch rewards archive]({build_absolute_uri(reverse('overwatch:list'))})",
        "- `GET /api/v1/overwatch/` - capture totals and unique image counts.",
        (
            "- `GET /api/v1/overwatch/snapshots/` - newest captures first. "
            "Use `page`, `page_size` and filters for `campaign` or `benefit` IDs."
        ),
        "- `GET /api/v1/overwatch/snapshots/latest/` - latest capture matching the same filters.",
        (
            "- `GET /api/v1/overwatch/snapshots/{snapshot_id}/` - one capture with "
            "dated reward groups, watch-time labels, FAQ and links to original media."
        ),
        "",
        "## MCP server",
        "",
        f"- [MCP endpoint]({build_absolute_uri('/mcp')})",
        "- Transport: Streamable HTTP",
        "- Authentication: none (read-only)",
        (f"- [MCP documentation]({build_absolute_uri(reverse('core:docs_mcp'))})"),
        (f"- [Server card]({build_absolute_uri(reverse('core:mcp_server_card'))})"),
        "",
        (
            "The MCP server exposes search and lookup tools over the campaign "
            "archive. Dates are ISO 8601 and timestamps are UTC unless an "
            "offset is supplied. Search tools return at most 100 campaigns per "
            "call; use the limit parameter to narrow large result sets. Full "
            "input/output JSON schemas are available over the protocol with "
            "`tools/list`."
        ),
        "",
        "### Available MCP tools",
        "",
    ]
    lines.extend(
        f"- `{tool['name']}`: {tool['description']}" for tool in documented_tools()
    )
    lines.extend([
        "",
        "Example client configuration:",
        "",
        "```json",
        "{",
        '  "mcpServers": {',
        '    "ttvdrops": {',
        '      "type": "http",',
        f'      "url": "{build_absolute_uri("/mcp")}"',
        "    }",
        "  }",
        "}",
        "```",
        "",
        "Example JSON-RPC tool call over Streamable HTTP:",
        "",
        "```json",
        "{",
        '  "jsonrpc": "2.0",',
        '  "id": 1,',
        '  "method": "tools/call",',
        '  "params": {',
        '    "name": "search_drops",',
        '    "arguments": {"platform": "twitch", "status": "active", "limit": 5}',
        "  }",
        "}",
        "```",
        "",
        "## RSS, Atom, and Discord feeds",
        "",
        (
            f"See the [RSS and Atom feed documentation]"
            f"({build_absolute_uri(reverse('core:docs_rss'))}). "
            "Every feed is available as RSS 2.0, Atom 1.0, and a "
            "Discord-flavoured Atom variant whose timestamps use Discord "
            "relative-time syntax. Feeds have no authentication and no strict "
            "rate limit, though excessive polling is discouraged. Feed options "
            "include `?limit=` (most feeds), `?hide_paid=1` (Twitch campaign "
            "feeds), and `?hide_badges=1` (Twitch and Kick campaign feeds)."
        ),
        "",
        "### Twitch feeds",
        "",
        (
            "- Campaigns: "
            f"[RSS]({build_absolute_uri(reverse('core:campaign_feed'))}), "
            f"[Atom]({build_absolute_uri(reverse('core:campaign_feed_atom'))}), "
            f"[Discord]({build_absolute_uri(reverse('core:campaign_feed_discord'))})"
        ),
        (
            "- Games: "
            f"[RSS]({build_absolute_uri(reverse('core:game_feed'))}), "
            f"[Atom]({build_absolute_uri(reverse('core:game_feed_atom'))}), "
            f"[Discord]({build_absolute_uri(reverse('core:game_feed_discord'))})"
        ),
        (
            "- Organizations: "
            f"[RSS]({build_absolute_uri(reverse('core:organization_feed'))}), "
            f"[Atom]({build_absolute_uri(reverse('core:organization_feed_atom'))}), "
            f"[Discord]({build_absolute_uri(reverse('core:organization_feed_discord'))})"
        ),
        (
            "- Reward campaigns: "
            f"[RSS]({build_absolute_uri(reverse('core:reward_campaign_feed'))}), "
            f"[Atom]({build_absolute_uri(reverse('core:reward_campaign_feed_atom'))}), "
            f"[Discord]({build_absolute_uri(reverse('core:reward_campaign_feed_discord'))})"
        ),
        (
            "- Site-wide rewards: "
            f"[RSS]({build_absolute_uri(reverse('core:sitewide_reward_feed'))}), "
            f"[Atom]({build_absolute_uri(reverse('core:sitewide_reward_feed_atom'))}), "
            f"[Discord]({build_absolute_uri(reverse('core:sitewide_reward_feed_discord'))})"
        ),
        (
            "- Rewards without a game / brand rewards: "
            f"[RSS]({build_absolute_uri(reverse('core:game_less_reward_feed'))}), "
            f"[Atom]({build_absolute_uri(reverse('core:game_less_reward_feed_atom'))}), "
            f"[Discord]({build_absolute_uri(reverse('core:game_less_reward_feed_discord'))})"
        ),
        (
            "- Per-game campaign feeds: `/rss/games/<twitch_id>/campaigns/`, "
            "`/atom/games/<twitch_id>/campaigns/`, and "
            "`/discord/games/<twitch_id>/campaigns/`."
        ),
        (
            "- Per-game reward feeds: `/rss/games/<twitch_id>/rewards/`, "
            "`/atom/games/<twitch_id>/rewards/`, and "
            "`/discord/games/<twitch_id>/rewards/`."
        ),
        "",
        "### Kick feeds",
        "",
        (
            "- Campaigns: "
            f"[RSS]({build_absolute_uri(reverse('kick:campaign_feed'))}), "
            f"[Atom]({build_absolute_uri(reverse('kick:campaign_feed_atom'))}), "
            f"[Discord]({build_absolute_uri(reverse('kick:campaign_feed_discord'))})"
        ),
        (
            "- Games: "
            f"[RSS]({build_absolute_uri(reverse('kick:game_feed'))}), "
            f"[Atom]({build_absolute_uri(reverse('kick:game_feed_atom'))}), "
            f"[Discord]({build_absolute_uri(reverse('kick:game_feed_discord'))})"
        ),
        (
            "- Organizations: "
            f"[RSS]({build_absolute_uri(reverse('kick:organization_feed'))}), "
            f"[Atom]({build_absolute_uri(reverse('kick:organization_feed_atom'))}), "
            f"[Discord]({build_absolute_uri(reverse('kick:organization_feed_discord'))})"
        ),
        (
            "- Per-game campaign feeds: "
            "`/kick/rss/games/<kick_id>/campaigns/`, "
            "`/kick/atom/games/<kick_id>/campaigns/`, and "
            "`/kick/discord/games/<kick_id>/campaigns/`."
        ),
        "",
        "### Chzzk feeds",
        "",
        (
            "- Campaigns: "
            f"[RSS]({build_absolute_uri(reverse('chzzk:campaign_feed'))}), "
            f"[Atom]({build_absolute_uri(reverse('chzzk:campaign_feed_atom'))}), "
            f"[Discord]({build_absolute_uri(reverse('chzzk:campaign_feed_discord'))})"
        ),
        "",
        "## Datasets",
        "",
        (
            "Historical database backups are available at the "
            f"[datasets page]({build_absolute_uri(reverse('core:dataset_backups'))}) "
            "under CC0. Compressed SQL and JSON backups (`.zst`) cover "
            "historical drop data from 2024 onward. Facepunch images and videos "
            "are served under `/media/facepunch/media/` and Overwatch reward "
            "artwork under `/media/overwatch/media/`. Download links are listed "
            "dynamically on the datasets page and served under "
            "`/datasets/download/<relative_path>/`. They are the recommended "
            "way to analyze bulk or historical campaign data. Campaign metadata "
            "is CC0, but linked images, logos, and trademarks may remain subject "
            "to separate rights. Some drops have missing or incomplete fields "
            "due to upstream API limitations."
        ),
        "",
        "## Data sources and attribution",
        "",
        (
            "- **Twitch drop and reward campaigns**: imported from "
            "[SunkwiBOT/twitch-drops-api]"
            "(https://github.com/SunkwiBOT/twitch-drops-api), including "
            "`drops.json`, `rewards.json`, and historical git commits used to "
            "capture expired campaigns. Raw upstream exports are available as "
            "[drops.json](https://github.com/SunkwiBOT/twitch-drops-api/blob/main/drops.json) "
            "and [rewards.json](https://github.com/SunkwiBOT/twitch-drops-api/blob/main/rewards.json)."
        ),
        (
            "- **Twitch chat badges and metadata**: fetched from the public "
            "Twitch Helix API and related public Twitch endpoints."
        ),
        (
            "- **Twitch historical snapshots**: additional historical data is "
            "recorded with community tooling including "
            "[TwitchDropsMiner](https://github.com/DevilXD/TwitchDropsMiner)."
        ),
        (
            "- **Kick drops**: fetched directly on a recurring schedule from the "
            "public [Kick campaigns API](https://web.kick.com/api/v1/drops/campaigns)."
        ),
        (
            "- **Chzzk drops**: fetched from the public Chzzk drops API "
            "endpoints on `api.chzzk.naver.com` (v1 and v2)."
        ),
        (
            "- **Images and auxiliary metadata**: sourced from upstream APIs, "
            "pages, and CDNs, then cached locally where applicable. TTVDrops "
            "does not control upstream content and cannot guarantee its accuracy "
            "or permanence; upstream terms may apply."
        ),
        "",
        "## Similar projects",
        "",
        "- [twitchdrops.app](https://twitchdrops.app/) - alternative Twitch drops tracker.",
        "- [Twitch Drops by Fenris Apps](https://twitch-drops.fenrisapps.com/) - alternative Twitch drops tracker.",
        (
            "- [twitch-drops-api]"
            "(https://github.com/SunkwiBOT/twitch-drops-api) - community drop "
            "data API and upstream Twitch data source."
        ),
        "- [Drop Hunter](https://drophunter.app/?src=ttvdrops.org) - drops tracker and alerts.",
        "- [BadgeEmoteHQ](https://badgeemotehq.hipdiscovery.com/twitch) - Twitch badge and emote browser.",
        "- [Drop Lookout](https://www.botscabin.com/drop-lookout) - Twitch drops tracker.",
        "- [DropScope](https://www.dropscope.games/) - drops tracker and discovery site.",
        "- [ttv-alerts](https://ttv-alerts.com/) - Twitch drops, rewards, badges and emotes tracker.",
        "- [kick-alerts](https://kick-alerts.com/) - Kick drops and emotes tracker.",
        "",
        "## Sitemaps",
        "",
        (
            f"- [Sitemap index]({build_absolute_uri(reverse('sitemap'))})\n"
            f"- [Static pages sitemap]({build_absolute_uri(reverse('sitemap-static'))})"
        ),
        "- Additional sitemaps cover Twitch channels/drops, Kick, Chzzk, and YouTube pages.",
        "",
        "## Discovery",
        "",
        (
            f"- [API catalog]({build_absolute_uri(reverse('core:api_catalog'))})\n"
            f"- [MCP server card]({build_absolute_uri(reverse('core:mcp_server_card'))})\n"
            f"- [Concise LLM index]({build_absolute_uri(reverse('core:llms_txt'))})"
        ),
        (
            "- The homepage `/` advertises these resources through HTTP `Link` "
            'headers, and every HTML page includes a `<link rel="alternate" '
            'type="text/plain" href="/llms.txt" />` discovery link.'
        ),
        "",
        "## Contact",
        "",
        "- Email: [tlovinator@gmail.com](mailto:tlovinator@gmail.com)",
        "- Discord: [TheLovinator](https://discord.com/users/126462229892694018)",
        (
            "- Issues: "
            "[GitHub issues](https://github.com/TheLovinator1/ttvdrops/issues/new)"
        ),
        (
            "- Contributions and running the project yourself: "
            "[CONTRIBUTING.md](https://github.com/TheLovinator1/ttvdrops/blob/main/CONTRIBUTING.md)"
        ),
        "",
    ])
    return "\n".join(lines)


def _llms_response(text: str, request: HttpRequest) -> HttpResponse:
    """Return an LLM-readable text response with caching headers.

    Args:
        text: Markdown/plain-text body to serve.
        request: The incoming HTTP request.

    Returns:
        HttpResponse: The response body.
    """
    response = HttpResponse(text, content_type="text/plain; charset=utf-8")
    response["Access-Control-Allow-Origin"] = "*"
    response["Access-Control-Allow-Methods"] = "GET, HEAD"
    response["Cache-Control"] = "public, max-age=3600"
    response["Link"] = (
        f'<{build_absolute_uri(reverse("core:llms_txt"))}>; rel="describedby"'
    )
    return response


def llms_txt_view(request: HttpRequest) -> HttpResponse:
    """Serve /llms.txt, a concise site index for LLMs and agents.

    Args:
        request: The HTTP request object.

    Returns:
        HttpResponse: The llms.txt Markdown document.
    """
    return _llms_response(_llms_index_text(), request)


def llm_txt_view(request: HttpRequest) -> HttpResponse:
    """Serve /llm.txt as a compatibility alias for /llms.txt.

    Args:
        request: The HTTP request object.

    Returns:
        HttpResponse: The llms.txt Markdown document.
    """
    return _llms_response(_llms_index_text(), request)


def llms_full_txt_view(request: HttpRequest) -> HttpResponse:
    """Serve /llms-full.txt, the complete site reference for LLMs and agents.

    Args:
        request: The HTTP request object.

    Returns:
        HttpResponse: The llms-full.txt Markdown document.
    """
    return _llms_response(_llms_full_text(), request)


# MARK: /datasets/
def dataset_backups_view(request: HttpRequest) -> HttpResponse:
    """View to list database backup datasets on disk.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered dataset backups page.
    """
    # TODO(TheLovinator): Upload to s3 instead.  # ruff:ignore[missing-todo-link]
    # TODO(TheLovinator): https://developers.google.com/search/docs/appearance/structured-data/dataset#json-ld
    datasets_root: Path = (settings.DATA_DIR / "datasets").resolve()
    seen_paths: set[Path] = set()
    datasets: list[dict[str, Any]] = []

    for path in datasets_root.glob("*.zst"):
        resolved = path.resolve()
        if resolved in seen_paths or not resolved.is_file():
            continue
        if not resolved.is_relative_to(datasets_root):
            continue
        seen_paths.add(resolved)
        stat: stat_result = resolved.stat()
        stem, _, extension = path.name.partition(".")
        datasets.append({
            "name": path.name,
            "stem": stem,
            "extension": extension,
            "download_path": path.name,
            "size": filesizeformat(stat.st_size),
            "updated_at": datetime.datetime.fromtimestamp(
                stat.st_mtime,
                tz=timezone.get_current_timezone(),
            ),
        })

    datasets.sort(key=operator.itemgetter("updated_at"), reverse=True)

    dataset_distributions: list[dict[str, str]] = [
        {
            "@type": "DataDownload",
            "name": dataset["name"],
            "contentUrl": build_absolute_uri(
                reverse(
                    "core:dataset_backup_download",
                    args=[dataset["download_path"]],
                ),
            ),
            "encodingFormat": "application/zstd",
        }
        for dataset in datasets
    ]

    dataset_schema: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "Dataset",
        "name": "Historical archive of Twitch, Kick, and Chzzk drop data",
        "identifier": build_absolute_uri(reverse("core:dataset_backups")),
        "temporalCoverage": "2024-07-17/..",
        "url": build_absolute_uri(reverse("core:dataset_backups")),
        "license": "https://creativecommons.org/publicdomain/zero/1.0/",
        "isAccessibleForFree": True,
        "description": (
            "Twitch, Kick, and Chzzk campaign data in SQL and JSON, including "
            "Facepunch Rust captures, claim statistics and paths to archived reward files."
        ),
        "keywords": [
            "Twitch drops",
            "Kick drops",
            "Chzzk drops",
            "Facepunch Rust drops",
        ],
        "creator": {
            "@type": "Person",
            "givenName": "Joakim",
            "familyName": "Hellsén",
            "name": "Joakim Hellsén",
            "sameAs": "https://orcid.org/0009-0006-7305-524X",
        },
        "includedInDataCatalog": {
            "@type": "DataCatalog",
            "name": "ttvdrops.org",
            "url": build_absolute_uri(reverse("core:dataset_backups")),
        },
    }
    if dataset_distributions:
        dataset_schema["distribution"] = dataset_distributions

    seo_context: dict[str, Any] = _build_seo_context(
        page_title="Download Twitch, Kick, and Chzzk Drops Datasets (JSON, SQL)",
        page_description="Download Twitch, Kick, and Chzzk datasets and browse the Facepunch Rust campaign archive.",
        page_url=build_absolute_uri(reverse("core:dataset_backups")),
        schema_data=dataset_schema,
    )
    context: dict[str, Any] = {
        "datasets": datasets,
        "data_dir": str(datasets_root),
        "dataset_count": len(datasets),
        **seo_context,
    }
    return render(request, "core/dataset_backups.html", context)


def dataset_backup_download_view(
    request: HttpRequest,
    relative_path: str,
) -> FileResponse:
    """Download a dataset backup from the data directory.

    Args:
        request: The HTTP request.
        relative_path: The path relative to the data directory.

    Returns:
        FileResponse: The file response for the requested dataset.

    Raises:
        Http404: When the file is not found or is outside the data directory.
    """
    # TODO(TheLovinator): Use s3 instead of local disk.  # ruff:ignore[missing-todo-link]

    datasets_root: Path = settings.DATA_DIR / "datasets"
    requested_path: Path = (datasets_root / relative_path).resolve()
    data_root: Path = datasets_root.resolve()

    try:
        requested_path.relative_to(data_root)
    except ValueError as exc:
        msg = "File not found"
        raise Http404(msg) from exc
    if not requested_path.exists() or not requested_path.is_file():
        msg = "File not found"
        raise Http404(msg)
    if not requested_path.name.endswith(".zst"):
        msg = "File not found"
        raise Http404(msg)

    return FileResponse(
        requested_path.open("rb"),
        as_attachment=True,
        filename=requested_path.name,
    )


# MARK: /search/
def _is_numeric(query: str) -> bool:
    """Check if a query string represents a numeric value for pk lookups.

    Returns:
        True if the string can be parsed as an integer, False otherwise.
    """
    try:
        int(query)
    except ValueError:
        return False
    else:
        return True


def search_view(request: HttpRequest) -> HttpResponse:  # ruff:ignore[too-many-statements]
    """Search view for all models.

    Searches by name/description text fields as well as database primary keys
    and platform-specific IDs (twitch_id, badge_id, etc.).

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered search results.
    """
    query: str = request.GET.get("q", "").strip()
    results: dict[str, QuerySet] = {}

    if query:
        query_is_numeric: bool = _is_numeric(query)

        org_q: Q
        game_q: Q
        campaign_q: Q
        drop_q: Q
        benefit_q: Q
        reward_q: Q
        badge_set_q: Q
        badge_q: Q

        if len(query) < 3:
            org_q = Q(name__icontains=query) | Q(twitch_id__istartswith=query)
            game_q = (
                Q(name__icontains=query)
                | Q(display_name__icontains=query)
                | Q(slug__icontains=query)
                | Q(twitch_id__istartswith=query)
            )
            campaign_q = (
                Q(name__icontains=query)
                | Q(description__icontains=query)
                | Q(twitch_id__istartswith=query)
                | Q(time_based_drops__benefits__name__icontains=query)
            )
            drop_q = (
                Q(name__icontains=query)
                | Q(twitch_id__istartswith=query)
                | Q(benefits__name__icontains=query)
            )
            benefit_q = (
                Q(name__icontains=query)
                | Q(twitch_id__istartswith=query)
                | Q(distribution_type__icontains=query)
            )
            reward_q = (
                Q(name__icontains=query)
                | Q(brand__icontains=query)
                | Q(summary__icontains=query)
                | Q(twitch_id__istartswith=query)
                | Q(game__display_name__icontains=query)
                | Q(reward_groups__categories__display_name__icontains=query)
            )
            badge_set_q = Q(set_id__istartswith=query)
            badge_q = (
                Q(title__icontains=query)
                | Q(description__icontains=query)
                | Q(badge_id__istartswith=query)
            )
        else:
            org_q = Q(name__icontains=query) | Q(twitch_id__icontains=query)
            game_q = (
                Q(name__icontains=query)
                | Q(display_name__icontains=query)
                | Q(slug__icontains=query)
                | Q(twitch_id__icontains=query)
            )
            campaign_q = (
                Q(name__icontains=query)
                | Q(description__icontains=query)
                | Q(twitch_id__icontains=query)
                | Q(time_based_drops__benefits__name__icontains=query)
            )
            drop_q = (
                Q(name__icontains=query)
                | Q(twitch_id__icontains=query)
                | Q(benefits__name__icontains=query)
            )
            benefit_q = (
                Q(name__icontains=query)
                | Q(twitch_id__icontains=query)
                | Q(distribution_type__icontains=query)
            )
            reward_q = (
                Q(name__icontains=query)
                | Q(brand__icontains=query)
                | Q(summary__icontains=query)
                | Q(twitch_id__icontains=query)
                | Q(game__display_name__icontains=query)
                | Q(reward_groups__categories__display_name__icontains=query)
            )
            badge_set_q = Q(set_id__icontains=query)
            badge_q = (
                Q(title__icontains=query)
                | Q(description__icontains=query)
                | Q(badge_id__icontains=query)
            )

        if query_is_numeric:
            org_q |= Q(pk=query)
            game_q |= Q(pk=query)
            campaign_q |= Q(pk=query)
            drop_q |= Q(pk=query)
            benefit_q |= Q(pk=query)
            reward_q |= Q(pk=query)
            badge_set_q |= Q(pk=query)
            badge_q |= Q(pk=query)

        results["organizations"] = Organization.objects.filter(org_q)
        results["games"] = Game.objects.filter(game_q)
        results["campaigns"] = (
            DropCampaign.objects.filter(campaign_q).select_related("game").distinct()
        )
        results["drops"] = (
            TimeBasedDrop.objects.filter(drop_q).select_related("campaign").distinct()
        )
        results["benefits"] = (
            DropBenefit.objects
            .filter(benefit_q)
            .prefetch_related("drops__campaign")
            .distinct()
        )
        results["reward_campaigns"] = (
            RewardCampaign.objects.filter(reward_q).select_related("game").distinct()
        )
        results["badge_sets"] = ChatBadgeSet.objects.filter(badge_set_q)
        results["badges"] = ChatBadge.objects.filter(badge_q).select_related(
            "badge_set",
        )

    total_results_count: int = sum(len(qs) for qs in results.values())

    # TODO(TheLovinator): Make the description more informative by including counts of each result type, e.g. "Found 5 games, 3 campaigns, and 10 drops for 'rust'."   # ruff:ignore[missing-todo-link]
    if query:
        page_title: str = f"Search Results for '{query}' - Twitch and Kick Drops"
        page_description: str = f"Found {total_results_count} results for '{query}'."
    else:
        page_title = "Search Twitch, Kick and Chzzk Drops, Games and Channels"
        page_description = "Search for drops, games, channels, and organizations."

    seo_context: dict[str, Any] = _build_seo_context(
        page_title=page_title,
        page_description=page_description,
        page_url=build_absolute_uri(reverse("core:search")),
    )
    return render(
        request,
        "core/search_results.html",
        {"query": query, "results": results, **seo_context},
    )


# MARK: /
def _parse_dashboard_page(raw_page: str | None) -> int:
    """Parse a dashboard page number, falling back to page 1.

    Args:
        raw_page: Raw ``page`` query parameter.

    Returns:
        A positive page number.
    """
    try:
        page: int = int(raw_page or "1")
    except TypeError, ValueError:
        return 1
    return page if page > 0 else 1


def _twitch_dashboard_game_pages(now: datetime.datetime) -> list[list[str]]:
    """Group active Twitch campaigns into ordered pages of game IDs.

    Pages are bounded by both game count and campaign count so a page stays a
    reasonable size even when one game has many active campaigns.

    Args:
        now: Current timestamp used to select active campaigns.

    Returns:
        List of pages, where each page is an ordered list of game Twitch IDs.
    """
    max_games_per_page = 12
    max_campaigns_per_page = 24
    game_counts: OrderedDict[str, int] = OrderedDict()
    active_game_ids = (
        DropCampaign.objects
        .filter(start_at__lte=now, end_at__gte=now)
        .order_by("-start_at")
        .values_list("game__twitch_id", flat=True)
    )
    for game_id in active_game_ids:
        if game_id:
            game_counts[game_id] = game_counts.get(game_id, 0) + 1

    pages: list[list[str]] = []
    current_page: list[str] = []
    current_campaigns: int = 0
    for game_id, campaign_count in game_counts.items():
        should_start_new_page = len(
            current_page,
        ) >= max_games_per_page or (
            current_page and current_campaigns + campaign_count > max_campaigns_per_page
        )
        if should_start_new_page:
            pages.append(current_page)
            current_page = []
            current_campaigns = 0
        current_page.append(game_id)
        current_campaigns += campaign_count
    if current_page:
        pages.append(current_page)
    return pages


def _twitch_campaigns_for_dashboard_games(
    now: datetime.datetime,
    game_ids: list[str],
) -> OrderedDict[str, dict[str, Any]]:
    """Build dashboard Twitch campaign groups for the requested game IDs.

    Args:
        now: Current timestamp used to select active campaigns.
        game_ids: Ordered Twitch game IDs for the current page.

    Returns:
        Ordered mapping keyed by game Twitch ID.
    """
    if not game_ids:
        return OrderedDict()

    active_twitch_campaigns: QuerySet[DropCampaign] = (
        DropCampaign.objects
        .filter(
            start_at__lte=now,
            end_at__gte=now,
            game__twitch_id__in=game_ids,
        )
        .only(
            "twitch_id",
            "name",
            "start_at",
            "end_at",
            "game",
            "game__twitch_id",
            "game__display_name",
            "game__name",
            "game__slug",
            "game__box_art",
        )
        .select_related("game")
        .prefetch_related(
            Prefetch(
                "game__owners",
                queryset=Organization.objects.only("twitch_id", "name"),
                to_attr="owners_for_dashboard",
            ),
            Prefetch(
                "allow_channels",
                queryset=Channel.objects.only(
                    "twitch_id",
                    "name",
                    "display_name",
                    "display_names",
                ),
                to_attr="channels_ordered",
            ),
            Prefetch(
                "time_based_drops",
                queryset=TimeBasedDrop.objects.only(
                    "twitch_id",
                    "name",
                    "required_minutes_watched",
                    "campaign_id",
                ).prefetch_related(
                    Prefetch(
                        "benefits",
                        queryset=DropBenefit.with_facepunch_video().only(
                            "twitch_id",
                            "name",
                            "image_asset_url",
                            "image_file",
                            "image_width",
                            "image_height",
                        ),
                        to_attr="benefits_for_dashboard",
                    ),
                ),
                to_attr="drops_for_dashboard",
            ),
        )
        .order_by("-start_at")
    )

    twitch_campaigns_by_game: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for campaign in active_twitch_campaigns:
        game: Game = campaign.game
        game_id: str = game.twitch_id
        if game_id not in twitch_campaigns_by_game:
            twitch_campaigns_by_game[game_id] = {
                "name": game.display_name,
                "box_art": game.dashboard_box_art_url,
                "url": reverse("twitch:game_detail", args=[game_id]),
                "owners": list(getattr(game, "owners_for_dashboard", [])),
                "campaigns": [],
            }

        # Collect unique benefits and metadata across all time-based drops
        seen_benefits: set[str] = set()
        benefits_list: list[dict[str, Any]] = []
        min_watch: int = 0
        max_watch: int = 0
        drops: list[TimeBasedDrop] = sorted(
            getattr(campaign, "drops_for_dashboard", []),
            key=lambda drop: drop.required_minutes_watched or 0,
        )
        for drop in drops:
            if drop.required_minutes_watched is not None:
                if min_watch == 0 or drop.required_minutes_watched < min_watch:
                    min_watch = drop.required_minutes_watched
                max_watch = max(max_watch, drop.required_minutes_watched)
            for benefit in getattr(drop, "benefits_for_dashboard", []):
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
        elif min_watch:
            watch_range = format_minutes_range(min_watch, min_watch)

        campaign_url: str = reverse(
            "twitch:campaign_detail",
            args=[campaign.twitch_id],
        )
        twitch_campaigns_by_game[game_id]["campaigns"].append({
            "campaign": campaign,
            "url": campaign_url,
            "channels_url": f"{campaign_url}#allowed-channels",
            "allowed_channels": getattr(campaign, "channels_ordered", []),
            "benefits": benefits_list,
            "watch_range": watch_range,
        })

    ordered: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for game_id in game_ids:
        game_data: dict[str, Any] | None = twitch_campaigns_by_game.get(game_id)
        if game_data is not None:
            ordered[game_id] = game_data
    return ordered


def _build_twitch_dashboard_page(
    now: datetime.datetime,
    requested_page: int,
) -> tuple[OrderedDict[str, dict[str, Any]], dict[str, Any]]:
    """Build one page of active Twitch campaigns and its pagination metadata.

    Args:
        now: Current timestamp used to select active campaigns.
        requested_page: Requested 1-based page number.

    Returns:
        Tuple of grouped campaign data and pagination metadata.
    """
    pages: list[list[str]] = _twitch_dashboard_game_pages(now)
    total_pages: int = len(pages)
    page_number: int = min(max(requested_page, 1), total_pages) if total_pages else 1
    page_game_ids: list[str] = pages[page_number - 1] if pages else []
    campaigns_by_game: OrderedDict[str, dict[str, Any]] = (
        _twitch_campaigns_for_dashboard_games(now, page_game_ids)
    )
    pagination: dict[str, Any] = {
        "number": page_number,
        "total_pages": total_pages,
        "has_previous": page_number > 1,
        "has_next": page_number < total_pages,
        "previous_page": page_number - 1,
        "next_page": page_number + 1,
    }
    return campaigns_by_game, pagination


def dashboard_twitch_campaigns_partial(request: HttpRequest) -> HttpResponse:
    """Render a paginated fragment of Twitch dashboard campaigns for fetch/htmx.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered campaign fragment.
    """
    now: datetime.datetime = timezone.now()
    requested_page: int = _parse_dashboard_page(request.GET.get("page"))
    campaigns_by_game, twitch_pagination = _build_twitch_dashboard_page(
        now,
        requested_page,
    )
    return render(
        request,
        "twitch/includes/dashboard_campaigns_partial.html",
        {
            "campaigns_by_game": campaigns_by_game,
            "twitch_pagination": twitch_pagination,
        },
    )


def dashboard(request: HttpRequest) -> HttpResponse:  # ruff:ignore[too-many-locals, too-many-statements]
    """Dashboard view showing summary stats and latest campaigns.

    Args:
        request: The HTTP request.

    Returns:
        HttpResponse: The rendered dashboard page.
    """
    now: datetime.datetime = timezone.now()
    requested_page: int = _parse_dashboard_page(request.GET.get("page"))
    twitch_campaigns_by_game, twitch_pagination = _build_twitch_dashboard_page(
        now,
        requested_page,
    )

    active_kick_campaigns: QuerySet[KickDropCampaign] = (
        KickDropCampaign.objects
        .filter(starts_at__lte=now, ends_at__gte=now)
        .select_related("organization", "category")
        .prefetch_related(
            Prefetch("channels", queryset=KickChannel.objects.select_related("user")),
            Prefetch("rewards", queryset=KickReward.with_facepunch_video()),
        )
        .order_by("-starts_at")
    )

    kick_campaigns_by_game: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for campaign in active_kick_campaigns:
        if campaign.category is None:
            game_key: str = "unknown"
            game_name: str = "Unknown Category"
            game_image: str = ""
            game_kick_id: int | None = None
        else:
            game_key = str(campaign.category.kick_id)
            game_name = campaign.category.name
            game_image = campaign.category.image_url
            game_kick_id = campaign.category.kick_id

        if game_key not in kick_campaigns_by_game:
            kick_campaigns_by_game[game_key] = {
                "name": game_name,
                "image": game_image,
                "kick_id": game_kick_id,
                "campaigns": [],
                "organizations": [],
            }

        if campaign.organization:
            org = campaign.organization
            if org not in kick_campaigns_by_game[game_key]["organizations"]:
                kick_campaigns_by_game[game_key]["organizations"].append(org)

        rewards: list[KickReward] = list(campaign.rewards.all())  # pyright: ignore[reportAttributeAccessIssue]
        watch_minutes: list[int] = sorted(
            reward.required_units for reward in rewards if reward.required_units
        )
        watch_range: str = ""
        if watch_minutes:
            watch_range = format_minutes_range(watch_minutes[0], watch_minutes[-1])

        kick_campaigns_by_game[game_key]["campaigns"].append({
            "campaign": campaign,
            "channels": list(campaign.channels.all()),
            "rewards": rewards,
            "watch_range": watch_range,
        })

    active_reward_campaigns: QuerySet[RewardCampaign] = (
        RewardCampaign.objects
        .filter(starts_at__lte=now, ends_at__gte=now)
        .select_related("game")
        .prefetch_related("rewards", "reward_groups__rewards")
        .order_by("-starts_at")
    )

    # Most recent time any campaign was added to the site, across all platforms.
    latest_campaign_added_at: datetime.datetime | None = max(
        (
            added_at
            for added_at in [
                DropCampaign.objects.aggregate(max=Max("added_at"))["max"],
                RewardCampaign.objects.aggregate(max=Max("added_at"))["max"],
                KickDropCampaign.objects.aggregate(max=Max("added_at"))["max"],
            ]
            if added_at is not None
        ),
        default=None,
    )

    dashboard_image: str = ""
    for game_data in twitch_campaigns_by_game.values():
        dashboard_image = str(game_data.get("box_art") or "")
        if dashboard_image:
            break
    if not dashboard_image:
        for game_data in kick_campaigns_by_game.values():
            dashboard_image = str(game_data.get("image") or "")
            if dashboard_image:
                break
    if not dashboard_image:
        for campaign_data in (
            campaign_data
            for game_data in twitch_campaigns_by_game.values()
            for campaign_data in game_data.get("campaigns", [])
        ):
            for benefit_data in campaign_data.get("benefits", []):
                benefit_image: str = benefit_data["benefit"].image_best_url
                if benefit_image:
                    dashboard_image = benefit_image
                    break
            if dashboard_image:
                break

    dashboard_image_object: dict[str, Any] | None = (
        build_image_object(
            dashboard_image,
            "Twitch",
            "https://www.twitch.tv/",
        )
        if dashboard_image
        else None
    )
    website_schema: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "WebSite",
        "name": "ttvdrops",
        "url": build_absolute_uri("/"),
        "potentialAction": {
            "@type": "SearchAction",
            "target": {
                "@type": "EntryPoint",
                "urlTemplate": build_absolute_uri(
                    "/search/?q={search_term_string}",
                ),
            },
            "query-input": "required name=search_term_string",
        },
    }
    if dashboard_image_object:
        website_schema["image"] = dashboard_image_object

    dashboard_path: str = reverse("core:dashboard")
    current_page_number: int = int(twitch_pagination["number"])
    page_url: str = (
        build_absolute_uri(f"{dashboard_path}?page={current_page_number}")
        if current_page_number > 1
        else build_absolute_uri(dashboard_path)
    )
    pagination_info: list[dict[str, str]] = []
    if twitch_pagination["has_previous"]:
        previous_page: int = int(twitch_pagination["previous_page"])
        pagination_info.append({
            "rel": "prev",
            "url": build_absolute_uri(f"{dashboard_path}?page={previous_page}"),
        })
    if twitch_pagination["has_next"]:
        next_page: int = int(twitch_pagination["next_page"])
        pagination_info.append({
            "rel": "next",
            "url": build_absolute_uri(f"{dashboard_path}?page={next_page}"),
        })
    seo_context: dict[str, Any] = _build_seo_context(
        page_title="Twitch, Kick and Chzzk Drops, Rewards and Campaigns",
        page_description=(
            "Live and archived drops, rewards and campaigns for Twitch, Kick and "
            "Chzzk. Browse campaigns, follow RSS feeds, or query the free JSON API."
        ),
        page_url=page_url,
        page_image=build_absolute_uri(dashboard_image) if dashboard_image else None,
        og_type="website",
        schema_data=website_schema,
        pagination_info=pagination_info or None,
    )
    seo_context["discord_embed_buttons"] = []

    return render(
        request,
        "core/dashboard.html",
        {
            "campaigns_by_game": twitch_campaigns_by_game,
            "twitch_pagination": twitch_pagination,
            "kick_campaigns_by_game": kick_campaigns_by_game,
            "active_reward_campaigns": active_reward_campaigns,
            "latest_campaign_added_at": latest_campaign_added_at,
            "now": now,
            **seo_context,
        },
    )
