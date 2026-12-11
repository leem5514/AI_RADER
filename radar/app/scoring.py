"""규칙 기반 중요도 엔진. 규칙 정의는 config/rules.yaml.

v1.1: has_deadline 은 '원문에서 검증된' 마감일일 때만 참. 검증 안 된 마감일로 5점이 되지 않는다.
"""

import re
from typing import Any


def match(cond: dict[str, Any], fields: dict[str, Any]) -> bool:
    for key, expected in cond.items():
        if key == "any":
            if not any(match(c, fields) for c in expected):
                return False
        elif key == "all":
            if not all(match(c, fields) for c in expected):
                return False
        elif key.endswith("_gte"):
            if (fields.get(key[:-4]) or 0) < expected:
                return False
        elif isinstance(expected, list):
            if fields.get(key) not in expected:
                return False
        elif fields.get(key) != expected:
            return False
    return True


def build_fields(facts: dict[str, Any], tier: str, coverage: int, hn_points: int,
                 checks: dict[str, Any], channel: str = "vendor_blog") -> dict[str, Any]:
    """
    LLM 추출 사실 + 코드가 계산한 맥락.
    - official: LLM 이 아니라 '이 항목 본문'의 출처 등급으로 결정 (병합으로 승격되지 않음)
    - has_deadline: 원문에서 날짜 전체가 확인된 경우만
    """
    # v1.3: 근거가 뒷받침하지 않는 주장은 점수에 쓰지 않는다 (미검증 마감일과 같은 원칙)
    #   예) 다른 회사 취약점 연구 글을 security 로 뽑음 → 근거에 패치·업데이트가 없음 → other 로 채점
    unsupported = set(checks.get("unsupported_claims", []))
    facts = {**facts}
    if "breaking" in unsupported:
        facts["breaking"] = False
    if facts.get("change_type") in unsupported:
        facts["change_type"] = "other"
    return {
        **facts,
        "official": tier == "T1",
        "tier": tier,
        "channel": channel,
        "coverage": coverage,
        # 마감일은 근거 문장 안에 있고, 그 근거가 현재 원문에서 확인될 때만 유효
        "has_deadline": bool(facts.get("deadline")) and checks.get("deadline_ok", False)
                        and checks.get("evidence_ok", False),
        "hn_points": hn_points,
    }


def compute_importance(fields: dict[str, Any], rules: dict[str, Any]) -> tuple[int, list[str]]:
    applied: list[str] = []
    score = 1
    for rule in sorted(rules.get("importance_rules", []), key=lambda r: -r["score"]):
        if match(rule["when"], fields):
            score = rule["score"]
            applied.append(rule["id"])
            break
    else:
        applied.append("default_1")

    adj = rules.get("adjustments", {})
    bonus = 0
    for a in adj.get("rules", []):
        if match(a["when"], fields):
            bonus += a["delta"]
            applied.append(a["id"])
    score += min(bonus, adj.get("max_total_bonus", bonus))

    for cap in rules.get("caps", []):
        if match(cap["when"], fields) and score > cap["max"]:
            score = cap["max"]
            applied.append(cap["id"])

    return max(1, min(5, score)), applied


def compute_relevance(importance: int, layer: str, taxonomy: dict[str, Any]) -> float:
    weight = taxonomy.get("layers", {}).get(layer, {}).get("weight", 1.0)
    return round(importance * weight, 2)


def alert_level(importance: int, relevance: float, tier: str, checks: dict[str, Any],
                taxonomy: dict[str, Any]) -> str:
    """
    중요도와 신뢰도를 분리한 알림 등급.
      urgent : 중요도 ≥ floor, 공식(T1), 사실 검증 통과, 인젝션 의심 없음
      normal : 관련도 ≥ 기준, 검증 통과, 인젝션 의심 없음
      review : 알림감이지만 검증 실패 / 비공식 / 인젝션 의심 → 사람이 먼저 확인
      none   : 알림 대상 아님
    """
    n = taxonomy.get("notify", {})
    floor = n.get("importance_floor", 5)
    threshold = n.get("relevance_threshold", 4)
    wants_alert = importance >= floor or relevance >= threshold
    if not wants_alert:
        return "none"
    trusted = checks.get("verified", False) and not checks.get("injection_suspect", False)
    if importance >= floor and tier == "T1" and trusted:
        return "urgent"
    if trusted and relevance >= threshold:
        return "normal"
    return "review"


def keyword_match(text: str, patterns: list[str]) -> bool:
    return any(re.search(p, text, re.IGNORECASE) for p in patterns)
