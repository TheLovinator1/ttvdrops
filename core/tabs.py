from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from django.http import HttpRequest


def get_selected_tab(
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
