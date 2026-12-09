from app.scoring import alert_level, build_fields, compute_importance
from app.validation import verify_facts

VERIFIED = {"evidence_ok": True, "deadline_ok": True, "verified": True}


def facts(**kw):
    base = {"change_type": "other", "breaking": False, "deadline": "", "price_direction": "none",
            "layer_primary": "model"}
    return {**base, **kw}


def score(f, tier="T1", coverage=1, hn=0, checks=None, rules=None):
    return compute_importance(build_fields(f, tier, coverage, hn, checks or VERIFIED), rules)


def test_official_deprecation_with_verified_deadline_is_5(rules):
    s, applied = score(facts(change_type="deprecation", deadline="2027-03-01"), rules=rules)
    assert s == 5 and applied[0] == "R5_official_critical"


def test_unverified_deadline_does_not_count(rules):
    """v1.1: 원문에서 확인되지 않은 마감일로는 5점이 되지 않는다"""
    s, _ = score(facts(change_type="deprecation", deadline="2027-12-31"),
                 checks={"evidence_ok": True, "deadline_ok": False, "verified": False}, rules=rules)
    assert s == 4


def test_deprecation_without_deadline_is_4(rules):
    assert score(facts(change_type="deprecation"), rules=rules)[0] == 4


def test_price_up_is_5_price_down_is_4(rules):
    assert score(facts(change_type="pricing", price_direction="up"), rules=rules)[0] == 5
    assert score(facts(change_type="pricing", price_direction="down"), rules=rules)[0] == 4


def test_same_fact_from_community_is_capped_at_3(rules):
    s, _ = score(facts(change_type="deprecation", deadline="2027-03-01"), tier="T3", rules=rules)
    assert s == 3


def test_community_bonus_still_capped(rules):
    s, applied = score(facts(change_type="new_model"), tier="T3", coverage=5, hn=900, rules=rules)
    assert s == 3 and "C_community_only" in applied


def test_bonus_total_is_limited_to_1(rules):
    s, applied = score(facts(change_type="research"), tier="T2", coverage=4, hn=500, rules=rules)
    assert s == 3 and {"A_coverage", "A_hn_buzz"} <= set(applied)


def test_opinion_is_1(rules):
    assert score(facts(change_type="opinion"), rules=rules)[0] == 1


# ---------------------------------------------------------------- 알림 등급 (v1.1)
def test_alert_urgent_needs_official_and_verified(taxonomy):
    assert alert_level(5, 5, "T1", VERIFIED, taxonomy) == "urgent"


def test_alert_unverified_5_goes_to_review(taxonomy):
    """리뷰 2-3: 근거 검증 실패인데 5점 긴급 알림이 나가던 문제"""
    bad = {"evidence_ok": False, "verified": False}
    assert alert_level(5, 5, "T1", bad, taxonomy) == "review"


def test_alert_injection_suspect_goes_to_review(taxonomy):
    assert alert_level(5, 5, "T1", {**VERIFIED, "injection_suspect": True}, taxonomy) == "review"


def test_alert_weight_does_not_hide_floor(taxonomy):
    assert alert_level(5, 0.5, "T1", VERIFIED, taxonomy) == "urgent"
    assert alert_level(4, 0.4, "T1", VERIFIED, taxonomy) == "none"


# ---------------------------------------------------------------- 사실 검증
def test_verify_detects_fabricated_evidence():
    src = "Model v2 will be retired on March 1, 2027.  Please migrate to v3."
    ok = verify_facts({"evidence": ["Model v2 will be retired on March 1, 2027."],
                       "deadline": "2027-03-01"}, src)
    assert ok["verified"]
    bad = verify_facts({"evidence": ["Model v2 retires next week."], "deadline": ""}, src)
    assert not bad["evidence_ok"] and not bad["verified"]


def test_verify_rejects_wrong_day_in_same_year():
    """리뷰 2-4: 연도만 맞으면 통과하던 문제 (2027-03-01 원문, 2027-12-31 추출)"""
    src = "Model v2 will be retired on 2027-03-01."
    r = verify_facts({"evidence": ["Model v2 will be retired on 2027-03-01."],
                      "deadline": "2027-12-31"}, src)
    assert r["deadline_ok"] is False and r["verified"] is False


def test_verify_accepts_common_date_formats():
    for text in ("retired on March 1, 2027", "retired on Mar 1, 2027", "retired on 1 March 2027",
                 "retired on 2027/03/01", "2027년 3월 1일 종료"):
        r = verify_facts({"evidence": [text], "deadline": "2027-03-01"}, text)
        assert r["deadline_ok"], text
