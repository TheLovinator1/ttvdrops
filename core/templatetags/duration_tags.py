"""Template helpers for formatting durations."""

from django import template

register = template.Library()


@register.filter
def watch_time(value: int | None) -> str:
    """Format a number of minutes as a readable watch duration.

    Hours are used once the duration reaches an hour.

    Args:
        value: Number of minutes watched.

    Returns:
        Text such as ``45 minutes`` or ``250 hours``.
    """
    if not value:
        return ""
    minutes = int(value)
    if minutes < 60:
        return f"{minutes} minute{'' if minutes == 1 else 's'}"

    hours, remaining_minutes = divmod(minutes, 60)
    hours_text = f"{hours} hour{'' if hours == 1 else 's'}"
    if remaining_minutes == 0:
        return hours_text
    return (
        f"{hours_text} "
        f"{remaining_minutes} minute{'' if remaining_minutes == 1 else 's'}"
    )
