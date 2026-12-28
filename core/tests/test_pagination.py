from core.pagination import build_canonical_url


def test_build_canonical_url_omits_first_page_param() -> None:
    """Page 1 canonicalizes to the clean URL without ?page=1."""
    assert build_canonical_url("/twitch/campaigns/", {"page": 1}) == (
        "/twitch/campaigns/"
    )


def test_build_canonical_url_appends_later_page() -> None:
    """Paginated pages self-canonicalize with their page number."""
    assert build_canonical_url("/twitch/campaigns/", {"page": 2}) == (
        "/twitch/campaigns/?page=2"
    )


def test_build_canonical_url_preserves_existing_query_params() -> None:
    """Filters stay in the canonical URL and page is appended with an ampersand."""
    assert (
        build_canonical_url(
            "/twitch/campaigns/?status=active&game=g1",
            {"page": 2},
        )
        == "/twitch/campaigns/?status=active&game=g1&page=2"
    )


def test_build_canonical_url_includes_only_non_default_pagination_params() -> None:
    """Multiple pagination controls only include params for pages after the first."""
    assert (
        build_canonical_url(
            "/twitch/games/123/",
            {"active_page": 2, "upcoming_page": 1, "benefits_page": 3},
        )
        == "/twitch/games/123/?active_page=2&benefits_page=3"
    )


def test_build_canonical_url_handles_absolute_urls() -> None:
    """Absolute base URLs are supported for views that already build one."""
    assert (
        build_canonical_url(
            "https://ttvdrops.org/?query=test",
            {"page": 2},
        )
        == "https://ttvdrops.org/?query=test&page=2"
    )
