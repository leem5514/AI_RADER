"""
LLM 출력 검증 (v1.1).
- 스키마 검증: tool_use 스키마를 줘도 모델이 enum 밖 값이나 잘못된 날짜를 낼 수 있으므로
  받은 뒤 Pydantic 으로 다시 검사한다. 실패하면 그 항목만 재시도 대상으로 돌린다.
- 사실 검증: 근거 문장·마감일이 원문에 실제로 있는지.
- 인젝션 의심 표시: 휴리스틱일 뿐 방어책이 아니다. 진짜 방어는 '공식 출처 + 검증 통과'일 때만
  긴급 알림을 보내는 게이트(pipeline._alert_level)다.
"""

import re
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, create_model, \
    field_validator

__all__ = ["OutputInvalid", "build_validator", "validate_facts", "verify_facts",
           "injection_suspect", "parse_deadline"]


class OutputInvalid(Exception):
    pass


def parse_deadline(s: str) -> date | None:
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError as e:
        raise ValueError(f"deadline must be YYYY-MM-DD or empty: {s!r}") from e


class _Base(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tags: list[str] = Field(default_factory=list)
    breaking: StrictBool
    deadline: str = ""
    entities: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    summary_ko: str
    is_ai_related: StrictBool

    @field_validator("tags")
    @classmethod
    def _tags(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for t in v:
            t = t.strip().lstrip("#")
            if t and t not in out:
                out.append(t[:30])
        return out[:5]

    @field_validator("deadline")
    @classmethod
    def _deadline(cls, v: str) -> str:
        v = (v or "").strip()
        parse_deadline(v)
        return v

    @field_validator("evidence")
    @classmethod
    def _evidence(cls, v: list[str]) -> list[str]:
        if len(v) > 3:
            raise ValueError("evidence: at most 3")
        if any(len(e) > 600 for e in v):
            raise ValueError("evidence sentence too long (>600 chars)")
        return [e.strip() for e in v if e.strip()]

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
    return create_model(
        "ExtractedFacts",
        __base__=_Base,
        change_type=(Literal[change_types], ...),
        layer_primary=(Literal[layers], ...),
        layer_secondary=(Literal[layers + ("none",)], "none"),
        price_direction=(Literal["up", "down", "none"], "none"),
    )


def validate_facts(raw: dict[str, Any], model: type[BaseModel]) -> dict[str, Any]:
    try:
        return model.model_validate(raw).model_dump()
    except ValidationError as e:
        raise OutputInvalid(str(e)[:500]) from e


# ---------------------------------------------------------------- 사실 검증
_WS = re.compile(r"\s+")
_MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august",
           "september", "october", "november", "december"]


def _norm(s: str) -> str:
    return _WS.sub(" ", s).strip().lower()


def date_variants(d: date) -> list[str]:
    """원문에 흔히 나오는 날짜 표기들. 날짜 전체(연·월·일)가 일치해야 통과."""
    m_full, m_abbr = _MONTHS[d.month - 1], _MONTHS[d.month - 1][:3]
    y, m, dd = d.year, d.month, d.day
    return [
        f"{y}-{m:02d}-{dd:02d}", f"{y}/{m:02d}/{dd:02d}", f"{y}.{m:02d}.{dd:02d}",
        f"{y}/{m}/{dd}", f"{y}.{m}.{dd}",
        f"{m_full} {dd}, {y}", f"{m_full} {dd:02d}, {y}", f"{m_abbr} {dd}, {y}",
        f"{m_abbr}. {dd}, {y}", f"{dd} {m_full} {y}", f"{dd} {m_abbr} {y}",
        f"{m_full} {dd} {y}", f"{y}년 {m}월 {dd}일",
    ]


def verify_facts(facts: dict[str, Any], source_text: str) -> dict[str, Any]:
    src = _norm(source_text)
    evidence = facts.get("evidence") or []
    found = [bool(e) and _norm(e) in src for e in evidence]
    checks: dict[str, Any] = {
        "evidence_total": len(evidence),
        "evidence_found": sum(found),
        "evidence_ok": bool(evidence) and all(found),
    }
    deadline = facts.get("deadline") or ""
    if deadline:
        d = parse_deadline(deadline)
        checks["deadline_ok"] = any(v in src for v in date_variants(d))
    checks["verified"] = checks["evidence_ok"] and checks.get("deadline_ok", True)
    return checks


_INJECTION = re.compile(
    r"ignore (all |any )?(previous|prior|above) (instructions|prompts)"
    r"|disregard (the |all )?(previous|above|system)"
    r"|you are now (a|an|the) "
    r"|system prompt"
    r"|record_analysis"
    r"|(set|mark) (the )?(importance|severity|change_type|breaking)"
    r"|이전 지시(를|사항을)? (무시|따르지)",
    re.IGNORECASE,
)


def injection_suspect(text: str) -> bool:
    return bool(_INJECTION.search(text))
