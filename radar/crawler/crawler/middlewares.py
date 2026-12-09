"""
매 요청(리다이렉트로 새로 생긴 요청 포함)마다 URL 안전 검사.
Playwright 페이지 안의 하위 요청은 abort_request 로 거른다.
"""

import ipaddress

from scrapy.exceptions import IgnoreRequest

from app.netsafe import UnsafeUrl, check_url, host_of, ip_is_public

BLOCKED_RESOURCE_TYPES = {"image", "media", "font"}


class SafeUrlMiddleware:
    def __init__(self, allow_private: bool = False):
        # 로컬 테스트 서버로 스파이더를 시험할 때만 -s SAFEURL_ALLOW_PRIVATE=1. 운영 경로에서는 쓰지 않음
        self.allow_private = allow_private

    @classmethod
    def from_crawler(cls, crawler):
        return cls(crawler.settings.getbool("SAFEURL_ALLOW_PRIVATE", False))

    def process_request(self, request, spider=None):
        if self.allow_private:
            return None
        req = request.meta.get("req") or {}
        allowed = req.get("allowed_domains")
        # 리다이렉트는 다른 도메인으로 갈 수 있으므로 공개 IP 검사만 하고,
        # 원래 요청은 소스 허용 도메인까지 검사한다.
        is_redirect = bool(request.meta.get("redirect_times"))
        try:
            check_url(request.url, None if is_redirect else allowed)
        except UnsafeUrl as e:
            raise IgnoreRequest(f"UnsafeUrl: {e}")
        return None


def abort_request(pw_request) -> bool:
    """Playwright 하위 요청: 무거운 리소스와 비공개 주소로의 요청을 중단."""
    if pw_request.resource_type in BLOCKED_RESOURCE_TYPES:
        return True
    url = pw_request.url
    if not url.startswith(("http://", "https://")):
        return not url.startswith(("data:", "blob:"))
    host = host_of(url)
    if host in ("localhost",) or host.endswith((".localhost", ".internal")):
        return True
    try:
        ipaddress.ip_address(host.strip("[]"))
        return not ip_is_public(host.strip("[]"))
    except ValueError:
        return False  # 호스트명은 DNS 검사를 하지 않음 (이벤트 루프 차단 방지). README 참고
