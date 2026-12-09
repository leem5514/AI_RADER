"""공식 API 수집: Hugging Face Daily Papers, Hacker News(Algolia).

v1.2: app.http.safe_get 경유 (허용 도메인·공개 IP·크기 제한·리다이렉트 검사)
"""

import json
from datetime import datetime, timedelta, timezone

from ..http import FetchError, safe_get
from ..models import RawItem
from ..netsafe import host_of
from . import CollectError


def _get_json(url: str, user_agent: str, params: dict | None = None, resolve_dns: bool = True):
    try:
        r = safe_get(url, allowed_domains=[host_of(url)], user_agent=user_agent, params=params,
                     resolve_dns=resolve_dns)
    except FetchError as e:
        raise CollectError(str(e)) from e
    if r.status >= 400:
        raise CollectError(f"HTTP {r.status}")
    try:
        return json.loads(r.body)
    except ValueError as e:
        raise CollectError(f"invalid JSON: {e}") from e


def _parse_time(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def collect_hf_papers(source: dict, since: datetime, user_agent: str,
                      top_n: int, resolve_dns: bool = True) -> list[RawItem]:
    """추천수(upvotes) 상위 N개만. arXiv 를 직접 긁지 않는 이유: 하루 수백 편."""
    data = _get_json(source["url"], user_agent, resolve_dns=resolve_dns)
    if not isinstance(data, list):
        raise CollectError("unexpected response shape")

    rows = []
    for entry in data:
        paper = entry.get("paper", entry)
        pid = paper.get("id")
        if not pid:
            continue
        published = _parse_time(entry.get("publishedAt") or paper.get("publishedAt"))
        if published and published < since:
            continue
        rows.append((paper.get("upvotes", 0) or 0, RawItem(
            source_id=source["id"],
            kind="article",
            url=f"https://huggingface.co/papers/{pid}",
            title=(paper.get("title") or entry.get("title") or pid).strip(),
            content=(paper.get("summary") or "").strip(),
            published_at=published,
            extra={"upvotes": paper.get("upvotes", 0)},
        )))
    rows.sort(key=lambda r: r[0], reverse=True)
    return [item for _, item in rows[:top_n]]


def collect_hn(source: dict, since: datetime, user_agent: str,
               min_points: int, resolve_dns: bool = True) -> list[RawItem]:
    """
    올라온 직후엔 점수가 낮으므로 lookback_hours(기본 48h)만큼 넓게 보고,
    이미 저장된 글은 id 중복으로 걸러진다.
    """
    lookback = timedelta(hours=source.get("lookback_hours", 48))
    window_start = min(since, datetime.now(timezone.utc) - lookback)
    data = _get_json(source["url"], user_agent, params={
        "tags": "story",
        "numericFilters": f"created_at_i>{int(window_start.timestamp())},points>={min_points}",
        "hitsPerPage": 200,
    }, resolve_dns=resolve_dns)
    items = []
    for hit in data.get("hits", []):
        oid = hit.get("objectID")
        title = hit.get("title")
        if not oid or not title:
            continue
        discussion = f"https://news.ycombinator.com/item?id={oid}"
        url = hit.get("url") or discussion
        items.append(RawItem(
            source_id=source["id"],
            kind="article",
            url=url,
            title=title.strip(),
            content=f"{title}\n\nLink: {url}\nHN discussion: {discussion}",
            published_at=datetime.fromtimestamp(hit.get("created_at_i", 0), tz=timezone.utc),
            extra={"hn_points": hit.get("points", 0), "hn_id": oid},
        ))
    return items
