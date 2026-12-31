"""Read-only inventories of external campaign links for archiving."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING
from typing import Literal
from typing import TypedDict

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from ninja import Field
from ninja import Query
from ninja import Router
from ninja import Schema
from pydantic import field_validator

from chzzk.models import ChzzkCampaign
from kick.models import KickDropCampaign
from twitch.models import DropCampaign
from twitch.models import Reward
from twitch.models import RewardCampaign

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from django.http import HttpRequest

api = Router(tags=["campaign-urls"])
Platform = Literal["twitch", "kick", "chzzk"]
PlatformFilter = Literal["all", Platform]
CampaignKind = Literal["drop_campaign", "reward_campaign"]
LinkType = Literal["details", "connect", "rewards", "web"]
validate_url = URLValidator(schemes=["http", "https"])


class CampaignURLQuery(Schema):
    """Choose the platform and whether to include campaign references."""

    platform: PlatformFilter = "all"
    urls_only: bool = Field(
        default=False,
        description="Use ?urls_only or ?urls_only=true for a JSON array of URL strings.",
    )

    @field_validator("urls_only", mode="before")
    @classmethod
    def _allow_bare_flag(cls, value: object) -> object:
        return True if isinstance(value, str) and not value else value


class CampaignURLSource(TypedDict):
    """The public campaign ID and field where a link was found."""

    platform: Platform
    kind: CampaignKind
    campaign_id: str
    field: str
    reward_id: str | None


class CampaignURL(TypedDict):
    """One external URL and every matching campaign reference."""

    url: str
    sources: list[CampaignURLSource]


class CampaignURLList(Schema):
    """All distinct HTTP(S) URLs in lexical order, including expired campaigns."""

    total: int
    items: list[CampaignURL]


CampaignURLResponse = CampaignURLList | list[str]


def _campaign_urls(
    query: CampaignURLQuery,
    link_type: LinkType | None = None,
) -> CampaignURLResponse:
    unique_urls: set[str] = set()
    links: dict[str, list[CampaignURLSource]] = defaultdict(list)

    def collect(
        site: Platform,
        queryset: QuerySet,
        campaign_id_field: str,
        fields: dict[str, LinkType],
        *,
        kind: CampaignKind = "drop_campaign",
        reward_id_field: str | None = None,
    ) -> None:
        if query.platform not in {"all", site}:
            return
        columns = [
            field
            for field, role in fields.items()
            if link_type is None or role == link_type
        ]
        if not columns:
            return

        queryset = queryset.exclude(**dict.fromkeys(columns, ""))
        if query.urls_only:
            # Skip IDs, model ordering and the join to the parent reward campaign.
            values = queryset.order_by().values_list(*columns).distinct()
            for urls in values.iterator():
                unique_urls.update(url.strip() for url in urls if url)
            return

        ids = [campaign_id_field]
        if reward_id_field:
            ids.append(reward_id_field)
        rows = queryset.order_by(*ids).values(*ids, *columns)
        for row in rows.iterator():
            for field in columns:
                url = row[field].strip()
                if not url:
                    continue
                links[url].append(
                    CampaignURLSource(
                        platform=site,
                        kind=kind,
                        campaign_id=str(row[campaign_id_field]),
                        field=field,
                        reward_id=row[reward_id_field] if reward_id_field else None,
                    ),
                )

    collect(
        "twitch",
        DropCampaign.objects.all(),
        "twitch_id",
        {"details_url": "details", "account_link_url": "connect", "web_url": "web"},
    )
    collect(
        "kick",
        KickDropCampaign.objects.all(),
        "kick_id",
        {"url": "details", "connect_url": "connect"},
    )
    collect(
        "chzzk",
        ChzzkCampaign.objects.exclude(state="TESTING"),
        "campaign_no",
        {
            "pc_link_url": "details",
            "mobile_link_url": "details",
            "account_link_url": "connect",
        },
    )
    collect(
        "twitch",
        RewardCampaign.objects.all(),
        "twitch_id",
        {"about_url": "rewards", "external_url": "rewards", "web_url": "web"},
        kind="reward_campaign",
    )
    collect(
        "twitch",
        Reward.objects.all(),
        "reward_campaign__twitch_id",
        {"redemption_url": "rewards"},
        kind="reward_campaign",
        reward_id_field="twitch_id",
    )

    # Validate each distinct value once without rewriting query strings or fragments.
    urls: list[str] = []
    for url in sorted(unique_urls if query.urls_only else links):
        try:
            validate_url(url)
        except ValidationError:
            continue
        urls.append(url)
    if query.urls_only:
        return urls
    return CampaignURLList(
        total=len(urls),
        items=[CampaignURL(url=url, sources=links[url]) for url in urls],
    )


@api.get(
    "/",
    response=CampaignURLResponse,
    summary="List all external campaign URLs",
    url_name="campaign-urls",
)
def list_campaign_urls(
    request: HttpRequest,
    query: Query[CampaignURLQuery],
) -> CampaignURLResponse:
    """Return all details, account linking, reward and source website URLs together.

    Each URL appears once. By default, each entry includes all matching campaign
    and reward references. Use `?urls_only` for a JSON array of strings.
    All dates are included. The response is unpaginated.
    """
    return _campaign_urls(query)


@api.get(
    "/details/",
    response=CampaignURLResponse,
    summary="List official campaign details URLs",
    url_name="campaign-details-urls",
)
def list_campaign_details_urls(
    request: HttpRequest,
    query: Query[CampaignURLQuery],
) -> CampaignURLResponse:
    """Return all official campaign details URLs, including Chzzk desktop and mobile pages."""
    return _campaign_urls(query, "details")


@api.get(
    "/connect/",
    response=CampaignURLResponse,
    summary="List account connection URLs",
    url_name="campaign-connect-urls",
)
def list_campaign_connect_urls(
    request: HttpRequest,
    query: Query[CampaignURLQuery],
) -> CampaignURLResponse:
    """Return all URLs for connecting an account to a drop campaign."""
    return _campaign_urls(query, "connect")


@api.get(
    "/rewards/",
    response=CampaignURLResponse,
    summary="List reward information and redemption URLs",
    url_name="campaign-reward-urls",
)
def list_campaign_reward_urls(
    request: HttpRequest,
    query: Query[CampaignURLQuery],
) -> CampaignURLResponse:
    """Return reward information and redemption URLs, currently available for Twitch."""
    return _campaign_urls(query, "rewards")
