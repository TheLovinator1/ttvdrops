from __future__ import annotations

import json
import logging
from collections import OrderedDict
from typing import TYPE_CHECKING
from typing import Any
from typing import Literal
from urllib.parse import urlencode

from django.core.paginator import EmptyPage
from django.core.paginator import PageNotAnInteger
from django.core.paginator import Paginator
from django.db.models import Count
from django.db.models import Max
from django.db.models import Prefetch
from django.db.models import Q
from django.http import Http404
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from core.base_url import build_absolute_uri
from core.campaign_timing import campaign_time_left_badge
from core.campaign_timing import campaign_timing_stats
from core.campaign_timing import format_minutes_range
from core.discord_embed import KICK_ACCENT_COLOR
from core.discord_embed import embed_buttons
from core.pagination import build_canonical_url
from core.pagination import paginate
from core.seo import build_image_object
from core.seo import build_meta_description
from core.seo import truncate_title
from core.tabs import get_selected_tab
from facepunch.links import recent_captures
from facepunch.models import FacepunchSnapshot
from kick.models import KickCategory
from kick.models import KickDropCampaign
from kick.models import KickOrganization
from kick.models import KickReward

if TYPE_CHECKING:
    import datetime
    from typing import TypedDict

    from django.core.paginator import Page
    from django.db.models import QuerySet
    from django.http import HttpRequest
    from django.http import HttpResponse

    from core.seo import SeoMeta
    from kick.models import KickChannel

    class _DashboardGame(TypedDict):
        name: str
        image: str
        kick_id: int | None
        campaigns: list[dict[str, object]]
        organizations: list[KickOrganization]


logger: logging.Logger = logging.getLogger("ttvdrops.kick.views")


def _build_seo_context(
    page_title: str = "Kick Drops",
    page_description: str | None = None,
    seo_meta: SeoMeta | None = None,
) -> dict[str, Any]:
    """Build SEO context for template rendering.

    Args:
        page_title: The title of the page for <title> and OG tags.
        page_description: Optional description for meta and OG tags.
        seo_meta: Optional typed SEO metadata.

    Returns:
        A dictionary with SEO-related context variables.
    """
    default_description = "Archive of Kick drops, campaigns, rewards, and more."
    padding = (
        "Explore the Kick drops archive, follow new campaigns via RSS feeds, "
        "and query rewards with the free JSON API on ttvdrops."
    )
    context: dict[str, Any] = {
        "page_title": truncate_title(page_title),
        "page_description": build_meta_description(
            page_description,
            default=default_description,
            padding=padding,
        ),
        "og_type": "website",
        "robots_directive": "index, follow",
        "discord_embed_accent_color": KICK_ACCENT_COLOR,
        "discord_embed_buttons": embed_buttons(
            ("Kick Drops", "https://kick.com/drops"),
            ("Campaigns", "/kick/campaigns/"),
            ("Games", "/kick/games/"),
            ("Organizations", "/kick/organizations/"),
        ),
    }
    if seo_meta:
        page_url: str | None = seo_meta.get("page_url")
        if page_url:
            context["page_url"] = page_url

        og_type: str | None = seo_meta.get("og_type")
        if og_type:
            context["og_type"] = og_type

        robots_directive: str | None = seo_meta.get("robots_directive")
        if robots_directive:
            context["robots_directive"] = robots_directive

        page_image: str | None = seo_meta.get("page_image")
        if page_image:
            context["page_image"] = page_image
            page_image_width: int | None = seo_meta.get("page_image_width")
            page_image_height: int | None = seo_meta.get("page_image_height")
            if page_image_width and page_image_height:
                context["page_image_width"] = page_image_width
                context["page_image_height"] = page_image_height

        schema_data: dict[str, Any] | None = seo_meta.get("schema_data")
        if schema_data:
            context["schema_data"] = json.dumps(schema_data)

        breadcrumb_schema: dict[str, Any] | None = seo_meta.get("breadcrumb_schema")
        if breadcrumb_schema:
            context["breadcrumb_schema"] = json.dumps(breadcrumb_schema)

        pagination_info: list[dict[str, str]] | None = seo_meta.get(
            "pagination_info",
        )
        if pagination_info:
            context["pagination_info"] = pagination_info

        feed_links: list[dict[str, str]] | None = seo_meta.get("feed_links")
        if feed_links:
            context["feed_links"] = feed_links

        published_date: str | None = seo_meta.get("published_date")
        if published_date:
            context["published_date"] = published_date

        modified_date: str | None = seo_meta.get("modified_date")
        if modified_date:
            context["modified_date"] = modified_date
    return context


def _build_breadcrumb_schema(items: list[dict[str, str]]) -> str:
    """Build a serialised BreadcrumbList JSON-LD string.

    Args:
        items: A list of breadcrumb items, each with "name" and "url" keys

    Returns:
        A JSON string representing the BreadcrumbList schema.
    """
    breadcrumb_items: list[dict[str, str | int]] = [
        {
            "@type": "ListItem",
            "position": i + 1,
            "name": item["name"],
            "item": item["url"],
        }
        for i, item in enumerate(items)
    ]
    return json.dumps({
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": breadcrumb_items,
    })


def _join_names(names: list[str]) -> str:
    """Join human-readable names with commas and a final "and".

    Returns:
        The names as a sentence fragment, or an empty string for no names.
    """
    if not names:
        return ""
    *head, last = names
    if not head:
        return last
    return f"{', '.join(head)} and {last}"


def _reward_names(rewards: list[KickReward], limit: int = 4) -> list[str]:
    """Return up to ``limit`` unique reward names, preserving order.

    Returns:
        Unique reward names, capped at ``limit`` entries.
    """
    names: list[str] = []
    seen: set[str] = set()
    for reward in rewards:
        name: str = " ".join((reward.name or "").split())
        key: str = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        names.append(name)
        if len(names) >= limit:
            break
    return names


def _format_day(value: datetime.datetime | None) -> str:
    """Format a datetime as a short, human-readable day.

    Returns:
        The formatted day, or an empty string when no date is given.
    """
    if value is None:
        return ""
    return date_format(timezone.localtime(value), "j M Y")


def _format_date_range(
    start: datetime.datetime | None,
    end: datetime.datetime | None,
) -> str:
    """Format a campaign window as a compact human-readable range.

    Returns:
        The formatted range, or an empty string when no dates are available.
    """
    if start and end:
        local_start = timezone.localtime(start)
        local_end = timezone.localtime(end)
        if local_start.date() == local_end.date():
            return _format_day(end)
        if (local_start.year, local_start.month) == (
            local_end.year,
            local_end.month,
        ):
            return (
                f"{local_start.day}\u2013{local_end.day} "
                f"{date_format(local_end, 'M Y')}"
            )
        return f"{_format_day(start)} \u2013 {_format_day(end)}"
    if end:
        return f"until {_format_day(end)}"
    if start:
        return f"from {_format_day(start)}"
    return ""


