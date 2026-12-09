"""정중한 크롤링 설정: robots.txt 준수, 도메인당 1개 동시 요청, AutoThrottle."""

import os

BOT_NAME = "crawler"
SPIDER_MODULES = ["crawler.spiders"]
NEWSPIDER_MODULE = "crawler.spiders"

USER_AGENT = os.environ.get("USER_AGENT", "AIChangeRadar/0.1")
ROBOTSTXT_OBEY = True

CONCURRENT_REQUESTS = 4
CONCURRENT_REQUESTS_PER_DOMAIN = 1
DOWNLOAD_DELAY = 2
AUTOTHROTTLE_ENABLED = True
AUTOTHROTTLE_START_DELAY = 2
AUTOTHROTTLE_MAX_DELAY = 30
AUTOTHROTTLE_TARGET_CONCURRENCY = 1.0

# v1.1: 모든 요청·리다이렉트에 URL 안전 검사 (robots.txt 미들웨어보다 먼저)
DOWNLOADER_MIDDLEWARES = {
    "crawler.middlewares.SafeUrlMiddleware": 50,
}
PLAYWRIGHT_ABORT_REQUEST = "crawler.middlewares.abort_request"

# 응답 크기 제한 (디스크·메모리 보호)
DOWNLOAD_MAXSIZE = 5 * 1024 * 1024
DOWNLOAD_WARNSIZE = 2 * 1024 * 1024
REDIRECT_MAX_TIMES = 5

RETRY_ENABLED = True
RETRY_TIMES = 2
DOWNLOAD_TIMEOUT = 45
COOKIES_ENABLED = False

# Playwright: meta["playwright"] = True 인 요청만 브라우저로 렌더링, 나머지는 일반 HTTP
DOWNLOAD_HANDLERS = {
    "http": "scrapy_playwright.handler.ScrapyPlaywrightDownloadHandler",
    "https": "scrapy_playwright.handler.ScrapyPlaywrightDownloadHandler",
}
TWISTED_REACTOR = "twisted.internet.asyncioreactor.AsyncioSelectorReactor"
PLAYWRIGHT_BROWSER_TYPE = "chromium"
PLAYWRIGHT_LAUNCH_OPTIONS = {"headless": True}
PLAYWRIGHT_MAX_CONTEXTS = 1          # PC 사용 중 부하 최소화
PLAYWRIGHT_MAX_PAGES_PER_CONTEXT = 2
PLAYWRIGHT_DEFAULT_NAVIGATION_TIMEOUT = 45_000

FEED_EXPORT_ENCODING = "utf-8"
LOG_LEVEL = "INFO"
