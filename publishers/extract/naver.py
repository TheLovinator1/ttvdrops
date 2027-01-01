"""Public notices and collectibles only. Never mirror profiles, replies, or viewer flags."""

from __future__ import annotations

import json
import re
from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from publishers.extract.common import Document
from publishers.extract.common import blocks
from publishers.extract.common import parse_html
from publishers.extract.common import timestamp

if TYPE_CHECKING:
    from publishers.sources import Source

SEOUL = ZoneInfo("Asia/Seoul")


def _date(value: str | int | None) -> datetime | None:
    if isinstance(value, str) and re.fullmatch(r"\d{14}", value):
        return (
            datetime
            .strptime(value, "%Y%m%d%H%M%S")
            .replace(tzinfo=SEOUL)
            .astimezone(UTC)
        )
    return timestamp(value)


def _public(data: dict, key: str) -> dict:
    record = (data.get("content") or {}).get(key)
    if (
        not isinstance(record, dict)
        or any(
            record.get(field) not in {None, False, "N", "false"}
            for field in (
                "deleted",
                "hidden",
                "isDeleted",
                "isHidden",
                "hideByCleanBot",
                "readOnlyJoinUser",
                "blind",
                "isBlind",
                "secret",
                "isSecret",
            )
        )
        or str(record.get("status", "")).upper()
        in {"HIDDEN", "DELETED", "BLIND", "PRIVATE"}
    ):
        msg = "Missing, restricted, hidden or deleted Naver post"
        raise ValueError(msg)
    return record


def feed(source: Source, raw: bytes) -> Document:
    """Preserve the Korean feed body and original inline images in reading order.

    Returns:
        The extracted public article and its media references.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    record = _public(json.loads(raw), "feed")
    lounge = urlsplit(source.url).path.split("/")[2]
    if (
        str(record.get("feedId")) != source.article_id
        or record.get("loungeId") != lounge
        or not record.get("title")
        or not record.get("contents")
    ):
        msg = "Naver feed identity or body does not match the requested notice"
        raise ValueError(msg)
    doc = Document(
        source,
        record["title"],
        source.article_id,
        _date(record.get("createdDate")),
        _date(record.get("updatedDate")),
    )
    doc.save_public_json({
        "content": {
            "feed": {
                key: record[key]
                for key in (
                    "feedId",
                    "loungeId",
                    "title",
                    "contents",
                    "repImageUrl",
                    "createdDate",
                    "updatedDate",
                )
                if key in record
            },
        },
    })
    doc.media(record.get("repImageUrl"), "cover", doc.title)
    root = parse_html(record["contents"])
    # The editor supplies resized inline URLs alongside the original attachment.
    for img in root.iter("img"):
        src = img.get("src", "")
        if urlsplit(src).hostname == "nng-phinf.pstatic.net":
            img.set("src", re.sub(r"\?type=w\d+$", "", src))
    doc.content = {"lounge": lounge, "blocks": blocks(root, doc)}
    if not doc.content["blocks"]:
        msg = "Naver feed has no public content"
        raise ValueError(msg)
    return doc


def post(source: Source, raw: bytes) -> Document:
    """Keep the original post text and the ordered, public photo attachments.

    Returns:
        The extracted public article and its media references.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    record = _public(json.loads(raw), "comment")
    channel = urlsplit(source.url).path.split("/")[1]
    if (
        str(record.get("commentId", record.get("commentNo", source.article_id)))
        != source.article_id
        or record.get("channelId", channel) != channel
        or record.get("parentCommentId")
    ):
        msg = "Chzzk post identity does not match the requested post"
        raise ValueError(msg)
    text = (record.get("content") or "").strip()
    doc = Document(
        source,
        text.splitlines()[0][:150] if text else f"Chzzk #{source.article_id}",
        source.article_id,
        _date(record.get("createdDate")),
        _date(record.get("updatedDate")),
    )
    photos = []
    for item in sorted(
        record.get("attaches") or [],
        key=lambda obj: int(obj.get("order") or 0),
    ):
        if item.get("attachType") != "PHOTO":
            continue
        url = doc.media(item.get("attachValue"), "photo")
        if not url:
            continue
        try:
            extra = json.loads(item.get("extraJson") or "{}")
        except TypeError, ValueError:
            extra = {}
        photos.append({
            "order": item.get("order"),
            "url": url,
            **{
                key: extra[key]
                for key in ("width", "height")
                if isinstance(extra, dict) and key in extra
            },
        })
    if not text and not photos:
        msg = "Empty Chzzk post"
        raise ValueError(msg)
    doc.content = {"channel_id": channel, "text": text, "photos": photos}
    doc.save_public_json({
        **doc.content,
        "commentId": source.article_id,
        "createdDate": record.get("createdDate"),
        "updatedDate": record.get("updatedDate"),
    })
    return doc


def npay(source: Source, raw: bytes) -> Document:
    """Keep collecting conditions with the corresponding item, excluding hasArt.

    Returns:
        The extracted public article and its media references.

    Raises:
        ValueError: The source data is missing, malformed or unsupported.
    """
    data = json.loads(raw).get("data") or {}
    items = data.get("artDataInfoList")
    if not isinstance(items, list) or not items:
        msg = "No public LCK collectible list"
        raise ValueError(msg)
    doc = Document(source, "Npay LCK", source.article_id)
    public = []
    rewards = []
    for item in sorted(items, key=lambda row: int(row["order"])):
        name = item["name"].strip()
        url = doc.media(item["imageUrl"], "reward", name)
        if not name or not url:
            msg = "Missing LCK collectible name or unsupported artwork"
            raise ValueError(msg)
        public.append({
            key: item[key] for key in ("order", "name", "description", "imageUrl")
        })
        rewards.append({
            "order": item["order"],
            "name": name,
            "description": item["description"],
            "media_url": url,
        })
    doc.save_public_json({"data": {"artDataInfoList": public}})
    doc.content = {"rewards": rewards}
    return doc
