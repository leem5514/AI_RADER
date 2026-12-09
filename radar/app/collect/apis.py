"""공식 API 수집: Hugging Face Daily Papers, Hacker News(Algolia)."""

from datetime import datetime, timedelta, timezone

import httpx

from ..models import RawItem
from . import CollectError


def _get_json(url: str, user_agent: str, params: dict | None = None):
    try:
        r = httpx.get(url, params=params, headers={"User-Agent": user_agent},
                      timeout=30, follow_redirects=True)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPError as e:
        raise CollectError(repr(e)) from e


def _parse_time(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def collect_hf_papers(source: dict, since: datetime, user_agent: str,
                      top_n: int) -> list[RawItem]:
    """추천수(upvotes) 상위 N개만. arXiv 를 직접 긁지 않는 이유: 하루 수백 편."""
    data = _get_json(source["url"], user_agent)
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
               min_points: int) -> list[RawItem]:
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
    })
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
