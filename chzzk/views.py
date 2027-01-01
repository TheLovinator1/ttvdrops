import json
import logging
from collections import OrderedDict
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urlencode

from django.conf import settings
from django.db.models import Count
from django.db.models import Max
from django.db.models import OuterRef
from django.db.models import Prefetch
from django.db.models import Q
from django.db.models import Subquery
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import format_html
from django.utils.safestring import SafeText
from django.views import generic

from chzzk import models
from core.base_url import build_absolute_uri
from core.campaign_timing import campaign_time_left_badge
from core.campaign_timing import campaign_timing_stats
from core.discord_embed import CHZZK_ACCENT_COLOR
from core.discord_embed import embed_buttons
from core.pagination import build_canonical_url
from core.pagination import paginate
from core.seo import build_image_object
from core.seo import build_meta_description
from core.seo import truncate_title
from core.tabs import get_selected_tab
from publishers.models import Asset as PublisherAsset
from twitch.feeds import TTVDropsBaseFeed

if TYPE_CHECKING:
    import datetime

    from django.db.models.query import QuerySet
    from django.http import HttpResponse
    from django.http.request import HttpRequest

    from core.seo import SeoMeta

logger: logging.Logger = logging.getLogger("ttvdrops.chzzk.views")


def _build_seo_context(
    page_title: str = "Chzzk Drops",
    page_description: str | None = None,
    seo_meta: SeoMeta | None = None,
) -> dict[str, Any]:
    """Build SEO context for template rendering.

    Args:
        page_title: Title for ``<title>`` and Open Graph tags.
        page_description: Description for meta and Open Graph tags.
        seo_meta: Optional typed SEO metadata.

    Returns:
        SEO-related template context variables.
    """
    default_description = "Archive of Chzzk drops, campaigns, rewards, and more."
    padding = (
        "Explore the Chzzk drops archive, follow new campaigns via RSS feeds, "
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
        "discord_embed_accent_color": CHZZK_ACCENT_COLOR,
        "discord_embed_buttons": embed_buttons(
            ("Chzzk Drops", "https://chzzk.naver.com/"),
            ("Campaigns", "/chzzk/campaigns/"),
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


def _reward_titles(campaigns: list[models.ChzzkCampaign], limit: int = 4) -> list[str]:
    """Return up to ``limit`` unique reward titles, preserving order.

    Returns:
        Unique reward titles, capped at ``limit`` entries.
    """
    titles: list[str] = []
    seen: set[str] = set()
    for campaign in campaigns:
        for reward in campaign.rewards.all():
            title: str = " ".join((reward.title or "").split())
            key: str = title.casefold()
            if not title or key in seen:
                continue
            seen.add(key)
            titles.append(title)
            if len(titles) >= limit:
                return titles
    return titles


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
            return date_format(local_end, "j M Y")
        if local_start.year == local_end.year and local_start.month == local_end.month:
            return f"{local_start.day}\u2013{local_end.day} {date_format(local_end, 'M Y')}"
        return (
            f"{date_format(local_start, 'j M Y')} \u2013 "
            f"{date_format(local_end, 'j M Y')}"
        )
    if end:
        return f"until {date_format(timezone.localtime(end), 'j M Y')}"
    if start:
        return f"from {date_format(timezone.localtime(start), 'j M Y')}"
    return ""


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


def _reward_art() -> Prefetch:
    return Prefetch(
        "rewards",
        queryset=models.ChzzkReward.objects.annotate(
            publisher_video=PublisherAsset.latest_video_for("chzzk_rewards"),
        ),
    )


def dashboard_view(request: HttpRequest) -> HttpResponse:
    """View function for the dashboard page showing all the active chzzk campaigns.

    Args:
        request (HttpRequest): The incoming HTTP request.

    Returns:
        HttpResponse: The HTTP response containing the rendered dashboard page.
    """
    now = timezone.now()
    active_campaigns: QuerySet[models.ChzzkCampaign, models.ChzzkCampaign] = (
        models.ChzzkCampaign.objects
        .filter(end_date__gte=now)
        .exclude(state="TESTING")
        .prefetch_related(_reward_art())
        .order_by("-start_date")
    )
    counts: dict[str, int] = {
        "active_campaigns": active_campaigns.count(),
        "total_campaigns": models.ChzzkCampaign.objects.exclude(
            state="TESTING",
        ).count(),
        "total_rewards": models.ChzzkReward.objects.count(),
    }
    dashboard_games: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for campaign in active_campaigns:
        game = dashboard_games.setdefault(
            campaign.category_id,
            {
                "id": campaign.category_id,
                "name": campaign.category_display,
                "url": campaign.category_url,
                "campaigns": [],
            },
        )
        game["campaigns"].append(campaign)

    active_count: int = counts["active_campaigns"]
    game_count: int = len(dashboard_games)
    campaign_names: list[str] = [
        " ".join((campaign.title or "").split())
        for campaign in active_campaigns[:3]
        if campaign.title
    ]
    description: str = (
        f"Track {active_count} active Chzzk drop campaign"
        f"{'' if active_count == 1 else 's'} from "
        f"{game_count} game{'' if game_count == 1 else 's'}"
    )
    if campaign_names:
        description += f", including {_join_names(campaign_names)}"
    description += ". Browse rewards and schedules for every drop."

    dashboard_url: str = build_absolute_uri(reverse("chzzk:dashboard"))
    dashboard_schema: dict[str, Any] = _collection_schema(
        name="Active Chzzk Drop Campaigns",
        description=description,
        url=dashboard_url,
        items=[
            (
                " ".join((campaign.title or "").split()),
                build_absolute_uri(
                    reverse("chzzk:campaign_detail", args=[campaign.campaign_no]),
                ),
            )
            for campaign in active_campaigns[:25]
        ],
    )
    dashboard_image: str = next(
        (
            campaign.image_best_url
            for campaign in active_campaigns
            if campaign.image_best_url
        ),
        "",
    )
    dashboard_image_object: dict[str, Any] | None = (
        build_image_object(
            dashboard_image,
            "Chzzk",
            "https://chzzk.naver.com/",
        )
        if dashboard_image
        else None
    )
    if dashboard_image_object:
        dashboard_schema["image"] = dashboard_image_object
        dashboard_schema["primaryImageOfPage"] = dashboard_image_object
    seo_context: dict[str, Any] = _build_seo_context(
        page_title="Chzzk Drops - Campaigns, Rewards and Schedule",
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
        request=request,
        template_name="chzzk/dashboard.html",
        context={
            "active_campaigns": active_campaigns,
            "dashboard_games": list(dashboard_games.values()),
            "counts": counts,
            "now": now,
            **seo_context,
        },
    )


def _game_list_rows() -> list[dict[str, Any]]:
    """Return GAME categories with campaign counts and representative artwork."""
    now = timezone.now()
    latest_campaign = (
        models.ChzzkCampaign.objects
        .filter(
            category_type=OuterRef("category_type"),
            category_id=OuterRef("category_id"),
        )
        .exclude(state="TESTING")
        .order_by("-start_date")
    )
    queryset = (
        models.ChzzkCampaign.objects
        .filter(category_type__iexact="GAME")
        .exclude(state="TESTING")
        .values("category_type", "category_id")
        .annotate(
            category_value=Max("category_value"),
            campaign_count=Count("id"),
            active_campaign_count=Count(
                "id",
                filter=Q(start_date__lte=now, end_date__gte=now),
            ),
            upcoming_campaign_count=Count(
                "id",
                filter=Q(start_date__gt=now),
            ),
            last_campaign_ended_at=Max(
                "end_date",
                filter=Q(end_date__lt=now),
            ),
            latest_image_url=Subquery(latest_campaign.values("image_url")[:1]),
            latest_image_file=Subquery(latest_campaign.values("image_file")[:1]),
        )
        .order_by("category_value", "category_id")
    )

    rows: list[dict[str, Any]] = []
    for row in queryset:
        category_value: str = row["category_value"] or row["category_id"]
        category_id_display: str = row["category_id"].replace("_", " ")
        category_display: str = (
            f"{category_value} ({category_id_display})"
            if category_id_display and category_id_display != category_value
            else category_value
        )
        image_file: str = row.pop("latest_image_file") or ""
        image_url: str = row.pop("latest_image_url") or ""
        image_best_url: str = (
            f"{settings.MEDIA_URL.rstrip('/')}/{image_file.lstrip('/')}"
            if image_file
            else image_url
        )
        rows.append({
            **row,
            "category_value": category_value,
            "category_id_display": category_id_display,
            "category_display": category_display,
            "category_url": reverse(
                "chzzk:game_detail",
                args=[row["category_id"]],
            ),
            "image_best_url": image_best_url,
        })

    return rows


def game_list_view(request: HttpRequest) -> HttpResponse:
    """Show Chzzk games in a grid layout.

    Returns:
        The rendered Chzzk games grid.
    """
    games: list[dict[str, Any]] = _game_list_rows()
    game_count: int = len(games)
    game_names: list[str] = [
        str(game["category_value"]) for game in games[:3] if game.get("category_value")
    ]
    description: str = (
        f"Browse {game_count} Chzzk game{'' if game_count == 1 else 's'} "
        "with drop campaigns"
    )
    if game_names:
        description += f", including {_join_names(game_names)}"
    description += ". Compare rewards and watch requirements across every game."

    games_url: str = build_absolute_uri(reverse("chzzk:game_list"))
    games_schema: dict[str, Any] = _collection_schema(
        name="Chzzk Games with Drops",
        description=description,
        url=games_url,
        items=[
            (
                str(game["category_value"]),
                build_absolute_uri(str(game["category_url"])),
            )
            for game in games[:100]
        ],
    )
    games_page_image: str = next(
        (str(game["image_best_url"]) for game in games if game.get("image_best_url")),
        "",
    )
    games_image_object: dict[str, Any] | None = (
        build_image_object(
            games_page_image,
            "Chzzk",
            "https://chzzk.naver.com/",
        )
        if games_page_image
        else None
    )
    if games_image_object:
        games_schema["image"] = games_image_object
        games_schema["primaryImageOfPage"] = games_image_object
    seo_context: dict[str, Any] = _build_seo_context(
        page_title="Chzzk Games with Drops, Rewards and Campaigns",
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
        "chzzk/category_list.html",
        {
            "games": games,
            **seo_context,
        },
    )


def game_list_table_view(request: HttpRequest) -> HttpResponse:
    """Show Chzzk games in a list layout.

    Returns:
        The rendered Chzzk games list.
    """
    games: list[dict[str, Any]] = _game_list_rows()
    game_count: int = len(games)
    game_names: list[str] = [
        str(game["category_value"]) for game in games[:3] if game.get("category_value")
    ]
    description: str = (
        f"Browse {game_count} Chzzk game{'' if game_count == 1 else 's'} "
        "with drop campaigns"
    )
    if game_names:
        description += f", including {_join_names(game_names)}"
    description += ". Compare rewards and watch requirements across every game."

    table_page_image: str = next(
        (str(game["image_best_url"]) for game in games if game.get("image_best_url")),
        "",
    )
    seo_context: dict[str, Any] = _build_seo_context(
        page_title="Chzzk Games List with Drops, Rewards and Campaigns",
        page_description=description,
        seo_meta={
            "page_url": build_absolute_uri(reverse("chzzk:game_list")),
            "page_image": build_absolute_uri(table_page_image)
            if table_page_image
            else None,
        },
    )
    return render(
        request,
        "chzzk/category_list_table.html",
        {
            "games": games,
            **seo_context,
        },
    )


def _category_campaigns(
    category_type: str,
    category_id: str,
) -> list[models.ChzzkCampaign]:
    """Return non-testing campaigns for a Chzzk category.

    Returns:
        Campaigns belonging to the category.

    Raises:
        Http404: If the category has no non-testing campaigns.
    """
    campaigns: list[models.ChzzkCampaign] = list(
        models.ChzzkCampaign.objects
        .filter(
            category_type__iexact=category_type,
            category_id=category_id,
        )
        .exclude(state="TESTING")
        .prefetch_related(_reward_art())
        .order_by("-start_date"),
    )
    if not campaigns:
        msg = "No campaigns found for this category"
        raise Http404(msg)
    return campaigns


def _render_category_detail(  # ruff:ignore[too-many-locals, too-many-statements]
    request: HttpRequest,
    category_type: str,
    category_id: str,
) -> HttpResponse:
    """Render all campaigns belonging to a Chzzk category.

    Returns:
        The rendered category detail response.
    """
    campaigns: list[models.ChzzkCampaign] = _category_campaigns(
        category_type,
        category_id,
    )
    now = timezone.now()
    category_value: str = next(
        (campaign.category_value for campaign in campaigns if campaign.category_value),
        category_id,
    )
    category_id_display: str = category_id.replace("_", " ")
    category_display: str = (
        f"{category_value} ({category_id_display})"
        if category_id_display and category_id_display != category_value
        else category_value
    )
    active_campaigns: list[models.ChzzkCampaign] = [
        campaign
        for campaign in campaigns
        if campaign.start_date <= now <= campaign.end_date
    ]
    upcoming_campaigns: list[models.ChzzkCampaign] = [
        campaign for campaign in campaigns if campaign.start_date > now
    ]
    expired_campaigns: list[models.ChzzkCampaign] = [
        campaign for campaign in campaigns if campaign.end_date < now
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
    reward_count: int = sum(len(campaign.rewards.all()) for campaign in campaigns)
    gallery_items: list[dict[str, str]] = []
    seen_reward_keys: set[tuple[int, int]] = set()
    for campaign in campaigns:
        for reward in campaign.rewards.all():  # pyright: ignore[reportAttributeAccessIssue]
            reward_key = (campaign.campaign_no, reward.reward_no)
            if reward_key in seen_reward_keys:
                continue
            seen_reward_keys.add(reward_key)
            reward_image: str = reward.image_best_url
            if not reward_image:
                continue
            gallery_items.append({
                "image_url": reward_image,
                "title": reward.title,
                "kind": reward.reward_type or "Reward",
                "url": (
                    reverse("chzzk:campaign_detail", args=[campaign.campaign_no])
                    + f"#reward-{reward.reward_no}"
                ),
            })
    gallery_items.sort(key=lambda item: item["title"].casefold())
    gallery_items_pagination = paginate(
        request,
        gallery_items,
        param="images_page",
        per_page=48,
    )
    last_campaign_end_at, average_gap_days = campaign_timing_stats(
        (campaign.start_date, campaign.end_date) for campaign in campaigns
    )

    campaign_count: int = len(campaigns)
    status_bits: list[str] = []
    if active_campaigns:
        status_bits.append(f"{len(active_campaigns)} active")
    if upcoming_campaigns:
        status_bits.append(f"{len(upcoming_campaigns)} upcoming")
    if expired_campaigns:
        status_bits.append(f"{len(expired_campaigns)} archived")
    description: str = (
        f"{category_display} has {campaign_count} Chzzk drop campaign"
        f"{'' if campaign_count == 1 else 's'}"
    )
    if status_bits:
        description += f" ({', '.join(status_bits)})"
    description += "."
    reward_titles: list[str] = _reward_titles(campaigns)
    if reward_titles:
        description += f" Rewards include {_join_names(reward_titles)}."
    latest_campaign = campaigns[0]
    latest_title: str = " ".join((latest_campaign.title or "").split())
    period: str = _format_date_range(
        latest_campaign.start_date,
        latest_campaign.end_date,
    )
    if latest_title and period:
        description += f" Latest: {latest_title} ({period})."

    category_type: str = campaigns[0].category_type
    if category_type.upper() == "GAME":
        category_url: str = build_absolute_uri(
            reverse("chzzk:game_detail", args=[category_id]),
        )
    else:
        category_url = build_absolute_uri(
            reverse("chzzk:category_detail", args=[category_type, category_id]),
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
    category_image: str = (
        build_absolute_uri(latest_campaign.image_best_url)
        if latest_campaign.image_best_url
        else ""
    )
    category_schema: dict[str, Any] = _collection_schema(
        name=f"{category_display} Chzzk drop campaigns",
        description=description,
        url=canonical_url,
        items=[
            (
                " ".join((campaign.title or "").split()),
                build_absolute_uri(
                    reverse("chzzk:campaign_detail", args=[campaign.campaign_no]),
                ),
            )
            for campaign in campaigns[:50]
        ],
    )
    if category_image:
        category_image_object = build_image_object(
            category_image,
            category_display,
            category_url,
            copyright_notice=category_display,
        )
        category_schema["image"] = category_image_object
        category_schema["primaryImageOfPage"] = category_image_object

    seo_context: dict[str, Any] = _build_seo_context(
        page_title=f"{category_display} - Chzzk Drops and Campaigns",
        page_description=description,
        seo_meta={
            "page_url": canonical_url,
            "page_image": category_image,
            "schema_data": category_schema,
        },
    )

    return render(
        request=request,
        template_name="chzzk/category_detail.html",
        context={
            "selected_status": request.GET.get("status", ""),
            "selected_tab": get_selected_tab(
                request,
                default="campaign",
                allowed=frozenset({"campaign", "images"}),
            ),
            "category_type": category_type,
            "category_id": category_id,
            "category_value": category_value,
            "category_display": category_display,
            "category_summary": description,
            "campaigns": campaigns,
            "active_campaigns": active_campaigns,
            "upcoming_campaigns": upcoming_campaigns,
            "expired_campaigns": expired_campaigns,
            "active_campaigns_pagination": active_campaigns_pagination,
            "upcoming_campaigns_pagination": upcoming_campaigns_pagination,
            "expired_campaigns_pagination": expired_campaigns_pagination,
            "gallery_items": gallery_items,
            "gallery_items_pagination": gallery_items_pagination,
            "latest_campaign": latest_campaign,
            "now": now,
            "active_count": len(active_campaigns),
            "upcoming_count": len(upcoming_campaigns),
            "expired_count": len(expired_campaigns),
            "reward_count": reward_count,
            "last_campaign_end_at": last_campaign_end_at,
            "average_gap_days": average_gap_days,
            **seo_context,
        },
    )


def game_detail_view(request: HttpRequest, category_id: str) -> HttpResponse:
    """Show all Chzzk campaigns for a GAME category.

    Returns:
        The rendered game detail response.
    """
    return _render_category_detail(request, "GAME", category_id)


def category_detail_view(
    request: HttpRequest,
    category_type: str,
    category_id: str,
) -> HttpResponse:
    """Show all Chzzk campaigns for a non-game category.

    Returns:
        The rendered category detail response.
    """
    return _render_category_detail(request, category_type, category_id)


class CampaignListView(generic.ListView):
    """List view showing all chzzk campaigns."""

    model = models.ChzzkCampaign
    template_name = "chzzk/campaign_list.html"
    context_object_name = "campaigns"
    paginate_by = 25

    def _show_testing(self) -> bool:
        """Return whether testing campaigns should be included.

        Testing campaigns are hidden by default; ``show_testing=1`` reveals them.
        """
        return self.request.GET.get("show_testing") == "1"

    def get_queryset(self) -> QuerySet[models.ChzzkCampaign, models.ChzzkCampaign]:
        """Return campaigns filtered by the selected status tab."""
        queryset = super().get_queryset()
        if not self._show_testing():
            queryset = queryset.exclude(state="TESTING")
        status: str = self.request.GET.get("status", "")
        now = timezone.now()

        if status == "active":
            queryset = queryset.filter(start_date__lte=now, end_date__gte=now)
        elif status == "upcoming":
            queryset = queryset.filter(start_date__gt=now)
        elif status == "expired":
            queryset = queryset.filter(end_date__lt=now)
        elif status == "ios":
            queryset = queryset.filter(has_ios_based_reward=True)

        return queryset.order_by("-start_date")

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        """Add SEO metadata to the campaign list context.

        Args:
            **kwargs: Additional context data.

        Returns:
            dict[str, Any]: Context data with page title and description.
        """
        context: dict[str, Any] = super().get_context_data(**kwargs)
        context["now"] = timezone.now()
        status: str = self.request.GET.get("status", "")
        context["selected_status"] = status
        context["show_testing"] = self._show_testing()
        status_label: str = (
            status if status in {"active", "upcoming", "expired", "ios"} else ""
        )

        paginator = context.get("paginator")
        page_obj = context.get("page_obj")
        page_number: int = page_obj.number if page_obj is not None else 1
        campaign_count: int = (
            paginator.count if paginator is not None else len(context["campaigns"])
        )
        description: str = (
            f"Browse {campaign_count}"
            f"{f' {status_label}' if status_label else ''} "
            f"Chzzk drop campaign{'' if campaign_count == 1 else 's'} "
            "with rewards, watch requirements and dates."
        )

        page_title: str = "Chzzk Drop Campaigns, Rewards and Archive"
        if status_label:
            page_title += f" ({status_label.capitalize()})"

        list_path: str = reverse("chzzk:campaign_list")
        query_params: dict[str, str] = {}
        if status_label:
            query_params["status"] = status_label
        if self._show_testing():
            query_params["show_testing"] = "1"
        if query_params:
            list_path += f"?{urlencode(query_params)}"
        list_url: str = build_absolute_uri(
            build_canonical_url(list_path, {"page": page_number}),
        )

        list_schema: dict[str, Any] = _collection_schema(
            name=page_title,
            description=description,
            url=list_url,
            items=[
                (
                    " ".join((campaign.title or "").split()),
                    build_absolute_uri(
                        reverse(
                            "chzzk:campaign_detail",
                            args=[campaign.campaign_no],
                        ),
                    ),
                )
                for campaign in context["campaigns"]
            ],
        )
        list_page_image: str = next(
            (
                campaign.image_best_url
                for campaign in context["campaigns"]
                if campaign.image_best_url
            ),
            "",
        )
        list_image_object: dict[str, Any] | None = (
            build_image_object(
                list_page_image,
                "Chzzk",
                "https://chzzk.naver.com/",
            )
            if list_page_image
            else None
        )
        if list_image_object:
            list_schema["image"] = list_image_object
            list_schema["primaryImageOfPage"] = list_image_object
        context.update(
            _build_seo_context(
                page_title=page_title,
                page_description=description,
                seo_meta={
                    "page_url": list_url,
                    "page_image": build_absolute_uri(list_page_image)
                    if list_page_image
                    else None,
                    "schema_data": list_schema,
                },
            ),
        )
        return context


def campaign_detail_view(  # ruff:ignore[too-many-locals, too-many-statements]
    request: HttpRequest,
    campaign_no: int,
) -> HttpResponse:
    """View function for the campaign detail page showing information about a single chzzk campaign.

    Args:
        request (HttpRequest): The incoming HTTP request.
        campaign_no (int): The campaign number of the campaign to display.

    Returns:
        HttpResponse: The HTTP response containing the rendered campaign detail page.
    """
    campaign: models.ChzzkCampaign = get_object_or_404(
        models.ChzzkCampaign.objects.prefetch_related(_reward_art()),
        campaign_no=campaign_no,
    )
    now = timezone.now()
    if campaign.start_date <= now <= campaign.end_date:
        campaign_status: str = "active"
    elif campaign.start_date > now:
        campaign_status = "upcoming"
    else:
        campaign_status = "expired"

    rewards: QuerySet[models.ChzzkReward, models.ChzzkReward] = campaign.rewards.all()  # pyright: ignore[reportAttributeAccessIssue]
    time_left_badge, time_left_badge_class = campaign_time_left_badge(
        campaign.start_date,
        campaign.end_date,
        now,
    )
    campaign_progress_percent: int = 0
    if (
        campaign.start_date
        and campaign.end_date
        and campaign.end_date > campaign.start_date
    ):
        if now >= campaign.end_date:
            campaign_progress_percent = 100
        elif now > campaign.start_date:
            elapsed: float = (now - campaign.start_date).total_seconds()
            total: float = (campaign.end_date - campaign.start_date).total_seconds()
            campaign_progress_percent = round(elapsed / total * 100)
    technical_details: dict[str, Any] = {
        "campaign_no": campaign.campaign_no,
        "title": campaign.title,
        "description": campaign.description,
        "image_url": campaign.image_url,
        "image_best_url": campaign.image_best_url,
        "category_type": campaign.category_type,
        "category_id": campaign.category_id,
        "category_value": campaign.category_value,
        "category_display": campaign.category_display,
        "pc_link_url": campaign.pc_link_url,
        "mobile_link_url": campaign.mobile_link_url,
        "service_id": campaign.service_id,
        "state": campaign.state,
        "status": campaign_status,
        "start_date": (
            campaign.start_date.isoformat() if campaign.start_date else None
        ),
        "end_date": campaign.end_date.isoformat() if campaign.end_date else None,
        "has_ios_based_reward": campaign.has_ios_based_reward,
        "drops_campaign_not_started": campaign.drops_campaign_not_started,
        "campaign_reward_type": campaign.campaign_reward_type,
        "reward_type": campaign.reward_type,
        "account_link_url": campaign.account_link_url,
        "scraped_at": campaign.scraped_at.isoformat() if campaign.scraped_at else None,
        "source_api": campaign.source_api,
        "rewards": [
            {
                "reward_no": reward.reward_no,
                "title": reward.title,
                "reward_type": reward.reward_type,
                "campaign_reward_type": reward.campaign_reward_type,
                "condition_type": reward.condition_type,
                "condition_for_minutes": reward.condition_for_minutes,
                "ios_based_reward": reward.ios_based_reward,
                "code_remaining_count": reward.code_remaining_count,
                "image_url": reward.image_url,
                "image_best_url": reward.image_best_url,
            }
            for reward in rewards
        ],
    }

    campaign_title: str = " ".join((campaign.title or "").split()) or str(
        campaign_no,
    )
    category_name: str = " ".join((campaign.category_display or "").split())
    reward_titles: list[str] = _reward_titles([campaign])
    period: str = _format_date_range(campaign.start_date, campaign.end_date)

    if reward_titles:
        description: str = (
            f"Earn {_join_names(reward_titles)} in {campaign_title}, "
            "a Chzzk drop campaign"
        )
    else:
        description = f"{campaign_title} is a Chzzk drop campaign"
    if category_name and category_name != campaign_title:
        description += f" for {category_name}"
    if period:
        if campaign.start_date > now:
            description += f"; starts {period}"
        elif campaign.end_date < now:
            description += f"; ran {period}"
        else:
            description += f"; runs {period}"
    description += "."

    campaign_url: str = build_absolute_uri(
        reverse("chzzk:campaign_detail", args=[campaign.campaign_no]),
    )
    campaign_image: str = (
        build_absolute_uri(campaign.image_best_url) if campaign.image_best_url else ""
    )
    campaign_event: dict[str, Any] = {
        "@type": "Event",
        "name": campaign_title,
        "description": description,
        "url": campaign_url,
        "eventStatus": "https://schema.org/EventScheduled",
        "eventAttendanceMode": "https://schema.org/OnlineEventAttendanceMode",
        "location": {"@type": "VirtualLocation", "url": "https://chzzk.naver.com/"},
        "startDate": campaign.start_date.isoformat(),
        "endDate": campaign.end_date.isoformat(),
    }
    if campaign_image:
        chzzk_creator_name: str = campaign.category_display or "Chzzk"
        chzzk_creator_url: str = (
            build_absolute_uri(campaign.category_url)
            if campaign.category_display
            else "https://chzzk.naver.com/"
        )
        campaign_event["image"] = build_image_object(
            campaign_image,
            chzzk_creator_name,
            chzzk_creator_url,
            copyright_notice=chzzk_creator_name,
        )
    webpage_node: dict[str, Any] = {
        "@type": "WebPage",
        "url": campaign_url,
        "dateModified": campaign.scraped_at.isoformat(),
    }
    if "image" in campaign_event:
        webpage_node["primaryImageOfPage"] = campaign_event["image"]
    campaign_event["mainEntityOfPage"] = webpage_node
    campaign_schema: dict[str, Any] = {
        "@context": "https://schema.org",
        **campaign_event,
    }

    seo_context: dict[str, Any] = _build_seo_context(
        page_title=f"{campaign_title} - Chzzk Drop Campaign and Rewards",
        page_description=description,
        seo_meta={
            "page_url": campaign_url,
            "page_image": campaign_image,
            "schema_data": campaign_schema,
            "modified_date": campaign.scraped_at.isoformat(),
        },
    )
    seo_context["discord_embed_buttons"] = embed_buttons(
        ("Campaign page", campaign.pc_link_url),
        ("Chzzk Drops", "https://chzzk.naver.com/"),
        ("All campaigns", "/chzzk/campaigns/"),
    )

    return render(
        request=request,
        template_name="chzzk/campaign_detail.html",
        context={
            "campaign": campaign,
            "publisher_snapshots": campaign.publisher_snapshots.only(
                "title",
                "captured_at",
                "locale",
            )[:3],
            "campaign_video": rewards[0].publisher_video if len(rewards) == 1 else None,
            "campaign_status": campaign_status,
            "time_left_badge": time_left_badge,
            "time_left_badge_class": time_left_badge_class,
            "rewards": rewards,
            "now": now,
            "campaign_progress_percent": campaign_progress_percent,
            "selected_tab": get_selected_tab(
                request,
                default="campaign",
                allowed=frozenset({"campaign", "json"}),
            ),
            "technical_details_json": json.dumps(
                technical_details,
                indent=2,
                ensure_ascii=False,
            ),
            **seo_context,
        },
    )


class ChzzkCampaignFeed(TTVDropsBaseFeed):
    """RSS feed for the latest chzzk campaigns."""

    title: str = "chzzk campaigns"
    link: str = "/chzzk/campaigns/"
    description: str = "Latest chzzk campaigns"

    def get_object(self, request: HttpRequest) -> HttpRequest:
        """Pass the current request to the feed's item selector.

        Returns:
            HttpRequest: The current request.
        """
        return request

    def items(
        self,
        request: HttpRequest,
    ) -> QuerySet[models.ChzzkCampaign, models.ChzzkCampaign]:
        """Return the latest chzzk campaigns with raw_json data, ordered by start date.

        Returns:
            QuerySet: A queryset of ChzzkCampaign objects.
        """
        try:
            limit = max(0, int(request.GET.get("limit", 50)))
        except ValueError, TypeError:
            limit = 50
        return (
            models.ChzzkCampaign.objects
            .filter(
                Q(raw_json_v1__isnull=False) | Q(raw_json_v2__isnull=False),
            )
            .exclude(state="TESTING")
            .order_by(
                "-start_date",
            )[:limit]
        )

    def item_title(self, item: models.ChzzkCampaign) -> str:
        """Return the title of the feed item, which is the campaign title.

        Args:
            item (ChzzkCampaign): The campaign object for the feed item.

        Returns:
            str: The title of the feed item.
        """
        return item.title

    def item_description(self, item: models.ChzzkCampaign) -> SafeText:
        """Return the description of the feed item, which includes the campaign image and description.

        Args:
            item (ChzzkCampaign): The campaign object for the feed item.

        Returns:
            SafeText: The HTML description of the feed item.
        """
        parts: list[SafeText] = []
        image_url: str = getattr(item, "image_best_url", "")
        if image_url:
            parts.append(
                format_html(
                    '<img src="{}" alt="{}" width="320" height="180" />',
                    self._absolute_url(image_url),
                    item.title,
                ),
            )
        if getattr(item, "description", ""):
            parts.append(format_html("<p>{}</p>", item.description))

        # Link back to the PC detail URL when available
        if getattr(item, "pc_link_url", ""):
            parts.append(
                format_html('<p><a href="{}">Details</a></p>', item.pc_link_url),
            )

        return SafeText("".join(str(p) for p in parts))

    def item_link(self, item: models.ChzzkCampaign) -> str:
        """Return the URL for the feed item, which is the campaign detail page.

        Args:
            item (ChzzkCampaign): The campaign object for the feed item.

        Returns:
            str: The URL for the feed item.
        """
        return reverse("chzzk:campaign_detail", args=[item.campaign_no])

    def item_guid(self, item: models.ChzzkCampaign) -> str:
        """Keep existing feed identifiers stable after fixing detail links.

        Returns:
            str: The existing identifier based on the database primary key.
        """
        return self._feed_id_url(reverse("chzzk:campaign_detail", args=[item.pk]))

    def item_pubdate(self, item: models.ChzzkCampaign) -> datetime.datetime:
        """Return the publication date of the feed item, which is the campaign start date.

        Args:
            item (ChzzkCampaign): The campaign object for the feed item.

        Returns:
            datetime.datetime: The publication date of the feed item.
        """
        return getattr(item, "start_date", timezone.now()) or timezone.now()

    def item_updateddate(self, item: models.ChzzkCampaign) -> datetime.datetime:
        """Return the last updated date of the feed item, which is the campaign scraped date.

        Args:
            item (ChzzkCampaign): The campaign object for the feed item.

        Returns:
            datetime.datetime: The last updated date of the feed item.
        """
        return getattr(item, "scraped_at", timezone.now()) or timezone.now()

    def item_author_name(self, item: models.ChzzkCampaign) -> str:
        """Return the author name for the feed item. Since we don't have a specific author, return a default value.

        Args:
            item (ChzzkCampaign): The campaign object for the feed item.

        Returns:
            str: The author name for the feed item.
        """
        return item.category_id or "Unknown Category"

    def feed_url(self) -> str:
        """Return the URL of the feed itself.

        Returns:
            str: The URL of the feed.
        """
        return reverse("chzzk:campaign_feed")
