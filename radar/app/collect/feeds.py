"""RSS/Atom 수집. ETag / Last-Modified 조건부 요청으로 바뀐 게 없으면 304.

v1.2: 네트워크는 app.http.safe_get (허용 도메인·공개 IP·크기 제한·리다이렉트 검사),
feedparser 는 파싱만 한다.
"""

import calendar
from datetime import datetime, timezone
from typing import Any

import feedparser

from ..http import FetchError, safe_get
from ..models import RawItem
from ..netsafe import allowed_domains_for
from ..normalize import html_fragment_to_text
from . import CollectError


def _entry_time(entry: Any) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            return datetime.fromtimestamp(calendar.timegm(t), tz=timezone.utc)
    return None


def collect_rss(source: dict, state: dict, since: datetime, user_agent: str,
                resolve_dns: bool = True, transport=None) -> tuple[list[RawItem], dict[str, Any]]:
    headers = {}
    if state.get("etag"):
        headers["If-None-Match"] = state["etag"]
    if state.get("modified"):
        headers["If-Modified-Since"] = state["modified"]
    try:
        r = safe_get(source["url"], allowed_domains=allowed_domains_for(source),
                     user_agent=user_agent, headers=headers, resolve_dns=resolve_dns,
                     transport=transport)
    except FetchError as e:
        raise CollectError(str(e)) from e

    new_state = {"etag": r.headers.get("etag") or state.get("etag"),
                 "modified": r.headers.get("last-modified") or state.get("modified")}
    if r.status == 304:
        return [], new_state
    if r.status >= 400:
        raise CollectError(f"HTTP {r.status}")

    d = feedparser.parse(r.body)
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
        body = e["content"][0].get("value", "") if e.get("content") else e.get("summary", "")
        items.append(RawItem(
            source_id=source["id"], kind="article", url=link,
            title=(e.get("title") or "").strip() or link,
            content=html_fragment_to_text(body), published_at=published,
        ))
    return items, new_state