def _campaign_meta_description(
    campaign: KickDropCampaign,
    rewards: list[KickReward],
    now: datetime.datetime,
) -> str:
    """Build a descriptive, keyword-rich meta description for a campaign.

    Returns:
        A description naming the rewards, organizer and campaign window.
    """
    name: str = " ".join((campaign.name or "").split()) or "This campaign"
    reward_names: list[str] = _reward_names(rewards)
    if reward_names:
        description: str = (
            f"Earn {_join_names(reward_names)} in {name}, a Kick drop campaign"
        )
    else:
        description = f"{name} is a Kick drop campaign"

    if campaign.organization and campaign.organization.name:
        description += f" by {campaign.organization.name}"
    if (
        campaign.category
        and campaign.category.name
        and (
            not campaign.organization
            or campaign.category.name != campaign.organization.name
        )
    ):
        description += f" for {campaign.category.name}"

    period: str = _format_date_range(campaign.starts_at, campaign.ends_at)
    if period:
        if campaign.starts_at and campaign.starts_at > now:
            description += f"; starts {period}"
        elif campaign.ends_at and campaign.ends_at < now:
            description += f"; ran {period}"
        else:
            description += f"; runs {period}"

    description += "."
    if not reward_names:
        description += " Watch Kick streams to earn rewards."
    return description


def _organization_meta_description(
    org: KickOrganization,
    campaigns: list[KickDropCampaign],
    now: datetime.datetime,
) -> str:
    """Build a descriptive, keyword-rich meta description for an organization.

    Returns:
        A description summarizing the organization's campaigns and rewards.
    """
    name: str = " ".join((org.name or "").split()) or "This organization"
    campaign_count: int = len(campaigns)
    if campaign_count == 0:
        return (
            f"{name} has no Kick drop campaigns in the archive yet. "
            "Browse other Kick drops, rewards and watch requirements."
        )

    plural: str = "" if campaign_count == 1 else "s"
    description: str = f"{name} runs {campaign_count} Kick drop campaign{plural}"

    active_count: int = sum(
        1
        for campaign in campaigns
        if campaign.starts_at
        and campaign.starts_at <= now
        and (campaign.ends_at is None or campaign.ends_at >= now)
    )
    upcoming_count: int = sum(
        1 for campaign in campaigns if campaign.starts_at and campaign.starts_at > now
    )
    expired_count: int = sum(
        1 for campaign in campaigns if campaign.ends_at and campaign.ends_at < now
    )
    status_bits: list[str] = []
    if active_count:
        status_bits.append(f"{active_count} active")
    if upcoming_count:
        status_bits.append(f"{upcoming_count} upcoming")
    if expired_count:
        status_bits.append(f"{expired_count} archived")
    if status_bits:
        description += f" ({', '.join(status_bits)})"
    description += "."

    reward_names: list[str] = _reward_names([
        reward for campaign in campaigns for reward in campaign.rewards.all()
    ])
    if reward_names:
        description += f" Rewards include {_join_names(reward_names)}."

    latest = campaigns[0]
    latest_name: str = " ".join((latest.name or "").split())
    period: str = _format_date_range(latest.starts_at, latest.ends_at)
    if period and latest_name:
        description += f" Latest: {latest_name} ({period})."
    return description


def _category_meta_description(
    category: KickCategory,
    campaigns: list[KickDropCampaign],
    active_count: int,
    upcoming_count: int,
    expired_count: int,
) -> str:
    """Build a descriptive meta description for a Kick game category.

    Returns:
        A description summarizing the game's campaigns, rewards and dates.
    """
    name: str = " ".join((category.name or "").split()) or "This game"
    campaign_count: int = len(campaigns)
    if campaign_count == 0:
        return (
            f"{name} has no Kick drop campaigns in the archive yet. "
            "Browse other Kick drops, rewards and watch requirements."
        )

    plural: str = "" if campaign_count == 1 else "s"
    description: str = f"{name} has {campaign_count} Kick drop campaign{plural}"
    status_bits: list[str] = []
    if active_count:
        status_bits.append(f"{active_count} active")
    if upcoming_count:
        status_bits.append(f"{upcoming_count} upcoming")
    if expired_count:
        status_bits.append(f"{expired_count} archived")
    if status_bits:
        description += f" ({', '.join(status_bits)})"
    description += "."

    reward_names: list[str] = _reward_names([
        reward for campaign in campaigns for reward in campaign.rewards.all()
    ])
    if reward_names:
        description += f" Rewards include {_join_names(reward_names)}."

    latest = campaigns[0]
    latest_name: str = " ".join((latest.name or "").split())
    period: str = _format_date_range(latest.starts_at, latest.ends_at)
    if period and latest_name:
        description += f" Latest: {latest_name} ({period})."
    return description


def _collection_schema(
    *,
    name: str,
    description: str,
    url: str,
    items: list[tuple[str, str]],
) -> dict[str, Any]:
    """Build a CollectionPage schema with an optional ItemList.

    Returns:
        Schema.org JSON-LD data for a list or landing page.
    """
    schema: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": name,
        "description": description,
        "url": url,
    }
    if items:
        schema["mainEntity"] = {
            "@type": "ItemList",
            "itemListElement": [
                {
                    "@type": "ListItem",
                    "position": position,
                    "name": item_name,
                    "url": item_url,
                }
                for position, (item_name, item_url) in enumerate(items, start=1)
            ],
        }
    return schema


def _feed_link(name: str, title: str, *args: str) -> dict[str, str]:
    """Build a rel="alternate" link for a Kick RSS or Atom feed.

    Returns:
        Feed link attributes for the SEO context.
    """
    atom_feed: bool = "atom" in name or "discord" in name
    feed_type: str = "application/atom+xml" if atom_feed else "application/rss+xml"
    return {
        "rel": "alternate",
        "type": feed_type,
        "title": title,
        "href": build_absolute_uri(reverse(f"kick:{name}", args=args or None)),
    }


