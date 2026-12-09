"""
FastAPI 진입점. n8n 이 30분마다 POST /run?only_if_due=true 를 호출한다.
마지막 성공 실행 후 RUN_INTERVAL_HOURS 가 지났을 때만 실제로 실행 (PC 꺼짐 대응 따라잡기).

v1.1
- /run 은 X-Radar-Token 헤더 필수. 토큰이 설정되지 않으면 실행 자체를 거부
  (브라우저의 단순 POST 로 localhost 를 찌르는 요청은 커스텀 헤더를 붙일 수 없어 막힌다)
- 강제 실행은 MIN_FORCE_INTERVAL_MINUTES 안에 반복할 수 없음
- /health = 프로세스 생존, /ready = 실제로 일할 수 있는 상태인지

v1.2
- only_if_due 호출 시 수집 시점이 아니어도 대기 작업(재시도·원문 수집·미동기화)이 있으면
  maintenance 실행 → 재시도가 실제로 30분/60분 간격으로 돈다
- /ready 는 준비되지 않았으면 HTTP 503
"""

import hmac
import json
import logging
import threading
from datetime import timedelta
from functools import lru_cache
from pathlib import Path

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse

from .config import get_settings
from .db import parse_iso
from .models import utcnow
from .pipeline import Pipeline

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")

app = FastAPI(title="AI Change Radar")
_run_lock = threading.Lock()


@lru_cache
def get_pipeline() -> Pipeline:
    return Pipeline(get_settings())


def require_token(x_radar_token: str | None = Header(default=None)) -> None:
    expected = get_settings().radar_api_token
    if not expected:
        raise HTTPException(status_code=503, detail="RADAR_API_TOKEN is not configured")
    if not x_radar_token or not hmac.compare_digest(x_radar_token, expected):
        raise HTTPException(status_code=401, detail="invalid token")


def _run_row(row: dict | None) -> dict | None:
    if not row:
        return None
    return {**row, "failed_sources": json.loads(row.get("failed_sources") or "[]"),
            "warnings": json.loads(row.get("warnings") or "[]")}


@app.get("/health")
def health():
    """Liveness: 프로세스가 응답하는가 (Docker healthcheck 용)"""
    return {"ok": True, "running": _run_lock.locked()}


@app.get("/ready")
def ready():
    """Readiness + 파이프라인 상태: 실제로 일을 하고 있는가"""
    s = get_settings()
    p = get_pipeline()
    checks = {
        "db": p.db.ping(),
        "anthropic_key": bool(s.anthropic_api_key),
        "api_token": bool(s.radar_api_token),
        "sheets_configured": bool(s.sheet_id) and Path(s.google_service_account_file).exists(),
    }
    last = p.db.last_success_run()
    latest = p.db.latest_run()
    overdue = True
    if last and last.get("finished_at"):
        age = utcnow() - parse_iso(last["finished_at"])
        overdue = age > timedelta(hours=s.run_interval_hours * 2 + 1)
    pipeline = {
        "last_success_at": last["finished_at"] if last else None,
        "latest_status": latest["status"] if latest else None,
        "overdue": overdue,
        "failing_sources": [r["source_id"] for r in p.db.all_source_states()
                            if r["consecutive_failures"] >= 3],
    }
    ok = checks["db"] and checks["anthropic_key"] and checks["api_token"]
    return JSONResponse({"ready": ok, "checks": checks, "pipeline": pipeline},
                        status_code=200 if ok else 503)


@app.post("/run", dependencies=[Depends(require_token)])
def run(background: BackgroundTasks, only_if_due: bool = False):
    p = get_pipeline()
    kind = "full"
    if only_if_due and not p.is_due():
        if not p.has_due_work():
            last = p.db.last_success_run()
            return {"status": "skipped", "reason": "not_due",
                    "last_success_at": last["finished_at"] if last else None}
        kind = "maintenance"
    if not only_if_due:
        latest = p.db.latest_run()
        if latest and latest.get("started_at"):
            since = utcnow() - parse_iso(latest["started_at"])
            if since < timedelta(minutes=get_settings().min_force_interval_minutes):
                raise HTTPException(status_code=429, detail="forced run too soon after last run")
    if not _run_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="run already in progress")

    def task():
        try:
            p.run(kind)
        finally:
            _run_lock.release()

    background.add_task(task)
    return {"status": "started", "kind": kind}


@app.get("/runs/latest")
def latest_run():
    return _run_row(get_pipeline().db.latest_run()) or {}


@app.get("/sources/status")
def sources_status():
    return get_pipeline().db.all_source_states()
