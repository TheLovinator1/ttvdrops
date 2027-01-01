"""Decode public React server component records without executing scripts."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.types import JsonValue


def parse_next_stream(text: str) -> tuple[list[JsonValue], str]:
    """Return decoded records and the reassembled component stream."""
    rows: list[JsonValue] = []
    parts = []
    for match in re.finditer(
        r"self\.__next_f\.push\((\[.*?\])\)</script>",
        text,
        flags=re.DOTALL,
    ):
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if (
            isinstance(payload, list)
            and len(payload) > 1
            and isinstance(payload[1], str)
        ):
            parts.append(payload[1])
    stream = "".join(parts)
    for line in stream.splitlines():
        match = re.match(r"^[0-9a-f]+:(.*)$", line)
        if not match:
            continue
        value = match.group(1)
        if not value or not value.lstrip().startswith(("[", "{")):
            continue
        try:
            rows.append(json.loads(value))
        except json.JSONDecodeError:
            continue
    return rows, stream
