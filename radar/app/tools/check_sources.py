"""
소스 사전 점검: robots.txt 허용 여부 + 접근 가능 여부.
  docker compose run --rm radar-api python -m app.tools.check_sources

결과에서 BLOCKED / ERROR 인 소스는 sources.yaml 에서 enabled: false 로 끄거나
RSS·공식 API 로 대체한다. 봇 차단을 우회하지 않는다.
"""

from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from ..config import get_settings, load_sources
from ..netsafe import UnsafeUrl, allowed_domains_for, check_url


def robots_allows(url: str, ua: str, client: httpx.Client) -> tuple[bool | None, str]:
    parts = urlsplit(url)
    robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
    try:
        r = client.get(robots_url)
    except httpx.HTTPError as e:
        return None, f"robots fetch error: {type(e).__name__}"
    if r.status_code == 404:
        return True, "no robots.txt"
    if r.status_code >= 400:
        return None, f"robots HTTP {r.status_code}"
    rp = RobotFileParser()
    rp.parse(r.text.splitlines())
    return rp.can_fetch(ua, url), "robots.txt"


def check_all(settings=None) -> list[tuple[str, str, str, str, str]]:
    """(판정, 소스 id, HTTP 상태, 비고, 힌트) 목록"""
    s = settings or get_settings()
    ua = s.user_agent
    rows = []
    with httpx.Client(headers={"User-Agent": ua}, timeout=20, follow_redirects=True) as client:
        for src in load_sources(s.config_dir):
            try:  # 안전 검사가 먼저: 비공개 주소면 robots.txt 조차 요청하지 않음
                check_url(src["url"], allowed_domains_for(src))
            except UnsafeUrl as e:
                verdict = "DNS_FAIL" if "DNS resolution failed" in str(e) else "UNSAFE"
                rows.append((verdict, src["id"], "-", "url check", str(e)[:60]))
                continue
            allowed, note = robots_allows(src["url"], ua, client)
            if allowed is False:  # robots.txt 가 막은 URL 에는 요청하지 않음
                rows.append(("BLOCKED(robots)", src["id"], "-", note, "enabled: false 로 끄기"))
                continue
            try:
                r = client.get(src["url"])
                status = str(r.status_code)
                hint = ""
                if r.status_code in (403, 429, 503) or "cf-chl" in r.text[:5000]:
                    hint = "봇 차단 의심 → 제외 검토"
                elif src["kind"] == "page_watch" and src.get("render") == "static" \
                        and len(r.text) < 2000:
                    hint = "본문이 짧음 → render: dynamic 검토"
            except httpx.HTTPError as e:
                status, hint = "ERROR", type(e).__name__
            verdict = "CHECK" if status == "ERROR" or not status.startswith("2") else "OK"
            rows.append((verdict, src["id"], status, note, hint))
    return rows


def main() -> None:
    rows = check_all()
    width = max(len(r[1]) for r in rows)
    for verdict, sid, status, note, hint in rows:
        print(f"{verdict:16} {sid:{width}}  HTTP {status:5}  {note:20} {hint}")


if __name__ == "__main__":
    main()
