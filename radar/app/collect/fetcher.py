"""
Scrapy 실행기.
FastAPI 프로세스 안에서 Twisted reactor 를 돌리면 재시작이 불가능하므로
`scrapy crawl` 을 서브프로세스로 실행하고 JSONL 로 결과를 주고받는다.

v1.1
- 서브프로세스에는 필요한 환경변수만 넘긴다 (API 키·시트 설정을 크롤러가 갖지 않게)
- 처리 끝난 실행 폴더의 원본 HTML(fetched.jsonl)은 지우고, 실행 폴더는 최근 N개만 남긴다
"""

import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Protocol

log = logging.getLogger(__name__)

# 크롤러 프로세스에 넘겨도 되는 환경변수 (비밀 값 없음)
CRAWLER_ENV_ALLOW = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "PLAYWRIGHT_BROWSERS_PATH",
                     "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "HTTP_PROXY", "HTTPS_PROXY",
                     "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
KEEP_RUN_DIRS = 20


class Fetcher(Protocol):
    def fetch(self, requests: list[dict], run_dir: Path) -> list[dict]: ...


def crawler_env(user_agent: str, app_root: Path) -> dict[str, str]:
    env = {k: os.environ[k] for k in CRAWLER_ENV_ALLOW if k in os.environ}
    env["USER_AGENT"] = user_agent
    env["PYTHONPATH"] = str(app_root)  # crawler 미들웨어가 app.netsafe 를 import
    return env


class ScrapyFetcher:
    def __init__(self, crawler_dir: Path, user_agent: str, timeout_sec: int):
        self.crawler_dir = crawler_dir
        self.user_agent = user_agent
        self.timeout_sec = timeout_sec

    def fetch(self, requests: list[dict], run_dir: Path) -> list[dict]:
        if not requests:
            return []
        run_dir.mkdir(parents=True, exist_ok=True)
        req_file = run_dir / "requests.jsonl"
        out_file = run_dir / "fetched.jsonl"
        log_file = run_dir / "scrapy.log"
        with open(req_file, "w", encoding="utf-8") as f:
            for r in requests:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

        cmd = [sys.executable, "-m", "scrapy", "crawl", "fetch",
               "-a", f"requests={req_file}", "-O", f"{out_file}:jsonlines",
               "-s", f"LOG_FILE={log_file}"]
        env = crawler_env(self.user_agent, self.crawler_dir.parent)
        log.info("scrapy: %d requests", len(requests))
        try:
            subprocess.run(cmd, cwd=self.crawler_dir, env=env, check=False,
                           timeout=self.timeout_sec)
        except subprocess.TimeoutExpired:
            log.error("scrapy timed out after %ss", self.timeout_sec)

        results = []
        if out_file.exists():
            with open(out_file, encoding="utf-8") as f:
                results = [json.loads(line) for line in f if line.strip()]

        seen = {r.get("req_id") for r in results}
        for r in requests:
            if r["req_id"] not in seen:
                results.append({**r, "ok": False, "error": "no response (timeout or crash)"})
        return results


def cleanup_runs(runs_dir: Path, keep: int = KEEP_RUN_DIRS) -> None:
    """원본 HTML 은 처리 후 삭제, 실행 폴더는 최근 keep 개만 유지 (로그 확인용)"""
    if not runs_dir.exists():
        return
    dirs = sorted((d for d in runs_dir.iterdir() if d.is_dir() and d.name.isdigit()),
                  key=lambda d: int(d.name))
    for d in dirs:
        (d / "fetched.jsonl").unlink(missing_ok=True)
    for d in dirs[:-keep]:
        shutil.rmtree(d, ignore_errors=True)
