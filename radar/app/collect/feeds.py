"""RSS/Atom 수집. ETag / Last-Modified 조건부 요청으로 바뀐 게 없으면 304."""

import calendar
from datetime import datetime, timezone
from typing import Any

import feedparser

from ..models import RawItem
from ..normalize import html_fragment_to_text
from . import CollectError


def _entry_time(entry: Any) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            return datetime.fromtimestamp(calendar.timegm(t), tz=timezone.utc)
    return None


def collect_rss(source: dict, state: dict, since: datetime,
                user_agent: str) -> tuple[list[RawItem], dict[str, Any]]:
    d = feedparser.parse(
        source["url"],
        etag=state.get("etag"),
        modified=state.get("modified"),
        agent=user_agent,
    )
    status = getattr(d, "status", None)
    new_state = {"etag": d.get("etag") or state.get("etag"),
                 "modified": d.get("modified") or state.get("modified")}

    if status == 304:
        return [], new_state
    if status and status >= 400:
        raise CollectError(f"HTTP {status}")
    if d.bozo and not d.entries:
        raise CollectError(f"feed parse error: {d.bozo_exception!r}")

    items: list[RawItem] = []
    for e in d.entries:
        published = _entry_time(e)
        if published and published < since:
            continue
        link = e.get("link")
        if not link:
            continue
        if e.get("content"):
            body = e["content"][0].get("value", "")
        else:
            body = e.get("summary", "")
        items.append(RawItem(
            source_id=source["id"],
            kind="article",
            url=link,
            title=(e.get("title") or "").strip() or link,
            content=html_fragment_to_text(body),
            published_at=published,
        ))
    return items, new_state
