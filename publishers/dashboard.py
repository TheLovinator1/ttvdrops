"""Build game cards from archived campaign relationships and source identities."""

from collections import defaultdict
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urlencode

from django.db.models import Q
from django.urls import reverse

from facepunch.models import FacepunchSnapshot
from overwatch.models import OverwatchSnapshot
from publishers.models import Asset
from publishers.models import Snapshot
from publishers.sources import Publisher

if TYPE_CHECKING:
    from django.db.models import QuerySet

SOURCE_GAMES = {
    "warships": "World of Warships",
    "goals": "GOALS",
    "standoff2": "Standoff 2",
    "lastflag": "Last Flag",
    "spellcasters": "Spellcasters Chronicles",
    "enshrouded": "Enshrouded",
    "dreamlight": "Disney Dreamlight Valley",
    "ufl": "UFL",
    "darkanddarker": "Dark and Darker",
    "guildwars2": "Guild Wars 2",
    "naraka": "NARAKA: BLADEPOINT",
    "modernarmor": "World of Tanks Modern Armor",
}


def game_cards() -> list[dict[str, Any]]:
    """Return every archived game with its distinct captures and latest artwork."""
    groups = defaultdict(
        lambda: {"ids": set(), "campaigns": set(), "image": "", "latest": None},
    )
    rows = Snapshot.objects.only("pk", "publisher", "captured_at").prefetch_related(
        "twitch_campaigns__game",
        "kick_campaigns__category",
        "chzzk_campaigns",
    )
    previews = {}
    for asset in (
        Asset.objects
        .filter(
            error="",
            content_type__startswith="image/",
            file__startswith="publishers/media/",
        )
        .only("snapshot_id", "file")
        .order_by("pk")
    ):
        previews.setdefault(asset.snapshot_id, asset.file.url)
    for row in rows:
        names = defaultdict(set)
        for campaign in row.twitch_campaigns.all():
            if campaign.game:
                names[campaign.game.name].add(("twitch", campaign.pk))
        for campaign in row.kick_campaigns.all():
            if campaign.category:
                names[campaign.category.name].add(("kick", campaign.pk))
        for campaign in row.chzzk_campaigns.all():
            if campaign.category_value:
                names[campaign.category_value].add(("chzzk", campaign.pk))
        if row.publisher in SOURCE_GAMES:
            name = SOURCE_GAMES[row.publisher]
            names = {name: set().union(*names.values()) if names else set()}
        if not names:
            names = {Publisher(row.publisher).label: set()}
        for name, campaigns in names.items():
            card = groups[name]
            card["ids"].add(row.pk)
            card["campaigns"].update(campaigns)
            card["latest"] = max(card["latest"] or row.captured_at, row.captured_at)
            card["image"] = card["image"] or previews.get(row.pk, "")
            card["url"] = reverse("publishers:list") + "?" + urlencode({"game": name})
    cards = []
    for name, card in groups.items():
        cards.append({
            "name": name,
            "captures": len(card["ids"]),
            "campaigns": len(card["campaigns"]),
            **{key: card[key] for key in ("image", "url", "latest")},
        })

    for name, model, route in (
        ("Rust", FacepunchSnapshot, "facepunch:list"),
        ("Overwatch", OverwatchSnapshot, "overwatch:list"),
    ):
        count = model.objects.count()
        if count:
            cards.append({
                "name": name,
                "captures": count,
                "url": reverse(route),
                "dedicated": True,
            })
    return sorted(cards, key=lambda card: card["name"].casefold())


def game_snapshot_ids(name: str) -> QuerySet[Snapshot, dict[str, int]]:
    """Return the archived sources represented by a dashboard card."""
    sites = [code for code, game in SOURCE_GAMES.items() if game == name]
    sites += [code for code, label in Publisher.choices if label == name]
    return Snapshot.objects.filter(
        Q(publisher__in=sites)
        | Q(twitch_campaigns__game__name=name)
        | Q(kick_campaigns__category__name=name)
        | Q(chzzk_campaigns__category_value=name),
    ).values("pk")
