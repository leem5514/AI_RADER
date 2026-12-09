"""
크롤링 대상 URL 안전 검사 (v1.1, SSRF 완화).
- http/https 만
- 소스별 허용 도메인 (기본: 소스 URL 의 호스트)
- DNS 해석 결과가 사설·루프백·링크로컬·예약 대역이면 차단
파이프라인(요청 만들기 전)과 Scrapy 미들웨어(리다이렉트 포함 매 요청)가 같이 쓴다.

남는 위험: DNS 해석과 실제 연결 사이에 응답이 바뀌는 DNS rebinding 은 완전히 막지 못한다.
개인 PC 운영 범위에서는 감수하고, v2 에서 크롤러 컨테이너 분리로 피해 범위를 줄인다.
"""

import ipaddress
import socket
from urllib.parse import urlsplit

ALLOWED_SCHEMES = {"http", "https"}


class UnsafeUrl(Exception):
    pass


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().rstrip(".")


def domain_allowed(host: str, allowed: list[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in allowed)


def ip_is_public(ip: str) -> bool:
    """
    v1.2: is_global 기준 (CGNAT 100.64.0.0/10 같은 공유 대역도 비공개로 봄).
    IPv4-mapped IPv6(::ffff:127.0.0.1)는 안쪽 IPv4 로 풀어서 판단.
    """
    addr = ipaddress.ip_address(ip.split("%")[0])
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


def resolve(host: str) -> list[str]:
    try:
        return sorted({info[4][0] for info in socket.getaddrinfo(host, None)})
    except socket.gaierror as e:
        raise UnsafeUrl(f"DNS resolution failed for {host}") from e


def check_url(url: str, allowed_domains: list[str] | None = None, resolve_dns: bool = True) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ALLOWED_SCHEMES:
        raise UnsafeUrl(f"scheme not allowed: {parts.scheme!r}")
    host = host_of(url)
    if not host or host == "localhost" or host.endswith(".localhost") or host.endswith(".internal"):
        raise UnsafeUrl(f"host not allowed: {host!r}")
    if allowed_domains is not None and not domain_allowed(host, allowed_domains):
        raise UnsafeUrl(f"host {host} not in allowed domains {allowed_domains}")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not ip_is_public(host):
            raise UnsafeUrl(f"non-public IP: {host}")
        return
    if resolve_dns:
        for ip in resolve(host):
            if not ip_is_public(ip):
                raise UnsafeUrl(f"{host} resolves to non-public IP {ip}")


def allowed_domains_for(source: dict) -> list[str]:
    return [d.lower() for d in source.get("allowed_domains") or [host_of(source["url"])]]
