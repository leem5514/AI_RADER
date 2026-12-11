"""
v1.2: RSS·API 수집의 공통 HTTP 경로.
Scrapy 를 거치지 않는 요청에도 같은 규칙을 적용한다.
- 매 홉(리다이렉트 포함)마다 check_url: http/https, 허용 도메인, 공개 IP
- 응답 크기 상한 (스트리밍하며 초과 시 중단)
- 조건부 요청 헤더(ETag/Last-Modified) 지원
"""

from dataclasses import dataclass
from urllib.parse import urljoin

import httpx

from .netsafe import UnsafeUrl, check_url

MAX_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5


class FetchError(Exception):
    pass


@dataclass
class Fetched:
    status: int
    body: bytes
    headers: dict[str, str]
    final_url: str


def safe_get(url: str, *, allowed_domains: list[str], user_agent: str,
             params: dict | None = None, headers: dict | None = None,
             resolve_dns: bool = True, max_bytes: int = MAX_BYTES, timeout: float = 30,
             transport: httpx.BaseTransport | None = None) -> Fetched:
    hdrs = {"User-Agent": user_agent, **(headers or {})}
    with httpx.Client(follow_redirects=False, timeout=timeout, transport=transport) as client:
        current, cur_params = url, params
        for _ in range(MAX_REDIRECTS + 1):
            try:
                check_url(current, allowed_domains, resolve_dns=resolve_dns)
            except UnsafeUrl as e:
                raise FetchError(f"unsafe url: {e}") from e
            try:
                with client.stream("GET", current, params=cur_params, headers=hdrs) as r:
                    # is_redirect 는 304(Not Modified) 등 3xx 전부 True → Location 있는 진짜 리다이렉트만 따라감
                    if r.has_redirect_location:
                        current = urljoin(str(r.url), r.headers.get("location", ""))
                        cur_params = None
                        continue
                    chunks, size = [], 0
                    for chunk in r.iter_bytes():
                        size += len(chunk)
                        if size > max_bytes:
                            raise FetchError(f"response larger than {max_bytes} bytes")
                        chunks.append(chunk)
                    return Fetched(r.status_code, b"".join(chunks),
                                   {k.lower(): v for k, v in r.headers.items()}, str(r.url))
            except httpx.HTTPError as e:
                raise FetchError(repr(e)) from e
    raise FetchError("too many redirects")
