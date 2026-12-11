from app.scoring import alert_level, build_fields, compute_importance
from app.validation import date_in_text, parse_deadline, verify_change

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


# ---------------------------------------------------------------- 사실 검증 (사건 단위)
def ch(**kw):
    return {"change_type": "deprecation", "breaking": False, "deadline": "",
            "evidence": "", **kw}


def test_verify_detects_fabricated_evidence():
    src = "Model v2 will be retired on March 1, 2027.  Please migrate to v3."
    ok = verify_change(ch(evidence="Model v2 will be retired on March 1, 2027.",
                          deadline="2027-03-01"), src)
    assert ok["verified"]
    bad = verify_change(ch(evidence="Model v2 retires next week."), src)
    assert not bad["evidence_ok"] and not bad["verified"]


def test_verify_rejects_wrong_day_in_same_year():
    """리뷰 2-4"""
    src = "Model v2 will be retired on 2027-03-01."
    r = verify_change(ch(evidence=src, deadline="2027-12-31"), src)
    assert r["deadline_ok"] is False and r["verified"] is False


def test_deadline_must_be_in_the_evidence_sentence():
    """v1.2: 원문 다른 곳(게시일 등)에 날짜가 있어도 근거 문장에 없으면 불통과"""
    src = "Posted 2027-03-01. Model v2 will be retired soon."
    r = verify_change(ch(evidence="Model v2 will be retired soon.", deadline="2027-03-01"), src)
    assert r["deadline_ok"] is False


def test_verify_accepts_common_date_formats():
    for text in ("retired on March 1, 2027", "retired on Mar 1, 2027", "retired on 1 March 2027",
                 "retired on 2027/03/01", "2027년 3월 1일 종료"):
        r = verify_change(ch(evidence=text, deadline="2027-03-01"), text)
        assert r["deadline_ok"], text


def test_date_boundaries_and_strict_format():
    """리뷰 v1.1 5: 부분 문자열 일치, YYYYMMDD"""
    d = parse_deadline("2027-03-01")
    assert not date_in_text(d, "retired on 11 March 2027")
    assert not date_in_text(d, "version 2027.3.15 released")
    assert date_in_text(d, "retired on 1 March 2027.")
    import pytest
    with pytest.raises(ValueError):
        parse_deadline("20270301")


def test_claims_need_supporting_evidence():
    r = verify_change(ch(change_type="security", breaking=True,
                         evidence="The model is available."), "The model is available.")
    assert set(r["unsupported_claims"]) == {"security", "breaking"} and not r["verified"]
    r = verify_change(ch(change_type="pricing", evidence="Input price drops to $0.10 per MTok."),
                      "Input price drops to $0.10 per MTok.")
    assert r["claims_ok"]



# ---------------------------------------------------------------- v1.3 보안 기준
def test_security_research_news_is_not_security():
    r = verify_change(ch(change_type="security",
                         evidence="Recently, Adam Kues of Searchlight Cyber found a vulnerability "
                                  "in Exchange Server."), "Recently, Adam Kues of Searchlight Cyber "
                                                          "found a vulnerability in Exchange Server.")
    assert "security" in r["unsupported_claims"]


def test_own_product_patch_is_security(rules):
    ev = "A vulnerability in the MCP server was fixed in 1.4.2 (CVE-2026-1234)."
    c = verify_change(ch(change_type="security", evidence=ev), ev)
    assert c["verified"]
    s, applied = compute_importance(build_fields(facts(change_type="security"), "T1", 1, 0, c,
                                                 "oss_release"), rules)
    assert s == 5


def test_unsupported_security_scored_as_other(rules):
    c = {"evidence_ok": True, "claims_ok": False, "unsupported_claims": ["security"],
         "verified": False}
    s, applied = compute_importance(build_fields(facts(change_type="security"), "T1", 1, 0, c,
                                                 "vendor_blog"), rules)
    assert s == 2 and applied[0] == "R2_research_news"


def test_channel_rules(rules):
    v = {"evidence_ok": True, "verified": True}
    def sc(channel, **kw):
        return compute_importance(build_fields(facts(**kw), "T1", 1, 0, v, channel), rules)[0]
    assert sc("vendor_blog", change_type="api_change") == 4
    assert sc("oss_release", change_type="api_change") == 3
    assert sc("oss_release", change_type="api_change", breaking=True) == 4
    assert sc("vendor_docs", change_type="api_change", breaking=True) == 5



def test_removed_counts_as_deprecation_evidence():
    ev = "**Breaking changes and removals**: Mamba1 models and kernels removed."
    assert verify_change(ch(change_type="deprecation", evidence=ev), ev)["claims_ok"]
