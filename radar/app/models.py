import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TIER_RANK = {"T1": 1, "T2": 2, "T3": 3}
_TRACKING_PREFIXES = ("utm_", "mc_")
_TRACKING_KEYS = {"ref", "fbclid", "gclid", "source"}


def _is_tracking(key: str) -> bool:
    k = key.lower()
    return k.startswith(_TRACKING_PREFIXES) or k in _TRACKING_KEYS


@dataclass
class RawItem:
    """수집기가 내놓는 공통 형식"""

    source_id: str
    kind: str  # article | change
    url: str
    title: str
    content: str
    published_at: datetime | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def canonical_url(url: str) -> str:
    """추적 파라미터, fragment, 끝 슬래시 제거 → 같은 글은 같은 id"""
    parts = urlsplit(url.strip())
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking(k)
    ]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, urlencode(query), ""))


def make_id(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:16]
