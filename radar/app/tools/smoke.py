"""
실제 키·실제 소스로 1회 실행하고 보고서를 만든다 (v1.2).

  docker compose run --rm radar-api python -m app.tools.smoke            # Sheets 제외
  docker compose run --rm radar-api python -m app.tools.smoke --sheets   # Sheets 까지

- 운영 DB 와 섞이지 않게 data/smoke/ 에 별도 DB 사용 (--reset 으로 초기화)
- 예산 SMOKE_BUDGET_USD(기본 0.30 달러), 호출 SMOKE_MAX_CALLS(기본 25회), 백필 SMOKE_BACKFILL_DAYS(기본 3일)
- 결과: data/smoke/report.md, data/smoke/report.json
- 페이지 감시는 첫 실행에서 기준 스냅샷만 저장한다. 변경 감지까지 보려면 하루 뒤 한 번 더 실행
"""

import json
import os
import shutil
import sys
import traceback
from collections import Counter
from datetime import datetime

from .. import VERSION
from ..config import get_settings, load_sources
from ..db import DB
from ..pipeline import Pipeline


class _NoSheets:
    enabled = False


def _short(s: str | None, n: int) -> str:
    s = (s or "").replace("\n", " ").replace("|", "/").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def main() -> int:
    base = get_settings()
    smoke_dir = base.data_dir / "smoke"
    if "--reset" in sys.argv and smoke_dir.exists():
        shutil.rmtree(smoke_dir)
    s = base.model_copy(update={
        "data_dir": smoke_dir,
        "monthly_budget_usd": float(os.environ.get("SMOKE_BUDGET_USD", "0.30")),
        "max_llm_calls_per_run": int(os.environ.get("SMOKE_MAX_CALLS", "25")),
        "backfill_days": int(os.environ.get("SMOKE_BACKFILL_DAYS", "3")),
    })
    smoke_dir.mkdir(parents=True, exist_ok=True)
    report: dict = {"started_at": datetime.now().isoformat(timespec="seconds"),
                    "model": s.llm_model, "budget_usd": s.monthly_budget_usd,
                    "max_calls": s.max_llm_calls_per_run, "backfill_days": s.backfill_days}

    if not s.anthropic_api_key:
        print("ANTHROPIC_API_KEY 가 .env 에 없습니다.")
        return 2

    # 1) 소스 점검
    print("[1/3] 소스 점검 (robots.txt · 접속 · 봇 차단)…")
    try:
        from .check_sources import check_all
        report["source_check"] = [dict(zip(("verdict", "id", "http", "note", "hint"), r))
                                  for r in check_all(s)]
    except Exception as e:
        report["source_check_error"] = repr(e)

    # 2) 실제 실행
    print("[2/3] 파이프라인 1회 실행 (수집 → 크롤링 → Claude 분석)…")
    db = DB(s.db_path)
    p = Pipeline(s, db=db, sheets=None if "--sheets" in sys.argv else _NoSheets())
    try:
        report["run"] = p.run("full")
    except Exception:
        report["run_crash"] = traceback.format_exc()

    # 3) 보고서
    print("[3/3] 보고서 작성…")
    names = {x["id"]: x["name"] for x in load_sources(s.config_dir)}
    report["sources_after"] = db.all_source_states()
    report["item_status"] = dict(Counter(r["status"] for r in db._all("SELECT status FROM items")))
    report["fetch_status"] = dict(Counter(
        (r["fetch_status"] or "n/a") for r in db._all("SELECT fetch_status FROM items")))
    events = db._all(
        "SELECT e.*, i.source_id, i.title, i.tier, i.kind FROM events e "
        "JOIN items i ON i.id = e.item_id WHERE e.state IN ('active', 'duplicate') "
        "ORDER BY e.importance DESC, e.alert")
    report["events"] = events
    usage = db._all("SELECT status, COUNT(*) n, SUM(input_tokens) tin, SUM(output_tokens) tout, "
                    "SUM(cost_usd) cost FROM llm_usage GROUP BY status")
    report["llm_usage"] = usage
    report["failed_items"] = db._all(
        "SELECT id, source_id, title, status, retry_count, last_error FROM items "
        "WHERE status IN ('retry', 'error')")
    report["fetch_problems"] = db._all(
        "SELECT source_id, title, url, fetch_status, fetch_attempts, last_error FROM items "
        "WHERE fetch_status IN ('pending', 'failed') ORDER BY fetch_attempts DESC LIMIT 20")
    report["page_changes"] = db._all(
        "SELECT source_id, title, status, created_at, length(content) chars FROM items "
        "WHERE kind = 'change' ORDER BY created_at DESC LIMIT 20")
    report["snapshots"] = db._all("SELECT source_id, COUNT(*) n, MAX(length(content)) chars "
                                  "FROM snapshots GROUP BY source_id")

    report["events"] = events = [e for e in events if e["state"] == "active"]
    checks = [json.loads(e["checks_json"]) for e in events]
    verified = sum(1 for c in checks if c.get("verified"))
    unsupported = Counter(x for c in checks for x in c.get("unsupported_claims", []))
    report["verification"] = {
        "events": len(events), "verified": verified,
        "evidence_missing": sum(1 for c in checks if not c.get("evidence_ok")),
        "deadline_mismatch": sum(1 for c in checks if c.get("deadline_ok") is False),
        "unsupported_claims": dict(unsupported),
        "injection_suspect": sum(1 for c in checks if c.get("injection_suspect")),
        "alerts": dict(Counter(e["alert"] for e in events)),
        "duplicate_events": db._one("SELECT COUNT(*) n FROM events WHERE state = 'duplicate'")["n"],
        # Discord 알림은 문서 단위(문서 하나에 사건 여러 개면 한 메시지)
        "notify_docs": db._one("SELECT COUNT(*) n FROM items WHERE notify = 1")["n"],
        "urgent_docs": db._one("SELECT COUNT(*) n FROM items WHERE alert = 'urgent'")["n"],
    }

    (smoke_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (smoke_dir / "report.md").write_text(render_md(report, names), encoding="utf-8")
    print(f"완료: {smoke_dir / 'report.md'}")
    return 0


def render_md(r: dict, names: dict) -> str:
    L = [f"# AI Change Radar 스모크 테스트 보고서",
         f"- 버전 v{VERSION} · 실행: {r['started_at']} · 모델 `{r['model']}` · 예산 ${r['budget_usd']} · "
         f"호출 상한 {r['max_calls']} · 백필 {r['backfill_days']}일", ""]
    if "run_crash" in r:
        L += ["## 실행 중단", "```", r["run_crash"][-3000:], "```", ""]
    run = r.get("run", {})
    if run:
        L += ["## 실행 요약",
              f"- 상태 **{run['status']}** · 수집 {run['collected']} · "
              f"건너뛴 릴리스(이동 태그·프리릴리스) {run.get('skipped_releases', 0)} · 신규 {run['new_items']} · "
              f"분석 {run['analyzed']} · 분석 실패 {run['analysis_failed']} · "
              f"LLM 시도 {run['llm_attempts']} · 비용 ${run['cost_usd']}",
              *[f"- 경고: {w}" for w in run.get("warnings", [])], ""]

    L += ["## 소스 점검", "| 판정 | 소스 | HTTP | 비고 | 힌트 |", "|---|---|---|---|---|"]
    for c in r.get("source_check", []):
        L.append(f"| {c['verdict']} | {c['id']} | {c['http']} | {c['note']} | {c['hint']} |")
    if "source_check_error" in r:
        L.append(f"\n점검 실패: `{r['source_check_error']}`")

    L += ["", "## 실행 후 소스 상태", "| 소스 | 마지막 성공 | 연속 실패 | 마지막 에러 |", "|---|---|---|---|"]
    for st in r.get("sources_after", []):
        L.append(f"| {st['source_id']} | {(st['last_success_at'] or '-')[:16]} | "
                 f"{st['consecutive_failures']} | {_short(st['last_error'], 90)} |")

    v = r["verification"]
    L += ["", "## 검증 통계",
          f"- 사건 {v['events']}개 중 검증 통과 {v['verified']}개",
          f"- 근거가 원문에 없음 {v['evidence_missing']} · 마감일 불일치 {v['deadline_mismatch']} · "
          f"인젝션 의심 {v['injection_suspect']}",
          f"- 근거가 주장을 뒷받침하지 않음: {v['unsupported_claims'] or '없음'}",
          f"- 알림 등급(사건 단위): {v['alerts']} · 중복 사건 {v['duplicate_events']}",
          f"- **알림 보낼 문서 {v['notify_docs']}개** (그중 긴급 {v['urgent_docs']}개) ← Discord 메시지 수",
          f"- 항목 상태: {r['item_status']} · 원문 수집: {r['fetch_status']}", ""]

    L += ["## LLM 사용량", "| 상태 | 호출 | 입력 토큰 | 출력 토큰 | 비용($) |", "|---|---|---|---|---|"]
    for u in r["llm_usage"]:
        L.append(f"| {u['status']} | {u['n']} | {u['tin'] or 0} | {u['tout'] or 0} | "
                 f"{(u['cost'] or 0):.5f} |")

    L += ["", "## 사건 (중요도순, 최대 40개)",
          "| 출처 | 제목 | 유형 | 중요도 | 알림 | 검증 | 마감일 | 근거 | 요약 |",
          "|---|---|---|---|---|---|---|---|---|"]
    for e in r["events"][:40]:
        c = json.loads(e["checks_json"])
        ok = "OK" if c.get("verified") else "✗ " + ",".join(
            k for k in ("evidence_ok", "deadline_ok", "claims_ok") if c.get(k) is False)
        L.append(f"| {names.get(e['source_id'], e['source_id'])} | {_short(e['title'], 40)} | "
                 f"{e['change_type']} | {e['importance']} | {e['alert']} | {ok} | "
                 f"{e['deadline']} | {_short(e['evidence'], 70)} | {_short(e['summary_ko'], 70)} |")

    if r["failed_items"]:
        L += ["", "## 분석 실패 항목", "| 소스 | 제목 | 상태 | 재시도 | 에러 |", "|---|---|---|---|---|"]
        for f in r["failed_items"]:
            L.append(f"| {f['source_id']} | {_short(f['title'], 40)} | {f['status']} | "
                     f"{f['retry_count']} | {_short(f['last_error'], 100)} |")

    if r.get("fetch_problems"):
        L += ["", "## 원문 수집 대기·실패 (시도 0 = 아직 크롤러에 안 들어감)",
              "| 소스 | 제목 | 상태 | 시도 | 이유 |", "|---|---|---|---|---|"]
        for f in r["fetch_problems"]:
            L.append(f"| {f['source_id']} | {_short(f['title'], 40)} | {f['fetch_status']} | "
                     f"{f['fetch_attempts']} | {_short(f['last_error'], 120)} |")

    L += ["", "## 페이지 변경 항목 (최근 20개)", "| 소스 | 상태 | 생성 | 비교본 길이 |", "|---|---|---|---|"]
    for c in r.get("page_changes", []):
        L.append(f"| {c['source_id']} | {c['status']} | {c['created_at'][:16]} | {c['chars']} |")
    if not r.get("page_changes"):
        L.append("| (없음: 아직 바뀐 페이지가 없음) | | | |")

    L += ["", "## 기준 스냅샷 (페이지 감시)", "| 소스 | 스냅샷 수 | 본문 길이 |", "|---|---|---|"]
    for sn in r["snapshots"]:
        L.append(f"| {sn['source_id']} | {sn['n']} | {sn['chars']} |")

    L += ["", "## 직접 확인할 것",
          "- [ ] 사건 표에서 무작위 10~30개를 원문과 비교: 유형·마감일·근거가 맞는가",
          "- [ ] 검증 ✗ 인 사건이 실제로 틀린 것인지, 검증 규칙이 너무 엄격한 것인지",
          "- [ ] 스냅샷 본문 길이가 비정상적으로 짧은(렌더링 실패) 페이지가 있는가",
          "- [ ] 소스 점검에서 BLOCKED·봇 차단 의심 소스는 sources.yaml 에서 끄기",
          "- [ ] 사건당 평균 비용 × 예상 일일 건수로 월 비용 다시 계산"]
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    sys.exit(main())
