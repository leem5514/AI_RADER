from app.diff import compute_diff
from app.models import canonical_url
from app.normalize import extract_main


def test_diff_ignores_timestamp_noise():
    old = "# Pricing\nLast updated: 2026-12-01\n| Model | Input |\n| v2 | $1.00 |"
    new = "# Pricing\nLast updated: 2026-12-08\n| Model | Input |\n| v2 | $1.00 |"
    assert compute_diff(old, new) is None


def test_diff_reports_added_and_removed():
    old = "# Pricing\n| v2 | $1.00 |"
    new = "# Pricing\n| v2 | $0.80 |\n| v3 | $2.00 |"
    d = compute_diff(old, new)
    assert d.removed == ["| v2 | $1.00 |"]
    assert d.added == ["| v2 | $0.80 |", "| v3 | $2.00 |"]
    assert "Added lines" in d.as_llm_input(10_000)


def test_diff_custom_ignore_pattern():
    old = "Banner: Join our event Dec 1\nContent"
    new = "Banner: Join our event Dec 9\nContent"
    assert compute_diff(old, new, [r"^Banner:"]) is None


def test_extract_with_selector_keeps_table_and_drops_nav():
    html = """<html><body><nav>Home | Docs</nav>
      <main id="c"><h1>Pricing</h1><table><tr><th>Model</th><th>Input</th></tr>
      <tr><td>v2</td><td>$1.00</td></tr></table></main><footer>© 2026</footer></body></html>"""
    text = extract_main(html, selector="#c")
    assert "Pricing" in text and "$1.00" in text
    assert "Home" not in text and "2026" not in text


def test_extract_auto_mode_returns_body_text():
    para = "Model v2 will be retired on March 1, 2027. Developers should migrate to v3. " * 5
    html = f"<html><body><nav>menu</nav><article><h1>Notice</h1><p>{para}</p></article></body></html>"
    text = extract_main(html)
    assert "retired on March 1, 2027" in text


def test_canonical_url_strips_tracking():
    a = canonical_url("https://Example.com/post/?utm_source=x&id=3#top")
    b = canonical_url("https://example.com/post?id=3")
    assert a == b


def test_unknown_layer_is_lowered_not_rejected(taxonomy):
    """v1.3.3: 모델이 목록 밖 레이어를 내도 문서를 버리지 않는다"""
    from app.validation import build_validator, validate_facts
    model = build_validator(taxonomy)
    doc = validate_facts({"is_ai_related": True, "layer_primary": "security", "layer_secondary": "agents",
                          "summary_ko": "요약", "changes": []}, model)
    assert doc["layer_primary"] == "other" and doc["layer_secondary"] == "none"
