"""HTML → 본문 Markdown. diff 노이즈를 줄이려면 본문만 남기는 게 핵심."""

import re

import trafilatura
from markdownify import markdownify
from parsel import Selector

_BLANKS = re.compile(r"\n{3,}")


def clean_text(text: str) -> str:
    lines = [ln.rstrip() for ln in text.replace("\r\n", "\n").split("\n")]
    return _BLANKS.sub("\n\n", "\n".join(lines)).strip()


def html_fragment_to_text(fragment: str) -> str:
    """RSS summary 같은 짧은 HTML 조각용"""
    if not fragment:
        return ""
    if "<" not in fragment:
        return clean_text(fragment)
    return clean_text(markdownify(fragment, heading_style="ATX"))


def extract_main(html: str, url: str | None = None, selector: str | None = None) -> str:
    """
    1) selector 가 있으면 그 노드만 Markdown 변환 (가장 정확)
    2) 없으면 trafilatura 로 본문 자동 추출 (표 포함)
    3) 둘 다 실패하면 body 텍스트
    """
    if selector:
        nodes = Selector(text=html).css(selector)
        if nodes:
            return clean_text(markdownify(nodes[0].get(), heading_style="ATX"))

    text = trafilatura.extract(
        html,
        url=url,
        output_format="markdown",
        include_tables=True,
        include_links=False,
        include_comments=False,
        favor_recall=True,
    )
    if text:
        return clean_text(text)

    sel = Selector(text=html)
    parts = sel.css("body *:not(script):not(style)::text").getall()
    return clean_text("\n".join(p.strip() for p in parts if p.strip()))
