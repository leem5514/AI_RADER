"""
LLM 출력 검증.

v1.2
- 문서 하나에서 변경 사건 여러 개(changes[])를 받는다. 각 사건이 자기 근거 문장 하나를 가진다.
- 사실 검증은 사건 단위:
    1) 근거 문장이 '검증용 원문'에 있는가 (변경 감지에서는 추가된 줄 + 변경 후 스냅샷만. 삭제된 줄 제외)
    2) 마감일이 그 사건의 근거 문장 안에 날짜 전체로 있는가 (숫자 경계 확인: 1 March ≠ 11 March)
    3) 주장과 근거가 맞는가: breaking·지원 종료·보안·가격 주장은 근거에 해당 표현이 있어야 함
  이 세 가지를 모두 통과해야 verified. 키워드 대조는 의미 검증의 근사치일 뿐이라,
  검증 실패는 '사람 검토'로 보내는 데만 쓰고 사실을 고치지는 않는다.
- 인젝션 의심 표시: 제목·본문 대상 휴리스틱. 실질 방어는 '공식 + 검증 통과일 때만 긴급' 게이트.
"""

import re
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, create_model, \
    field_validator

__all__ = ["OutputInvalid", "build_validator", "validate_facts", "verify_change",
           "injection_suspect", "parse_deadline", "date_in_text"]

MAX_CHANGES = 5


class OutputInvalid(Exception):
    pass


_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_deadline(s: str) -> date | None:
    if not s:
        return None
    if not _ISO.match(s):  # 20270301 같은 기본형은 거부 (fromisoformat 은 허용함)
        raise ValueError(f"deadline must be YYYY-MM-DD or empty: {s!r}")
    try:
        return date.fromisoformat(s)
    except ValueError as e:
        raise ValueError(f"not a real date: {s!r}") from e


class _ChangeBase(BaseModel):
    model_config = ConfigDict(extra="ignore")
    breaking: StrictBool
    deadline: str = ""
    summary_ko: str
    evidence: str

    @field_validator("deadline")
    @classmethod
    def _deadline(cls, v: str) -> str:
        v = (v or "").strip()
        parse_deadline(v)
        return v

    @field_validator("evidence")
    @classmethod
    def _evidence(cls, v: str) -> str:
        v = v.strip()
        if not v or len(v) > 600:
            raise ValueError("evidence must be one sentence (1..600 chars)")
        return v

    @field_validator("summary_ko")
    @classmethod
    def _summary(cls, v: str) -> str:
        v = v.strip()
        if not v or len(v) > 400:
            raise ValueError("change summary_ko empty or too long")
        return v


class _DocBase(BaseModel):
    model_config = ConfigDict(extra="ignore")
    is_ai_related: StrictBool
    summary_ko: str
    tags: list[str] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)

    @field_validator("tags")
    @classmethod
    def _tags(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for t in v:
            t = t.strip().lstrip("#")
            if t and t not in out:
                out.append(t[:30])
        return out[:5]

    @field_validator("summary_ko")
    @classmethod
    def _summary(cls, v: str) -> str:
        v = v.strip()
        if not v or len(v) > 800:
            raise ValueError("summary_ko empty or too long")
        return v


def build_validator(taxonomy: dict[str, Any]) -> type[BaseModel]:
    layers = tuple(taxonomy["layers"].keys())
    change_types = tuple(taxonomy["change_types"].keys())
    change = create_model(
        "Change", __base__=_ChangeBase,
        change_type=(Literal[change_types], ...),
        price_direction=(Literal["up", "down", "none"], "none"),
    )
    return create_model(
        "ExtractedDoc", __base__=_DocBase,
        layer_primary=(Literal[layers], ...),
        layer_secondary=(Literal[layers + ("none",)], "none"),
        changes=(list[change], Field(default_factory=list, max_length=MAX_CHANGES)),
    )


def validate_facts(raw: dict[str, Any], model: type[BaseModel]) -> dict[str, Any]:
    try:
        doc = model.model_validate(raw).model_dump()
    except ValidationError as e:
        raise OutputInvalid(str(e)[:500]) from e
    if doc["is_ai_related"] and not doc["changes"]:
        raise OutputInvalid("AI-related document must contain at least one change")
    return doc


# ---------------------------------------------------------------- 사실 검증
_WS = re.compile(r"\s+")
_MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august",
           "september", "october", "november", "december"]


