from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import TypeVar

from django.core.paginator import EmptyPage
from django.core.paginator import Page
from django.core.paginator import PageNotAnInteger
from django.core.paginator import Paginator

if TYPE_CHECKING:
    from collections.abc import Sequence

    from django.http import HttpRequest

T = TypeVar("T")


@dataclass(frozen=True)
class PaginationContext[T]:
    """A paginated page plus query-string URLs for its neighbours."""

    page: Page[T]
    previous_url: str
    next_url: str


def paginate[T](
    request: HttpRequest,
    items: Sequence[T],
    *,
    param: str = "page",
    per_page: int = 25,
) -> PaginationContext[T]:
    """Paginate an in-memory sequence using a named query parameter.

    Args:
        request: The current HTTP request, used to preserve existing query params.
        items: The sequence to split into pages.
        param: Query parameter holding the requested page number.
        per_page: Maximum number of items to show on one page.

    Returns:
        A :class:`PaginationContext` with the requested page and navigation URLs.
    """
    paginator: Paginator[T] = Paginator(items, per_page)
    page_number: str = request.GET.get(param) or "1"
    try:
        page: Page[T] = paginator.page(page_number)
    except PageNotAnInteger:
        page = paginator.page(1)
    except EmptyPage:
        page = paginator.page(paginator.num_pages)

    base_query = request.GET.copy()
    base_query.pop(param, None)

    def _url_for(number: int) -> str:
        query = base_query.copy()
        query[param] = str(number)
        return f"?{query.urlencode()}"

    return PaginationContext(
        page=page,
        previous_url=(
            _url_for(page.previous_page_number()) if page.has_previous() else ""
        ),
        next_url=_url_for(page.next_page_number()) if page.has_next() else "",
    )
