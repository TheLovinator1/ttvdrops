"""Resolve only known public campaign routes to stable article identities."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs
from urllib.parse import urlsplit

from django.db.models import TextChoices


class Publisher(TextChoices):
    """Sources supported by the publisher archive."""

    WARSHIPS = "warships", "World of Warships"
    NAVER = "naver-game", "Naver Game"
    CHZZK = "chzzk", "Chzzk community"
    NPAY = "npay", "Npay LCK"
    GOALS = "goals", "GOALS"
    STANDOFF = "standoff2", "Standoff 2"
    LAST_FLAG = "lastflag", "Last Flag"
    SPELLCASTERS = "spellcasters", "Spellcasters Chronicles"
    ENSHROUDED = "enshrouded", "Enshrouded"
    DREAMLIGHT = "dreamlight", "Disney Dreamlight Valley"
    UFL = "ufl", "UFL"
    DARK = "darkanddarker", "Dark and Darker"
    GW2 = "guildwars2", "Guild Wars 2"
    NARAKA = "naraka", "NARAKA: BLADEPOINT"
    BLIZZARD = "blizzard", "Blizzard News"
    MODERN_ARMOR = "modernarmor", "World of Tanks Modern Armor"
    UBISOFT = "ubisoft", "Ubisoft"


def publisher_choices() -> list[tuple[str, str]]:
    """Return labels without a schema migration for each new reader."""
    return Publisher.choices


# The Chzzk comment API excludes crawlers. Npay returned 403 to anonymous
# requests. Both can still import saved copies of public responses.
LIVE_PUBLISHERS = tuple(
    site for site in Publisher if site not in {Publisher.CHZZK, Publisher.NPAY}
)


# The guide URLs are fixed. A homepage, account page, or arbitrary path on
# the same site must never turn into an archive request.
GUIDES = {
    "playgoals.com/twitch-drops": (Publisher.GOALS, "en"),
    "install.standoff2.com/ru/twitch-drops": (Publisher.STANDOFF, "ru"),
    "lastflag.com/news/twitch-drops": (Publisher.LAST_FLAG, "en"),
    "www.spellcasterschronicles.com/twitch-drops": (Publisher.SPELLCASTERS, "en-US"),
    "enshrouded.com/twitch-drops": (Publisher.ENSHROUDED, "en-US"),
    "disneydreamlightvalley.com/twitch-drops": (Publisher.DREAMLIGHT, "en"),
    "www.guildwars2.com/en/twitch-drops": (Publisher.GW2, "en"),
}
SITES = {
    Publisher.WARSHIPS: ("worldofwarships.eu", "worldofwarships.com"),
    Publisher.NAVER: ("game.naver.com", "m.game.naver.com"),
    Publisher.CHZZK: ("chzzk.naver.com", "m.chzzk.naver.com"),
    Publisher.NPAY: ("campaign2.naver.com",),
    Publisher.UFL: ("portal.uflgame.com", "uflgame.com"),
    Publisher.DARK: ("darkanddarker.com",),
    Publisher.NARAKA: ("www.narakathegame.com",),
    Publisher.BLIZZARD: ("news.blizzard.com",),
    Publisher.MODERN_ARMOR: ("modernarmor.worldoftanks.com",),
    Publisher.UBISOFT: ("www.ubisoft.com",),
    **{publisher: (route.split("/")[0],) for route, (publisher, _) in GUIDES.items()},
    Publisher.ENSHROUDED: ("enshrouded.com", "twitch.enshrouded.com"),
}
ENDPOINT_HOSTS = frozenset(host for hosts in SITES.values() for host in hosts) | {
    "comm-api.game.naver.com",
    "apis.naver.com",
    "campaign2-api.naver.com",
}
MEDIA_HOSTS = {
    Publisher.WARSHIPS: frozenset({
        "wows-wowsp-global.gcdn.co",
        "wowsp-wows-eu.wgcdn.co",
        "wowsp-wows-na.wgcdn.co",
        "worldofwarships.com",
        "worldofwarships.eu",
    }),
    Publisher.NAVER: frozenset({"nng-phinf.pstatic.net"}),
    Publisher.CHZZK: frozenset({"nng-phinf.pstatic.net"}),
    Publisher.NPAY: frozenset({"campaign-cdn.pstatic.net"}),
    Publisher.GOALS: frozenset({"cdn.playgoals.com", "cdn.playgoals.net"}),
    Publisher.STANDOFF: frozenset({"web-static.cdn.boltgaming.io"}),
    Publisher.LAST_FLAG: frozenset({"a.storyblok.com"}),
    Publisher.SPELLCASTERS: frozenset({"d3tyjtqxpxwenc.cloudfront.net"}),
    Publisher.ENSHROUDED: frozenset({"enshrouded.com"}),
    Publisher.DREAMLIGHT: frozenset({"ddv.assets.gameloft.com"}),
    Publisher.UFL: frozenset(),
    Publisher.DARK: frozenset(),
    Publisher.GW2: frozenset({"d169gnos68toqd.cloudfront.net"}),
    Publisher.NARAKA: frozenset({"nie.res.netease.com", "www.narakathegame.com"}),
    Publisher.BLIZZARD: frozenset({
        "bnetcmsus-a.akamaihd.net",
        "bnetcmskr-a.akamaihd.net",
        "bnetcmseu-a.akamaihd.net",
        "bnetcms.blob.core.windows.net",
        "assets.blz-contentstack.com",
        "images.blz-contentstack.com",
    }),
    Publisher.MODERN_ARMOR: frozenset({"wxpcdn-cbprodretail.gcdn.co"}),
    Publisher.UBISOFT: frozenset({
        "staticctf.ubisoft.com",
        "ubistatic19-a.akamaihd.net",
    }),
}


@dataclass(frozen=True)
class Source:
    """A public page, its data endpoint and optional second document."""

    publisher: Publisher
    url: str
    locale: str
    article_id: str
    endpoint: str
    body_url: str = ""

    @property
    def key(self) -> str:
        """Keep regional editions distinct, collapsing mobile and desktop URLs."""
        return self.endpoint

    @property
    def aliases(self) -> list[str]:
        """Retain both public routes for Naver posts, independent of discovery order."""
        if self.publisher in {Publisher.NAVER, Publisher.CHZZK}:
            return [self.url, self.url.replace("https://", "https://m.", 1)]
        if self.publisher == Publisher.ENSHROUDED:
            return [
                self.url,
                "https://twitch.enshrouded.com/",
                "https://enshrouded.com/en-US/twitch-drops",
            ]
        return [self.url]


def dark_index(page: int = 1) -> Source:
    """Return one page of the public Dark and Darker campaign index."""
    url = "https://darkanddarker.com/twitch-drops"
    return Source(
        Publisher.DARK,
        url,
        "en",
        "campaigns",
        f"{url}/campaigns?page={page}&pageSize=8&status=ALL",
    )


def _article(host: str, path: str, query: str) -> Source | None:
    page = f"https://{host}{path}"
    if host == "www.narakathegame.com" and (
        match := re.fullmatch(
            r"/news/(?:official|guide)/\d{8}/(\d{1,10}_\d{1,12})\.html",
            path,
        )
    ):
        return Source(Publisher.NARAKA, page, "en", match[1], page)
    if host == "news.blizzard.com" and (
        match := re.fullmatch(
            r"/(?:([a-z]{2}-[a-z]{2})/)?(?:article|diablo4|world-of-warcraft|warcraftrumble)/"
            r"(\d{6,12})(?:/[^/]+)?",
            path,
        )
    ):
        locale = match[1] or "en-us"
        endpoint = f"https://{host}/{locale}/article/{match[2]}"
        return Source(Publisher.BLIZZARD, page, locale, match[2], endpoint)
    if host == "modernarmor.worldoftanks.com" and path in {
        "/en/cms/notes/twitch-drops",
        "/en/cms/news/special-stream-tankfest-2024",
    }:
        return Source(
            Publisher.MODERN_ARMOR,
            page + "/",
            "en",
            path.rsplit("/", maxsplit=1)[-1],
            page + "/",
        )
    if host == "www.ubisoft.com" and (
        match := re.fullmatch(
            r"/([a-z]{2}-[a-z]{2})/game/[a-z0-9-]+/news-updates/([a-zA-Z0-9]{10,40})(?:/[a-z0-9-]+)?",
            path,
        )
    ):
        return Source(Publisher.UBISOFT, page, match[1], match[2], page)
    steam = {
        "store.steampowered.com": r"/news/app/(\d{1,10})/view/(\d{10,22})",
        "steamcommunity.com": r"/games/(\d{1,10})/announcements/detail/(\d{10,22})",
    }
    if host in steam and (match := re.fullmatch(steam[host], path)):
        lang = parse_qs(query).get("l", ["english"])[0]
        if lang not in {"english", "french", "koreana"}:
            return None
        if lang != "english":
            page += f"?l={lang}"
        locale = {"english": "en", "french": "fr", "koreana": "ko"}[lang]
        return None
    return None


def resolve(url: str) -> Source | None:
    """Recognize documented page paths, dropping tracking queries and fragments.

    Returns:
        The recognized public source, or None for an unsupported route.
    """
    if not url or len(url) > 2048:
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    host = parts.hostname
    if (
        not host
        or parts.scheme not in {"https", "http"}
        or parts.netloc.lower() != host
    ):
        return None
    path = parts.path.rstrip("/")
    route = host + path
    if route in {
        "playgoals.com/en/twitch-drops",
        "www.spellcasterschronicles.com/en-US/twitch-drops",
    }:
        route = f"{host}/twitch-drops"
    if route in {"twitch.enshrouded.com", "enshrouded.com/en-US/twitch-drops"}:
        route = "enshrouded.com/twitch-drops"
    if route in GUIDES:
        publisher, locale = GUIDES[route]
        page = f"https://{route}" + ("/" if publisher == Publisher.GW2 else "")
        return Source(publisher, page, locale, "twitch-drops", page)
    if route in {
        "portal.uflgame.com/twitch/drops",
        "uflgame.com/content/twitch-drops.json",
    }:
        return Source(
            Publisher.UFL,
            "https://portal.uflgame.com/twitch/drops",
            "en",
            "twitch-drops",
            "https://uflgame.com/content/twitch-drops.json",
        )
    if host == "darkanddarker.com" and (
        match := re.fullmatch(
            r"/twitch-drops(?:/([a-zA-Z0-9_-]{1,120}))?",
            path,
        )
    ):
        slug = match[1]
        if not slug:
            return dark_index()
        if slug == "campaigns":
            return None
        return Source(
            Publisher.DARK,
            f"https://{host}{path}",
            "en",
            slug,
            f"https://darkanddarker.com/twitch-drops/campaigns/{slug}",
        )
    if host in SITES[Publisher.WARSHIPS] and (
        match := re.fullmatch(
            r"/(?:([a-z]{2}(?:-[a-z]{2})?)/)?news/[a-z0-9-]+/([a-z0-9-]{1,200})",
            path,
        )
    ):
        locale, slug = match[1] or "en", match[2]
        endpoint = f"https://{host}/papi/v1/news/{slug}/"
        params = f"?consumer=pc-browser&lang={locale}"
        return Source(
            Publisher.WARSHIPS,
            f"https://{host}{path}/",
            locale,
            slug,
            endpoint + params,
            endpoint + "content/" + params,
        )
    if host in SITES[Publisher.NAVER] and (
        match := re.fullmatch(
            r"/lounge/([\w-]{1,100})/board/detail/([0-9]{1,20})",
            path,
            re.ASCII,
        )
    ):
        return Source(
            Publisher.NAVER,
            f"https://game.naver.com{path}",
            "ko",
            match[2],
            f"https://comm-api.game.naver.com/nng_main/v1/community/lounge/{match[1]}/feed/{match[2]}",
        )
    if host in SITES[Publisher.CHZZK] and (
        match := re.fullmatch(
            r"/([a-f0-9]{32})/community/detail/([0-9]{1,20})",
            path,
        )
    ):
        return Source(
            Publisher.CHZZK,
            f"https://chzzk.naver.com{path}",
            "ko",
            match[2],
            f"https://apis.naver.com/nng_main/nng_comment_api/v1/type/CHANNEL_POST/id/{match[1]}/comments/{match[2]}",
        )
    if route == "campaign2.naver.com/npay/npaywallet_lckevent":
        return Source(
            Publisher.NPAY,
            f"https://{route}/",
            "ko",
            "npaywallet_lckevent",
            "https://campaign2-api.naver.com/npaywallet/lck",
        )
    return _article(host, path, parts.query)
