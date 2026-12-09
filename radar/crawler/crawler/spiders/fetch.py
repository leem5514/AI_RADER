"""
요청 목록(JSONL)을 받아 HTML 을 가져오는 범용 스파이더.
- render: dynamic → Playwright 렌더링
- robots.txt 차단, HTTP 에러, 타임아웃은 errback 에서 실패 항목으로 기록
"""

import json

import scrapy
from scrapy_playwright.page import PageMethod


class FetchSpider(scrapy.Spider):
    name = "fetch"

    def __init__(self, requests: str | None = None, **kwargs):
        super().__init__(**kwargs)
        if not requests:
            raise ValueError("-a requests=<path to jsonl> is required")
        self.requests_path = requests

    def _load(self):
        with open(self.requests_path, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    yield json.loads(line)

    async def start(self):
        for req in self.start_requests():
            yield req

    def start_requests(self):
        for r in self._load():
            meta = {"req": r}
            if r.get("render") == "dynamic":
                meta["playwright"] = True
                meta["playwright_page_methods"] = [
                    PageMethod("wait_for_load_state", "networkidle"),
                ]
            yield scrapy.Request(r["url"], meta=meta, callback=self.parse,
                                 errback=self.on_error, dont_filter=True)

    def parse(self, response):
        req = response.meta["req"]
        yield {**req, "ok": True, "status": response.status,
               "final_url": response.url, "html": response.text}

    def on_error(self, failure):
        req = failure.request.meta["req"]
        err = failure.value
        status = getattr(getattr(err, "response", None), "status", None)
        reason = type(err).__name__
        if reason == "IgnoreRequest" and "UnsafeUrl" in str(err):
            reason = "BlockedUnsafeUrl"
        elif reason == "IgnoreRequest":
            reason = "IgnoreRequest (robots.txt 차단 가능성)"
        yield {**req, "ok": False, "status": status, "error": f"{reason}: {err}"[:500]}