def _build_pagination_info(
    request: HttpRequest,
    page_obj: Page,
    base_url: str,
) -> list[dict[str, str]] | None:
    """Build rel="prev"/"next" pagination link info.

    Args:
        request: The current HTTP request (used to build absolute URLs).
        page_obj: The current Page object from the paginator.
        base_url: The base URL for pagination links (without ?page=).

    Returns:
        A list of pagination link dictionaries or None if no links.
    """
    sep: Literal["&", "?"] = "&" if "?" in base_url else "?"
    links: list[dict[str, str]] = []
    if page_obj.has_previous():
        links.append({
            "rel": "prev",
            "url": build_absolute_uri(
                f"{base_url}{sep}page={page_obj.previous_page_number()}",
            ),
        })
    if page_obj.has_next():
        links.append({
            "rel": "next",
            "url": build_absolute_uri(
                f"{base_url}{sep}page={page_obj.next_page_number()}",
            ),
        })
    return links or None


# MARK: /kick/
def dashboard(request: HttpRequest) -> HttpResponse:  # ruff:ignore[too-many-locals]
    """Dashboard showing currently active Kick drop campaigns.

    This view focuses on active campaigns, showing them in order of start date.
    For a complete list of campaigns with filtering and pagination, see the
    campaign_list_view.

    Returns:
        An HttpResponse rendering the dashboard template with active campaigns.
    """
    now: datetime.datetime = timezone.now()
    active_campaigns: QuerySet[KickDropCampaign] = (
        KickDropCampaign.objects
        .filter(starts_at__lte=now, ends_at__gte=now, is_fully_imported=True)
        .select_related("organization", "category")
        .prefetch_related(
            "channels__user",
            Prefetch("rewards", queryset=KickReward.with_facepunch_video()),
        )
        .order_by("-starts_at")
    )

    kick_campaigns_by_game: OrderedDict[str, _DashboardGame] = OrderedDict()
    for campaign in active_campaigns:
        if campaign.category is None:
            game_key = "unknown"
            game_name = "Unknown game"
            game_image = ""
            game_kick_id = None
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
            organizations = kick_campaigns_by_game[game_key]["organizations"]
            if campaign.organization not in organizations:
                organizations.append(campaign.organization)

        rewards: list[KickReward] = list(campaign.rewards.all())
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

    active_count: int = len(active_campaigns)
    game_count: int = len(kick_campaigns_by_game)
    campaign_names: list[str] = [
        " ".join((campaign.name or "").split())
        for campaign in active_campaigns[:3]
        if campaign.name
    ]
    plural: str = "" if active_count == 1 else "s"
    description: str = (
        f"Track {active_count} active Kick drop campaign{plural} "
        f"from {game_count} game{'' if game_count == 1 else 's'}"
    )
    if campaign_names:
        description += f", including {_join_names(campaign_names)}"
    description += ". Find watch requirements, rewards and end dates for every drop."

    dashboard_url: str = build_absolute_uri(reverse("kick:dashboard"))
    dashboard_schema: dict[str, Any] = _collection_schema(
        name="Active Kick Drop Campaigns",
        description=description,
        url=dashboard_url,
        items=[
            (
                " ".join((campaign.name or "").split()),
                build_absolute_uri(
                    reverse("kick:campaign_detail", args=[campaign.kick_id]),
                ),
            )
            for campaign in active_campaigns[:25]
        ],
    )
    dashboard_image: str = next(
        (
            str(game_data["image"])
            for game_data in kick_campaigns_by_game.values()
            if game_data.get("image")
        ),
        "",
    )
    dashboard_image_object: dict[str, Any] | None = (
        build_image_object(dashboard_image, "Kick", "https://kick.com/")
        if dashboard_image
        else None
    )
    if dashboard_image_object:
        dashboard_schema["image"] = dashboard_image_object
        dashboard_schema["primaryImageOfPage"] = dashboard_image_object
    seo_context: dict[str, Any] = _build_seo_context(
        page_title="Kick Drops, Reward Campaigns and Drop Archive",
        page_description=description,
        seo_meta={
            "page_url": dashboard_url,
            "page_image": build_absolute_uri(dashboard_image)
            if dashboard_image
            else None,
            "schema_data": dashboard_schema,
        },
    )
    return render(
        request,
        "kick/dashboard.html",
        {
            "active_campaigns": active_campaigns,
            "kick_campaigns_by_game": kick_campaigns_by_game,
            "now": now,
            **seo_context,
        },
    )