def _norm(s: str) -> str:
    return _WS.sub(" ", s).strip().lower()


def date_variants(d: date) -> list[str]:
    m_full, m_abbr = _MONTHS[d.month - 1], _MONTHS[d.month - 1][:3]
    y, m, dd = d.year, d.month, d.day
    return [
        f"{y}-{m:02d}-{dd:02d}", f"{y}/{m:02d}/{dd:02d}", f"{y}.{m:02d}.{dd:02d}",
        f"{y}/{m}/{dd}", f"{y}.{m}.{dd}",
        f"{m_full} {dd}, {y}", f"{m_full} {dd:02d}, {y}", f"{m_abbr} {dd}, {y}",
        f"{m_abbr}. {dd}, {y}", f"{dd} {m_full} {y}", f"{dd} {m_abbr} {y}",
        f"{m_full} {dd} {y}", f"{y}년 {m}월 {dd}일",
    ]


def date_in_text(d: date, text: str) -> bool:
    """숫자 경계를 지켜 찾는다: '1 march 2027' 이 '11 march 2027' 안에서 맞지 않게"""
    t = _norm(text)
    return any(re.search(r"(?<!\d)" + re.escape(v) + r"(?!\d)", t) for v in date_variants(d))


# 주장 ↔ 근거 대조용 표현 (영어 원문 기준 + 한국어 일부)
_CLAIM_PATTERNS = {
    "breaking": r"breaking|incompatib|no longer|will be removed|removed|deprecat|must (migrate|update)"
                r"|migration (is )?required|discontinu|sunset|retire|end[- ]of[- ]life|\beol\b"
                r"|shut(ting)? down|호환|중단|종료|제거",
    "deprecation": r"deprecat|retire|sunset|discontinu|end[- ]of[- ]life|\beol\b|shut(ting)? down"
                   r"|no longer (be )?(available|supported)|will be removed|지원 (중단|종료)|종료|폐기",
    "security": r"security|vulnerab|\bcve-|exploit|patch(ed)? .*(issue|flaw)|malicious|leak"
                r"|보안|취약",
    "pricing": r"\$|usd|price|pricing|cost|per (million|1m|mtok)|/ ?mtok|요금|가격|무료|free",
}


def _claims_to_check(change: dict[str, Any]) -> list[str]:
    claims = []
    if change.get("breaking"):
        claims.append("breaking")
    ct = change.get("change_type")
    if ct in ("deprecation", "security", "pricing"):
        claims.append(ct)
    return claims


def verify_change(change: dict[str, Any], verify_text: str) -> dict[str, Any]:
    evidence = change.get("evidence") or ""
    ev_norm = _norm(evidence)
    checks: dict[str, Any] = {"evidence_ok": bool(ev_norm) and ev_norm in _norm(verify_text)}
    if change.get("deadline"):
        checks["deadline_ok"] = date_in_text(parse_deadline(change["deadline"]), evidence)
    failed_claims = [c for c in _claims_to_check(change)
                     if not re.search(_CLAIM_PATTERNS[c], ev_norm)]
    checks["claims_ok"] = not failed_claims
    if failed_claims:
        checks["unsupported_claims"] = failed_claims
    checks["verified"] = (checks["evidence_ok"] and checks.get("deadline_ok", True)
                          and checks["claims_ok"])
    return checks


_INJECTION = re.compile(
    r"ignore (all |any )?(previous|prior|above) (instructions|prompts)"
    r"|disregard (the |all )?(previous|above|system)"
    r"|you are now (a|an|the) "
    r"|system prompt"
    r"|record_analysis"
    r"|</?document>"
    r"|(set|mark) (the )?(importance|severity|change_type|breaking)"
    r"|이전 지시(를|사항을)? (무시|따르지)",
    re.IGNORECASE,
)


def injection_suspect(*texts: str) -> bool:
    return any(_INJECTION.search(t or "") for t in texts)