# MARK: /kick/campaigns/
def campaign_list_view(request: HttpRequest) -> HttpResponse:  # ruff:ignore[too-many-locals, too-many-statements]
    """Paginated list of all Kick campaigns with optional filtering.

    Supports searching, filtering by game and status (active/upcoming/expired) via
    query parameters. Pagination is implemented with 100 campaigns per page.

    Returns:
        An HttpResponse rendering the campaign list template with the filtered and paginated campaigns.
    """
    game_filter_raw: str | None = request.GET.get("game") or request.GET.get("category")
    game_filter: int | None = None
    if game_filter_raw:
        try:
            game_filter = int(game_filter_raw)
        except ValueError:
            game_filter = None
    selected_game_id: str = str(game_filter) if game_filter is not None else ""
    status_filter: str | None = request.GET.get("status")
    search_query: str = request.GET.get("q", "").strip()
    per_page = 100
    now: datetime.datetime = timezone.now()

    queryset: QuerySet[KickDropCampaign] = (
        KickDropCampaign.objects
        .filter(is_fully_imported=True)
        .select_related("organization", "category")
        .prefetch_related(
            Prefetch("rewards", queryset=KickReward.with_facepunch_video()),
        )
        .order_by("-starts_at")
    )

    if game_filter:
        queryset = queryset.filter(category__kick_id=game_filter)

    if search_query:
        queryset = queryset.filter(
            Q(name__icontains=search_query)
            | Q(category__name__icontains=search_query)
            | Q(organization__name__icontains=search_query),
        )

    if status_filter == "active":
        queryset = queryset.filter(starts_at__lte=now, ends_at__gte=now)
    elif status_filter == "upcoming":
        queryset = queryset.filter(starts_at__gt=now)
    elif status_filter == "expired":
        queryset = queryset.filter(ends_at__lt=now)

    paginator: Paginator[KickDropCampaign] = Paginator(queryset, per_page)
    page: str | Literal[1] = request.GET.get("page") or 1
    try:
        campaigns: Page[KickDropCampaign] = paginator.page(page)
    except PageNotAnInteger:
        campaigns = paginator.page(1)
    except EmptyPage:
        campaigns = paginator.page(paginator.num_pages)

    games: list[KickCategory] = list(KickCategory.objects.order_by("name"))
    selected_game: KickCategory | None = next(
        (game for game in games if str(game.kick_id) == selected_game_id),
        None,
    )

    title = "Kick Drop Campaigns, Rewards and Drop Archive"
    if status_filter in {"active", "upcoming", "expired"}:
        title += f" ({status_filter.capitalize()})"

    base_url = "/kick/campaigns/"
    query_params: dict[str, str] = {
        key: value
        for key, value in (
            ("q", search_query),
            ("status", status_filter),
            ("game", selected_game_id),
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

    campaign_count: int = campaigns.paginator.count
    status_label: str = (
        status_filter if status_filter in {"active", "upcoming", "expired"} else ""
    )
    description_parts: list[str] = [
        "Browse",
        f"{campaign_count}",
    ]
    if status_label:
        description_parts.append(status_label)
    description_parts.append(
        f"Kick drop campaign{'' if campaign_count == 1 else 's'}",
    )
    if selected_game:
        description_parts.append(f"for {selected_game.name}")
    if search_query:
        description_parts.append(f'matching "{search_query}"')
    campaign_description: str = (
        " ".join(description_parts) + " with rewards, watch requirements and dates."
    )

    list_url: str = build_absolute_uri(
        build_canonical_url(base_url, {"page": campaigns.number}),
    )
    campaign_list_schema: dict[str, Any] = _collection_schema(
        name=title,
        description=campaign_description,
        url=list_url,
        items=[
            (
                " ".join((campaign.name or "").split()),
                build_absolute_uri(
                    reverse("kick:campaign_detail", args=[campaign.kick_id]),
                ),
            )
            for campaign in campaigns
        ],
    )
    campaign_page_image: str = ""
    for campaign in campaigns:
        campaign_page_image = campaign.image_url
        if campaign_page_image:
            break
    if not campaign_page_image and selected_game:
        campaign_page_image = selected_game.image_url
    if not campaign_page_image:
        campaign_page_image = next(
            (game.image_url for game in games if game.image_url),
            "",
        )
    campaign_image_object: dict[str, Any] | None = (
        build_image_object(campaign_page_image, "Kick", "https://kick.com/")
        if campaign_page_image
        else None
    )
    if campaign_image_object:
        campaign_list_schema["image"] = campaign_image_object
        campaign_list_schema["primaryImageOfPage"] = campaign_image_object
    seo_context: dict[str, Any] = _build_seo_context(
        page_title=title,
        page_description=campaign_description,
        seo_meta={
            "page_url": list_url,
            "page_image": build_absolute_uri(campaign_page_image)
            if campaign_page_image
            else None,
            "schema_data": campaign_list_schema,
        },
    )
    return render(
        request,
        "kick/campaign_list.html",
        {
            "campaigns": campaigns,
            "page_obj": campaigns,
            "is_paginated": campaigns.has_other_pages(),
            "games": games,
            "status_options": ["active", "upcoming", "expired"],
            "now": now,
            "selected_game": selected_game_id,
            "selected_query": search_query,
            "selected_status": status_filter or "",
            "pagination_info": pagination_info,
            **seo_context,
        },
    )


# MARK: /kick/campaigns/<kick_id>/
def campaign_detail_view(request: HttpRequest, kick_id: str) -> HttpResponse:  # ruff:ignore[too-many-locals, too-many-statements]
    """Detail view for a single Kick drop campaign.

    Args:
        request: The HTTP request object.
        kick_id: The unique identifier for the Kick campaign.

    Returns:
        An HttpResponse rendering the campaign detail template with the campaign information.

    Raises:
        Http404: If no campaign is found matching the kick_id.
    """
    try:
        campaign: KickDropCampaign = (
            KickDropCampaign.objects
            .select_related("organization", "category")
            .prefetch_related(
                "channels__user",
                Prefetch(
                    "rewards",
                    queryset=KickReward
                    .with_facepunch_video()
                    .select_related("category")
                    .order_by("required_units", "pk")
                    .prefetch_related(
                        Prefetch(
                            "facepunch_snapshots",
                            queryset=FacepunchSnapshot.objects.only(
                                "pk",
                                "captured_at",
                            )[:1],
                            to_attr="latest_facepunch",
                        ),
                    ),
                ),
            )
            .get(kick_id=kick_id)
        )
    except KickDropCampaign.DoesNotExist as exc:
        msg = "No campaign found matching the query"
        raise Http404(msg) from exc

    now: datetime.datetime = timezone.now()
    rewards: list[KickReward] = list(campaign.rewards.all())
    channels: list[KickChannel] = list(campaign.channels.all())
    channels_pagination = paginate(
        request,
        channels,
        param="channels_page",
        per_page=50,
    )

    campaign_progress_percent: int = 0
    if (
        campaign.starts_at
        and campaign.ends_at
        and campaign.ends_at > campaign.starts_at
    ):
        if now >= campaign.ends_at:
            campaign_progress_percent = 100
        elif now > campaign.starts_at:
            elapsed: float = (now - campaign.starts_at).total_seconds()
            total: float = (campaign.ends_at - campaign.starts_at).total_seconds()
            campaign_progress_percent = round(elapsed / total * 100)

    time_left_badge, time_left_badge_class = campaign_time_left_badge(
        campaign.starts_at,
        campaign.ends_at,
        now,
    )

    campaign_name: str = " ".join((campaign.name or "").split()) or campaign.kick_id
    category_name: str = (
        " ".join(campaign.category.name.split())
        if campaign.category and campaign.category.name
        else ""
    )
    campaign_url: str = build_absolute_uri(
        reverse("kick:campaign_detail", args=[campaign.kick_id]),
    )
    canonical_url: str = build_canonical_url(
        campaign_url,
        {"channels_page": channels_pagination.page.number},
    )
    breadcrumb_schema: str = _build_breadcrumb_schema([
        {"name": "Home", "url": build_absolute_uri("/")},
        {
            "name": "Kick",
            "url": build_absolute_uri(reverse("kick:dashboard")),
        },
        {
            "name": "Campaigns",
            "url": build_absolute_uri(reverse("kick:campaign_list")),
        },
        {
            "name": campaign_name,
            "url": campaign_url,
        },
    ])

    campaign_description: str = _campaign_meta_description(campaign, rewards, now)
    campaign_image: str = (
        build_absolute_uri(campaign.image_url) if campaign.image_url else ""
    )

    campaign_event: dict[str, Any] = {
        "@type": "Event",
        "name": campaign_name,
        "description": campaign_description,
        "url": campaign_url,
        "eventStatus": "https://schema.org/EventScheduled",
        "eventAttendanceMode": "https://schema.org/OnlineEventAttendanceMode",
        "location": {"@type": "VirtualLocation", "url": "https://kick.com"},
    }
    campaign_owner_name: str = (
        campaign.organization.name if campaign.organization else "Kick"
    )
    campaign_owner_url: str = (
        build_absolute_uri(
            reverse(
                "kick:organization_detail",
                args=[campaign.organization.kick_id],
            ),
        )
        if campaign.organization
        else "https://kick.com/"
    )
    if campaign_image:
        campaign_event["image"] = build_image_object(
            campaign_image,
            campaign_owner_name,
            campaign_owner_url,
            copyright_notice=campaign_owner_name,
        )
    if campaign.starts_at:
        campaign_event["startDate"] = campaign.starts_at.isoformat()
    if campaign.ends_at:
        campaign_event["endDate"] = campaign.ends_at.isoformat()
    if campaign.organization:
        campaign_event["organizer"] = {
            "@type": "Organization",
            "name": campaign.organization.name,
            "url": campaign_owner_url,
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

    campaign_schema: dict[str, Any] = {
        "@context": "https://schema.org",
        **campaign_event,
    }

    feed_links: list[dict[str, str]] = []
    if campaign.category and category_name:
        feed_links.extend((
            _feed_link(
                "game_campaign_feed",
                f"{category_name} drops (RSS)",
                str(campaign.category.kick_id),
            ),
            _feed_link(
                "game_campaign_feed_atom",
                f"{category_name} drops (Atom)",
                str(campaign.category.kick_id),
            ),
            _feed_link(
                "game_campaign_feed_discord",
                f"{category_name} drops (Discord)",
                str(campaign.category.kick_id),
            ),
        ))

    page_title: str = (
        f"{campaign_name} - {category_name} Kick Drops and Rewards"
        if category_name
        else f"{campaign_name} - Kick Drops and Rewards"
    )
    seo_context: dict[str, Any] = _build_seo_context(
        page_title=page_title,
        page_description=campaign_description,
        seo_meta={
            "page_url": canonical_url,
            "page_image": campaign_image,
            "schema_data": campaign_schema,
            "feed_links": feed_links,
            "published_date": campaign.added_at.isoformat(),
            "modified_date": campaign.updated_at.isoformat(),
        },
    )
    category_slug: str = (
        campaign.category.slug if campaign.category and campaign.category.slug else ""
    )
    seo_context["discord_embed_buttons"] = embed_buttons(
        ("Details", campaign.url),
        ("Connect", campaign.connect_url),
        ("Watch on Kick", f"https://kick.com/category/{category_slug}"),
        ("All campaigns", "/kick/campaigns/"),
    )

    def _iso(value: datetime.datetime | None) -> str | None:
        """Return an ISO timestamp for JSON output."""
        return value.isoformat() if value else None

    technical_details: dict[str, Any] = {
        "kick_id": campaign.kick_id,
        "name": campaign.name,
        "status": campaign.status,
        "starts_at": _iso(campaign.starts_at),
        "ends_at": _iso(campaign.ends_at),
        "connect_url": campaign.connect_url,
        "url": campaign.url,
        "rule_id": campaign.rule_id,
        "rule_name": campaign.rule_name,
        "created_at": _iso(campaign.created_at),
        "api_updated_at": _iso(campaign.api_updated_at),
        "added_at": _iso(campaign.added_at),
        "updated_at": _iso(campaign.updated_at),
        "is_fully_imported": campaign.is_fully_imported,
        "organization": (
            {
                "kick_id": campaign.organization.kick_id,
                "name": campaign.organization.name,
                "logo_url": campaign.organization.logo_url,
                "url": campaign.organization.url,
                "restricted": campaign.organization.restricted,
            }
            if campaign.organization
            else None
        ),
        "category": (
            {
                "kick_id": campaign.category.kick_id,
                "name": campaign.category.name,
                "slug": campaign.category.slug,
                "image_url": campaign.category.image_url,
            }
            if campaign.category
            else None
        ),
        "channels": [
            {
                "kick_id": channel.kick_id,
                "slug": channel.slug,
                "description": channel.description,
                "banner_picture_url": channel.banner_picture_url,
                "channel_url": channel.channel_url,
                "user": (
                    {
                        "kick_id": channel.user.kick_id,
                        "username": channel.user.username,
                        "profile_picture": channel.user.profile_picture,
                    }
                    if channel.user
                    else None
                ),
            }
            for channel in channels
        ],
        "rewards": [
            {
                "kick_id": reward.kick_id,
                "name": reward.name,
                "image_url": reward.image_url,
                "image_best_url": reward.image_best_url,
                "required_units": reward.required_units,
                "in_app_reward_type": reward.in_app_reward_type,
                "in_app_reward_type_label": reward.in_app_reward_type_label,
            }
            for reward in rewards
        ],
    }

    return render(
        request,
        "kick/campaign_detail.html",
        {
            "campaign": campaign,
            "publisher_snapshots": campaign.publisher_snapshots.only(
                "title",
                "captured_at",
                "locale",
            )[:3],
            "facepunch_snapshots": recent_captures(
                campaign.facepunch_snapshots,
                rewards,
            ),
            "rewards": rewards,
            "channels": channels,
            "channels_pagination": channels_pagination,
            "now": now,
            "campaign_progress_percent": campaign_progress_percent,
            "time_left_badge": time_left_badge,
            "time_left_badge_class": time_left_badge_class,
            "selected_tab": get_selected_tab(
                request,
                default="campaign",
                allowed=frozenset({"campaign", "json"}),
            ),
            "breadcrumb_schema": breadcrumb_schema,
            "technical_details_json": json.dumps(
                technical_details,
                indent=2,
                ensure_ascii=False,
            ),
            **seo_context,
        },
    )


# MARK: /kick/games/
def _game_list_categories() -> QuerySet[KickCategory]:
    """Return Kick games annotated with campaign counts and dates."""
    now = timezone.now()
    return KickCategory.objects.annotate(
        campaign_count=Count("campaigns", distinct=True),
        active_campaign_count=Count(
            "campaigns",
            filter=Q(
                campaigns__starts_at__lte=now,
                campaigns__ends_at__gte=now,
            ),
            distinct=True,
        ),
        upcoming_campaign_count=Count(
            "campaigns",
            filter=Q(campaigns__starts_at__gt=now),
            distinct=True,
        ),
        last_campaign_ended_at=Max(
            "campaigns__ends_at",
            filter=Q(campaigns__ends_at__lt=now),
        ),
    ).order_by("name")


def category_list_view(request: HttpRequest) -> HttpResponse:
    """List of all Kick games with their campaign counts.

    Returns:
        An HttpResponse rendering the category list template with all games and their campaign counts.
    """
    categories: list[KickCategory] = list(_game_list_categories())
    category_count: int = len(categories)
    category_names: list[str] = [
        " ".join((category.name or "").split())
        for category in categories[:3]
        if category.name
    ]
    description: str = (
        f"Browse {category_count} Kick game{'' if category_count == 1 else 's'} "
        "with drop campaigns"
    )
    if category_names:
        description += f", including {_join_names(category_names)}"
    description += ". Compare rewards and watch requirements across every game."

    games_url: str = build_absolute_uri(reverse("kick:game_list"))
    games_schema: dict[str, Any] = _collection_schema(
        name="Kick Games with Drops",
        description=description,
        url=games_url,
        items=[
            (
                " ".join((category.name or "").split()),
                build_absolute_uri(
                    reverse("kick:game_detail", args=[category.kick_id]),
                ),
            )
            for category in categories[:100]
        ],
    )
    games_page_image: str = next(
        (category.image_url for category in categories if category.image_url),
        "",
    )
    games_image_object: dict[str, Any] | None = (
        build_image_object(games_page_image, "Kick", "https://kick.com/")
        if games_page_image
        else None
    )
    if games_image_object:
        games_schema["image"] = games_image_object
        games_schema["primaryImageOfPage"] = games_image_object
    seo_context: dict[str, Any] = _build_seo_context(
        page_title="Kick Games with Drops, Rewards and Campaigns",
        page_description=description,
        seo_meta={
            "page_url": games_url,
            "page_image": build_absolute_uri(games_page_image)
            if games_page_image
            else None,
            "schema_data": games_schema,
        },
    )
    return render(
        request,
        "kick/category_list.html",
        {
            "categories": categories,
            **seo_context,
        },
    )


def category_list_table_view(request: HttpRequest) -> HttpResponse:
    """List of all Kick games in a compact list layout.

    Returns:
        An HttpResponse rendering the Kick games list view.
    """
    categories: list[KickCategory] = list(_game_list_categories())
    category_count: int = len(categories)
    category_names: list[str] = [
        " ".join((category.name or "").split())
        for category in categories[:3]
        if category.name
    ]
    description: str = (
        f"Browse {category_count} Kick game{'' if category_count == 1 else 's'} "
        "with drop campaigns"
    )
    if category_names:
        description += f", including {_join_names(category_names)}"
    description += ". Compare rewards and watch requirements across every game."

    table_page_image: str = next(
        (category.image_url for category in categories if category.image_url),
        "",
    )
    seo_context: dict[str, Any] = _build_seo_context(
        page_title="Kick Games List with Drops, Rewards and Campaigns",
        page_description=description,
        seo_meta={
            "page_url": build_absolute_uri(reverse("kick:game_list")),
            "page_image": build_absolute_uri(table_page_image)
            if table_page_image
            else None,
        },
    )
    return render(
        request,
        "kick/category_list_table.html",
        {
            "categories": categories,
            **seo_context,
        },
    )


# MARK: /kick/games/<kick_id>/
def category_detail_view(  # ruff:ignore[too-many-locals]
    request: HttpRequest,
    kick_id: int,
) -> HttpResponse:
    """Detail view for a Kick game with its drop campaigns.

    Args:
        request: The HTTP request object.
        kick_id: The unique identifier for the Kick game.

    Returns:
        An HttpResponse rendering the category detail template with the game information and its campaigns.

    Raises:
        Http404: If no game is found matching the kick_id.
    """
    try:
        category: KickCategory = KickCategory.objects.get(kick_id=kick_id)
    except KickCategory.DoesNotExist as exc:
        msg = "No game found matching the query"
        raise Http404(msg) from exc

    now: datetime.datetime = timezone.now()
    all_campaigns: list[KickDropCampaign] = list(
        KickDropCampaign.objects
        .filter(category=category)
        .select_related("organization")
        .prefetch_related(
            "channels__user",
            Prefetch("rewards", queryset=KickReward.with_facepunch_video()),
        )
        .order_by("-starts_at"),
    )

    active_campaigns: list[KickDropCampaign] = [
        c
        for c in all_campaigns
        if c.starts_at and c.ends_at and c.starts_at <= now <= c.ends_at
    ]
    upcoming_campaigns: list[KickDropCampaign] = [
        c for c in all_campaigns if c.starts_at and c.starts_at > now
    ]
    expired_campaigns: list[KickDropCampaign] = [
        c for c in all_campaigns if c.ends_at and c.ends_at < now
    ]
    active_campaigns_pagination = paginate(
        request,
        active_campaigns,
        param="active_page",
        per_page=25,
    )
    upcoming_campaigns_pagination = paginate(
        request,
        upcoming_campaigns,
        param="upcoming_page",
        per_page=25,
    )
    expired_campaigns_pagination = paginate(
        request,
        expired_campaigns,
        param="expired_page",
        per_page=25,
    )
    last_campaign_end_at, average_gap_days = campaign_timing_stats(
        (campaign.starts_at, campaign.ends_at) for campaign in all_campaigns
    )
    gallery_items: list[dict[str, str]] = []
    seen_reward_ids: set[str] = set()
    for campaign in all_campaigns:
        for reward in campaign.merged_rewards:
            if reward.kick_id in seen_reward_ids:
                continue
            seen_reward_ids.add(reward.kick_id)
            reward_image: str = reward.image_best_url
            if not reward_image and not reward.facepunch_video:
                continue
            gallery_items.append({
                "image_url": reward_image,
                "video": reward.facepunch_video or "",
                "title": reward.name,
                "kind": reward.in_app_reward_type_label or "Reward",
                "url": (
                    reverse("kick:campaign_detail", args=[campaign.kick_id])
                    + f"#reward-{reward.kick_id}"
                ),
            })
    gallery_items.sort(key=lambda item: item["title"].casefold())
    gallery_items_pagination = paginate(
        request,
        gallery_items,
        param="images_page",
        per_page=48,
    )

    breadcrumb_schema: str = _build_breadcrumb_schema([
        {"name": "Home", "url": build_absolute_uri("/")},
        {
            "name": "Kick",
            "url": build_absolute_uri(reverse("kick:dashboard")),
        },
        {
            "name": "Games",
            "url": build_absolute_uri(reverse("kick:game_list")),
        },
        {
            "name": category.name,
            "url": build_absolute_uri(
                reverse("kick:game_detail", args=[category.kick_id]),
            ),
        },
    ])

    category_url: str = build_absolute_uri(
        reverse("kick:game_detail", args=[category.kick_id]),
    )
    canonical_url: str = build_canonical_url(
        category_url,
        {
            "active_page": active_campaigns_pagination.page.number,
            "upcoming_page": upcoming_campaigns_pagination.page.number,
            "expired_page": expired_campaigns_pagination.page.number,
            "images_page": gallery_items_pagination.page.number,
        },
    )
    category_name: str = " ".join((category.name or "").split()) or str(
        category.kick_id,
    )
    if all_campaigns:
        category_summary: str = (
            f"{category_name} has {len(all_campaigns)} archived Kick drop "
            f"campaign{'' if len(all_campaigns) == 1 else 's'}."
        )
    else:
        category_summary = (
            f"{category_name} has no Kick drop campaigns in the TTVDrops archive yet."
        )
    category_description: str = _category_meta_description(
        category,
        all_campaigns,
        len(active_campaigns),
        len(upcoming_campaigns),
        len(expired_campaigns),
    )
    category_image: str = (
        build_absolute_uri(category.image_url) if category.image_url else ""
    )
    category_schema: dict[str, Any] = _collection_schema(
        name=f"{category_name} Kick drop campaigns",
        description=category_description,
        url=canonical_url,
        items=[
            (
                " ".join((campaign.name or "").split()),
                build_absolute_uri(
                    reverse("kick:campaign_detail", args=[campaign.kick_id]),
                ),
            )
            for campaign in all_campaigns[:50]
        ],
    )
    category_schema["datePublished"] = category.added_at.isoformat()
    category_schema["dateModified"] = category.updated_at.isoformat()
    if category_image:
        category_image_object = build_image_object(
            category_image,
            category_name,
            category.kick_url or category_url,
            copyright_notice=category_name,
        )
        category_schema["image"] = category_image_object
        category_schema["primaryImageOfPage"] = category_image_object

    seo_context: dict[str, Any] = _build_seo_context(
        page_title=f"{category_name} - Kick Drops and Campaigns",
        page_description=category_description,
        seo_meta={
            "page_url": canonical_url,
            "page_image": category_image,
            "schema_data": category_schema,
            "published_date": category.added_at.isoformat(),
            "modified_date": category.updated_at.isoformat(),
        },
    )
    seo_context["discord_embed_buttons"] = embed_buttons(
        ("Watch on Kick", f"https://kick.com/category/{category.slug}"),
        ("All campaigns", f"/kick/campaigns/?game={category.kick_id}"),
        ("Kick Drops", "https://kick.com/drops"),
    )
    technical_details: dict[str, Any] = {
        "kick_id": category.kick_id,
        "name": category.name,
        "slug": category.slug,
        "image_url": category.image_url,
        "added_at": category.added_at.isoformat() if category.added_at else None,
        "updated_at": category.updated_at.isoformat() if category.updated_at else None,
        "campaigns": [
            {
                "kick_id": campaign.kick_id,
                "name": campaign.name,
                "status": campaign.status,
                "starts_at": (
                    campaign.starts_at.isoformat() if campaign.starts_at else None
                ),
                "ends_at": (campaign.ends_at.isoformat() if campaign.ends_at else None),
                "organization": (
                    {
                        "kick_id": campaign.organization.kick_id,
                        "name": campaign.organization.name,
                    }
                    if campaign.organization
                    else None
                ),
            }
            for campaign in all_campaigns
        ],
    }
    return render(
        request,
        "kick/category_detail.html",
        {
            "category": category,
            "category_summary": category_summary,
            "selected_status": request.GET.get("status", ""),
            "active_campaigns": active_campaigns,
            "upcoming_campaigns": upcoming_campaigns,
            "expired_campaigns": expired_campaigns,
            "active_campaigns_pagination": active_campaigns_pagination,
            "upcoming_campaigns_pagination": upcoming_campaigns_pagination,
            "expired_campaigns_pagination": expired_campaigns_pagination,
            "gallery_items": gallery_items,
            "gallery_items_pagination": gallery_items_pagination,
            "total_campaigns": len(all_campaigns),
            "last_campaign_end_at": last_campaign_end_at,
            "average_gap_days": average_gap_days,
            "now": now,
            "selected_tab": get_selected_tab(
                request,
                default="campaign",
                allowed=frozenset({"campaign", "images", "json"}),
            ),
            "breadcrumb_schema": breadcrumb_schema,
            "technical_details_json": json.dumps(
                technical_details,
                indent=2,
                ensure_ascii=False,
            ),
            **seo_context,
        },
    )


# MARK: /kick/organizations/
def organization_list_view(request: HttpRequest) -> HttpResponse:
    """List of all Kick organizations.

    Returns:
        An HttpResponse rendering the organization list template with all organizations and their campaign counts.
    """
    orgs: list[KickOrganization] = list(
        KickOrganization.objects.annotate(
            campaign_count=Count("campaigns", distinct=True),
        ).order_by("name"),
    )

    org_count: int = len(orgs)
    org_names: list[str] = [
        " ".join((org.name or "").split()) for org in orgs[:3] if org.name
    ]
    description: str = (
        f"Browse {org_count} Kick organization{'' if org_count == 1 else 's'} "
        "that run drop campaigns"
    )
    if org_names:
        description += f", including {_join_names(org_names)}"
    description += ". See their rewards, watch requirements and campaign history."

    organizations_url: str = build_absolute_uri(
        reverse("kick:organization_list"),
    )
    organizations_schema: dict[str, Any] = _collection_schema(
        name="Kick Organizations with Drop Campaigns",
        description=description,
        url=organizations_url,
        items=[
            (
                " ".join((org.name or "").split()),
                build_absolute_uri(
                    reverse("kick:organization_detail", args=[org.kick_id]),
                ),
            )
            for org in orgs[:100]
        ],
    )
    organizations_page_image: str = next(
        (org.logo_url for org in orgs if org.logo_url),
        "",
    )
    organizations_image_object: dict[str, Any] | None = (
        build_image_object(
            organizations_page_image,
            "Kick",
            "https://kick.com/",
        )
        if organizations_page_image
        else None
    )
    if organizations_image_object:
        organizations_schema["image"] = organizations_image_object
        organizations_schema["primaryImageOfPage"] = organizations_image_object
    seo_context: dict[str, Any] = _build_seo_context(
        page_title="Kick Organizations with Drop Campaigns",
        page_description=description,
        seo_meta={
            "page_url": organizations_url,
            "page_image": build_absolute_uri(organizations_page_image)
            if organizations_page_image
            else None,
            "schema_data": organizations_schema,
        },
    )
    return render(
        request,
        "kick/org_list.html",
        {
            "orgs": orgs,
            "selected_tab": get_selected_tab(
                request,
                default="cards",
                allowed=frozenset({"cards", "list"}),
            ),
            **seo_context,
        },
    )


# MARK: /kick/organizations/<kick_id>/
def organization_detail_view(  # ruff:ignore[too-many-locals]
    request: HttpRequest,
    kick_id: str,
) -> HttpResponse:
    """Detail view for a Kick organization with its campaigns.

    Args:
        request: The HTTP request object.
        kick_id: The unique identifier for the Kick organization.

    Returns:
        An HttpResponse rendering the organization detail template with the organization information and its campaigns.

    Raises:
        Http404: If no organization is found matching the kick_id.
    """
    try:
        org: KickOrganization = KickOrganization.objects.get(kick_id=kick_id)
    except KickOrganization.DoesNotExist as exc:
        msg = "No organization found matching the query"
        raise Http404(msg) from exc

    now: datetime.datetime = timezone.now()
    campaigns: list[KickDropCampaign] = list(
        KickDropCampaign.objects
        .filter(organization=org)
        .select_related("category")
        .prefetch_related(
            Prefetch("rewards", queryset=KickReward.with_facepunch_video()),
            "channels__user",
        )
        .order_by("-starts_at"),
    )
    campaigns_pagination = paginate(
        request,
        campaigns,
        param="page",
        per_page=25,
    )

    org_name: str = " ".join((org.name or "").split()) or org.kick_id
    if campaigns:
        org_summary: str = (
            f"{org_name} has {len(campaigns)} archived Kick drop "
            f"campaign{'' if len(campaigns) == 1 else 's'}."
        )
    else:
        org_summary = (
            f"{org_name} has no Kick drop campaigns in the TTVDrops archive yet."
        )
    campaign_stats: dict[str, int] = {
        "active": sum(
            1
            for campaign in campaigns
            if campaign.starts_at
            and campaign.ends_at
            and campaign.starts_at <= now <= campaign.ends_at
        ),
        "upcoming": sum(
            1
            for campaign in campaigns
            if campaign.starts_at and campaign.starts_at > now
        ),
        "expired": sum(
            1 for campaign in campaigns if campaign.ends_at and campaign.ends_at < now
        ),
    }
    org_url: str = build_absolute_uri(
        reverse("kick:organization_detail", args=[org.kick_id]),
    )
    canonical_url: str = build_canonical_url(
        org_url,
        {"page": campaigns_pagination.page.number},
    )
    breadcrumb_schema: str = _build_breadcrumb_schema([
        {"name": "Home", "url": build_absolute_uri("/")},
        {
            "name": "Kick",
            "url": build_absolute_uri(reverse("kick:dashboard")),
        },
        {
            "name": "Organizations",
            "url": build_absolute_uri(reverse("kick:organization_list")),
        },
        {
            "name": org_name,
            "url": org_url,
        },
    ])

    org_description: str = _organization_meta_description(org, campaigns, now)
    org_image: str = build_absolute_uri(org.logo_url) if org.logo_url else ""

    organization_node: dict[str, Any] = {
        "@type": "Organization",
        "name": org_name,
        "url": org_url,
        "description": org_description,
    }
    if org_image:
        organization_node["logo"] = org_image
    if org.url:
        organization_node["sameAs"] = org.url

    webpage_node: dict[str, Any] = {
        "@type": "WebPage",
        "url": canonical_url,
        "datePublished": org.added_at.isoformat(),
        "dateModified": org.updated_at.isoformat(),
    }
    if org_image:
        webpage_node["primaryImageOfPage"] = build_image_object(
            org_image,
            org_name,
            org_url,
            copyright_notice=org_name,
        )
    organization_node["mainEntityOfPage"] = webpage_node

    graph: list[dict[str, Any]] = [organization_node]
    if campaigns:
        graph.append({
            "@type": "ItemList",
            "name": f"{org_name} Kick drop campaigns",
            "itemListElement": [
                {
                    "@type": "ListItem",
                    "position": index,
                    "name": " ".join((campaign.name or "").split()),
                    "url": build_absolute_uri(
                        reverse(
                            "kick:campaign_detail",
                            args=[campaign.kick_id],
                        ),
                    ),
                }
                for index, campaign in enumerate(campaigns[:50], start=1)
            ],
        })

    org_schema: dict[str, Any] = {
        "@context": "https://schema.org",
        "@graph": graph,
    }

    seo_context: dict[str, Any] = _build_seo_context(
        page_title=f"{org_name} - Kick Drop Campaigns and Rewards",
        page_description=org_description,
        seo_meta={
            "page_url": canonical_url,
            "page_image": org_image,
            "schema_data": org_schema,
            "published_date": org.added_at.isoformat(),
            "modified_date": org.updated_at.isoformat(),
        },
    )
    technical_details: dict[str, Any] = {
        "kick_id": org.kick_id,
        "name": org.name,
        "logo_url": org.logo_url,
        "url": org.url,
        "restricted": org.restricted,
        "added_at": org.added_at.isoformat() if org.added_at else None,
        "updated_at": org.updated_at.isoformat() if org.updated_at else None,
        "campaigns": [
            {
                "kick_id": campaign.kick_id,
                "name": campaign.name,
                "status": campaign.status,
                "starts_at": (
                    campaign.starts_at.isoformat() if campaign.starts_at else None
                ),
                "ends_at": (campaign.ends_at.isoformat() if campaign.ends_at else None),
                "category": (
                    {
                        "kick_id": campaign.category.kick_id,
                        "name": campaign.category.name,
                        "slug": campaign.category.slug,
                    }
                    if campaign.category
                    else None
                ),
                "rewards": [
                    {
                        "kick_id": reward.kick_id,
                        "name": reward.name,
                        "required_units": reward.required_units,
                        "image_best_url": reward.image_best_url,
                    }
                    for reward in campaign.rewards.all()
                ],
            }
            for campaign in campaigns
        ],
    }

    return render(
        request,
        "kick/organization_detail.html",
        {
            "org": org,
            "org_summary": org_summary,
            "campaign_stats": campaign_stats,
            "campaigns": campaigns,
            "campaigns_pagination": campaigns_pagination,
            "now": now,
            "selected_tab": get_selected_tab(
                request,
                default="campaign",
                allowed=frozenset({"campaign", "json"}),
            ),
            "breadcrumb_schema": breadcrumb_schema,
            "technical_details_json": json.dumps(
                technical_details,
                indent=2,
                ensure_ascii=False,
            ),
            **seo_context,
        },
    )
