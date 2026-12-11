"""
실행 두 종류
- full        : 수집 → 원문/페이지 크롤링 → 변경 감지 → 분석 → 동기화 (RUN_INTERVAL_HOURS 마다)
- maintenance : 원문 크롤링 대기분 → 분석·재시도 → 동기화 (수집 시점이 아니어도 할 일이 있으면, 30분마다)

v1.1
- 체크포인트는 항목 저장과 같은 트랜잭션, 직전 성공보다 COLLECT_OVERLAP_HOURS 앞부터 재조회
- 스냅샷과 변경 이벤트는 한 트랜잭션, 이벤트 id 는 스냅샷 id 기반
- 출처는 item_sources 에 각자 보존, 등급 승격 없음
- LLM 출력 Pydantic 검증, 실패는 재시도

v1.2
- 문서 → 변경 사건 1:N (events). 알림·점수·Sheets 행은 사건 단위
- 사건마다 근거 문장 1개로 검증. 변경 감지는 '추가된 줄 + 변경 후 스냅샷'으로만 검증 (삭제 줄 제외)
- 재시도·분석·동기화를 수집 주기와 분리 (maintenance 실행) → 실제로 30분/60분 뒤 재시도
- 원문 수집 상태(fetch_status)를 DB 에 남겨 중단돼도 다음 실행에서 이어서 수집
- 호출 시도 단위로 한도 계산, 호출 전 비용 예약 후 정산
- 리다이렉트로 허용 도메인 밖에 도착한 응답은 출처 신뢰를 잃으므로 버림
- 짧은(렌더링 실패 의심) 스냅샷도 실행의 실패 소스로 집계

v1.3 (실제 실행 결과 반영)
- 점수 규칙이 출처 성격(channel)을 본다: 라이브러리 릴리스의 일반 기능 추가는 알림 없음
- 오픈소스 릴리스의 이동 태그(stable, beta, v2)와 프리릴리스(rc, dev) 건너뛰기
- 같은 출처·같은 근거 문장의 변경이 여러 릴리스에 반복되면(백포트) 두 번째부터 duplicate
- 의미 있는 변경이 없는 문서는 minor (사건 0개)
- 검증용 원문에 제목 포함 (제목을 근거로 쓴 경우)

v1.3.1
- 중복 사건 판정에 유사도 비교 추가 (백포트마다 앞부분 표기가 조금 다른 경우)
- 논문(research 채널)은 사건 1개
- 원문 수집 실패 이유를 items.last_error 에 기록
"""

import json
import logging
import re
from collections import Counter
from datetime import timedelta
from typing import Any

from rapidfuzz import fuzz

from .collect.apis import collect_hf_papers, collect_hn
from .collect.feeds import collect_rss
from .collect.fetcher import Fetcher, ScrapyFetcher, cleanup_runs
from .config import Settings, channel_of, load_sources, load_yaml
from .db import DB, MAX_FETCH_ATTEMPTS, iso, parse_iso
from .diff import compute_diff, content_hash, normalize_lines
from .llm import (AnalysisResult, Analyzer, BudgetExceeded, BudgetGuard, ClaudeAnalyzer,
                  estimate_tokens, is_permanent_error)
from .models import TIER_RANK, RawItem, canonical_url, make_id, utcnow
from .netsafe import UnsafeUrl, allowed_domains_for, check_url, domain_allowed, host_of
from .normalize import extract_main
from .scoring import alert_level, build_fields, compute_importance, compute_relevance, \
    keyword_match
from .sheets import SheetsSync
from .validation import OutputInvalid, build_validator, injection_suspect, validate_facts, \
    verify_change

log = logging.getLogger(__name__)

FAILURE_ALERT_THRESHOLD = 3
FAILED_RUN_RATIO = 0.5
MIN_SNAPSHOT_CHARS = 200
SNAPSHOT_SHRINK_RATIO = 0.3
MAX_RETRIES = 3
RETRY_BASE_MINUTES = 30
ALERT_RANK = {"urgent": 3, "normal": 2, "review": 1, "none": 0}
_NON_WORD = re.compile(r"[^\w\s]")
_VERSION_TOKEN = re.compile(
    r"\d+(?:\.\d+)+(?P<pre>[-.]?(?:rc|a|b|alpha|beta|dev|pre|preview|nightly)\.?\d*)?\b",
    re.IGNORECASE)


def skip_release(src: dict, title: str) -> bool:
    """oss_release: 버전 번호 없는 이동 태그(stable, beta, v2)와 프리릴리스(rc, dev, b1) 건너뛰기"""
    if channel_of(src) != "oss_release":
        return False
    m = _VERSION_TOKEN.search(title)
    if not m:
        return True
    return bool(m.group("pre")) and not src.get("include_prereleases")


DUP_SIMILARITY = 92      # 정규화한 근거 문장 유사도 (0~100)
DUP_MIN_TOKENS = 6       # 너무 짧은 문장은 유사도 비교하지 않음 ("add retries" 같은 오탐 방지)


def normalize_evidence(evidence: str) -> str:
    """백포트 릴리스마다 다른 PR 번호·커밋 해시·작성자·링크·머리 표기를 지운 문장"""
    t = evidence.lower()
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)     # [텍스트](url) → 텍스트
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"\bby @[\w-]+|@[\w-]+", " ", t)
    t = re.sub(r"#\d+", " ", t)
    t = re.sub(r"\b[0-9a-f]{7,40}\b", " ", t)               # 커밋 해시
    t = re.sub(r"[^\w가-힣]+", " ", t)
    return " ".join(t.split())


def event_fingerprint(source_id: str, evidence: str) -> str:
    return make_id(source_id, "fp", normalize_evidence(evidence))


def _norm_title(t: str) -> str:
    return " ".join(_NON_WORD.sub(" ", t.lower()).split())


def _rank(tier: str) -> int:
    return TIER_RANK.get(tier, 9)


class Pipeline:
    def __init__(self, settings: Settings, db: DB | None = None,
                 analyzer: Analyzer | None = None, fetcher: Fetcher | None = None,
                 sheets: SheetsSync | None = None, resolve_dns: bool = True):
        self.s = settings
        self.db = db or DB(settings.db_path)
        self.taxonomy = load_yaml(settings.config_dir, "taxonomy.yaml")
        self.rules = load_yaml(settings.config_dir, "rules.yaml")
        self.validator = build_validator(self.taxonomy)
        self._analyzer = analyzer
        self.fetcher = fetcher or ScrapyFetcher(settings.crawler_dir, settings.user_agent,
                                                settings.scrapy_timeout_sec)
        self._sheets = sheets
        self.resolve_dns = resolve_dns
        self.run_id: int | None = None
        self._src_by_id: dict[str, dict] = {}

    # ------------------------------------------------------------------ 스케줄
    def is_due(self) -> bool:
        last = self.db.last_success_run()
        if not last or not last.get("finished_at"):
            return True
        return utcnow() - parse_iso(last["finished_at"]) >= timedelta(
            hours=self.s.run_interval_hours)

    def has_due_work(self) -> bool:
        return self.db.has_due_work()

    # ------------------------------------------------------------------ 실행
    def run(self, kind: str = "full") -> dict[str, Any]:
        self.run_id = run_id = self.db.start_run(kind)
        stats: Counter = Counter()
        failed: list[dict] = []
        warnings: list[str] = []
        guard: BudgetGuard | None = None
        status, error, attempted = "failed", None, 0
        log.info("%s run %s started", kind, run_id)

        try:
            sources = load_sources(self.s.config_dir)
            by_id = self._src_by_id = {s["id"]: s for s in sources}
            unverified = [s["id"] for s in sources if not s.get("verified")]
            if kind == "full" and unverified:
                warnings.append(f"{len(unverified)} sources not verified yet "
                                "(run app.tools.check_sources)")

            # 1) 수집 (full 만)
            watch_reqs: list[dict] = []
            if kind == "full":
                for src in sources:
                    attempted += 1
                    if src["kind"] == "page_watch":
                        req = self._watch_request(src, failed, warnings)
                        if req:
                            watch_reqs.append(req)
                    else:
                        self._collect_and_store(src, stats, failed, warnings)

            # 2) 크롤링: 페이지 감시 + DB 에 남아 있는 원문 수집 대기분
            article_reqs = self._article_requests(by_id, warnings)
            results = self.fetcher.fetch(watch_reqs + article_reqs,
                                         self.s.runs_dir / str(run_id))
            for res in results:
                src = by_id.get(res["source_id"])
                if not src:
                    continue
                try:
                    if res["purpose"] == "article":
                        self._handle_article(src, res, warnings)
                    elif res["purpose"] == "watch":
                        if self._handle_watch(src, res, failed, warnings):
                            stats["changes"] += 1
                except Exception as e:
                    log.exception("processing %s failed", res.get("req_id"))
                    self._fail(src, f"processing failed: {e!r}", failed, warnings)
            cleanup_runs(self.s.runs_dir)

            # 3) 분석
            guard = BudgetGuard(
                max_calls=self.s.max_llm_calls_per_run,
                monthly_budget=self.s.monthly_budget_usd,
                warn_ratio=self.s.budget_warn_ratio,
                month_cost_before=self.db.month_cost(),
                price_in=self.s.price_input_per_mtok,
                price_out=self.s.price_output_per_mtok,
            )
            stats["analyzed"], stats["analysis_failed"] = self._analyze_pending(
                by_id, guard, warnings)
            warnings.extend(guard.warnings)

            # 4) Sheets
            try:
                stats["synced"] = self._sync_sheets(by_id)
            except Exception as e:
                log.exception("sheets sync failed")
                warnings.append(f"sheets sync failed: {e!r}"[:300])

            status = self._run_status(kind, attempted, failed, stats, warnings)
        except Exception as e:
            log.exception("run %s failed", run_id)
            error = repr(e)[:1000]
        finally:
            self.db.finish_run(
                run_id, status=status, error=error,
                collected=stats["collected"], new_items=stats["new_items"],
                changes=stats["changes"], analyzed=stats["analyzed"],
                failed_sources=failed, warnings=warnings,
                llm_calls=guard.attempts if guard else 0,
                input_tokens=guard.input_tokens if guard else 0,
                output_tokens=guard.output_tokens if guard else 0,
                cost_usd=round(guard.cost, 6) if guard else 0,
            )
        counts = {k: stats[k] for k in ("collected", "skipped_releases", "new_items", "changes",
                                        "analyzed", "analysis_failed", "synced")}
        summary = {"run_id": run_id, "kind": kind, "status": status, **counts,
                   "failed_sources": failed, "warnings": warnings,
                   "llm_attempts": guard.attempts if guard else 0,
                   "cost_usd": round(guard.cost, 4) if guard else 0}
        log.info("run %s finished: %s", run_id, summary)
        return summary

    def _run_status(self, kind: str, attempted: int, failed: list, stats: Counter,
                    warnings: list) -> str:
        if stats["analysis_failed"] and not stats["analyzed"]:
            warnings.append(f"all {stats['analysis_failed']} analyses failed this run")
        if kind == "maintenance":
            return "success" if not stats["analysis_failed"] else "partial"
        fail_ratio = len({f["source_id"] for f in failed}) / attempted if attempted else 0
        if not failed and not stats["analysis_failed"]:
            return "success"
        if fail_ratio < FAILED_RUN_RATIO:
            return "partial"
        warnings.append(f"{fail_ratio:.0%} of sources failed: run marked failed, "
                        "collection will retry on next check")
        return "failed"

    # ------------------------------------------------------------------ 수집
    def _since(self, state: dict):
        last = parse_iso(state.get("last_success_at"))
        if last is None:
            return utcnow() - timedelta(days=self.s.backfill_days)
        return last - timedelta(hours=self.s.collect_overlap_hours)

    def _fetch_feed(self, src: dict, state: dict) -> tuple[list[RawItem], dict]:
        since, ua, dns = self._since(state), self.s.user_agent, self.resolve_dns
        if src["kind"] == "rss":
            return collect_rss(src, state, since, ua, resolve_dns=dns)
        if src["kind"] == "hf_papers":
            return collect_hf_papers(src, since, ua, self.s.hf_papers_top_n, resolve_dns=dns), {}
        if src["kind"] == "hn":
            return collect_hn(src, since, ua, self.s.hn_min_points, resolve_dns=dns), {}
        raise ValueError(f"unknown source kind: {src['kind']}")

    def _collect_and_store(self, src: dict, stats: Counter, failed: list,
                           warnings: list) -> None:
        state = self.db.get_source_state(src["id"])
        try:
            raws, new_state = self._fetch_feed(src, state)
        except Exception as e:
            self._fail(src, repr(e), failed, warnings)
            return
        kept = [r for r in raws if not skip_release(src, r.title)]
        stats["skipped_releases"] += len(raws) - len(kept)
        raws = kept
        try:
            with self.db.transaction():  # 전부 저장된 뒤에만 체크포인트 전진
                for raw in raws:
                    if self._ingest(raw, src):
                        stats["new_items"] += 1
                self.db.mark_source_success(src["id"], **new_state)
        except Exception as e:
            log.exception("store failed for %s", src["id"])
            self._fail(src, f"store failed: {e!r}", failed, warnings)
            return
        stats["collected"] += len(raws)

    def _watch_request(self, src: dict, failed: list, warnings: list) -> dict | None:
        allowed = allowed_domains_for(src)
        try:
            check_url(src["url"], allowed, resolve_dns=self.resolve_dns)
        except UnsafeUrl as e:
            self._fail(src, f"unsafe url: {e}", failed, warnings)
            return None
        return {"req_id": f"watch:{src['id']}", "purpose": "watch", "source_id": src["id"],
                "url": src["url"], "render": src.get("render", "static"),
                "selector": src.get("selector"), "allowed_domains": allowed}

    def _article_requests(self, by_id: dict, warnings: list) -> list[dict]:
        """fetch_status='pending' 인 항목 → 원문 수집 요청 (지난 실행에서 못 받은 것 포함)"""
        reqs = []
        for item in self.db.pending_fetches():
            src = by_id.get(item["source_id"])
            if not src:
                self.db.update_item(item["id"], fetch_status="failed")
                continue
            allowed = allowed_domains_for(src)
            try:
                check_url(item["url"], allowed, resolve_dns=self.resolve_dns)
            except UnsafeUrl as e:
                warnings.append(f"skipped unsafe article url ({src['id']}): {e}")
                self.db.update_item(item["id"], fetch_status="failed")
                continue
            reqs.append({"req_id": f"article:{item['id']}", "purpose": "article",
                         "item_id": item["id"], "source_id": src["id"], "url": item["url"],
                         "render": src.get("render", "static"),
                         "selector": src.get("selector"), "allowed_domains": allowed})
        return reqs

    def _fail(self, src: dict, error: str, failed: list, warnings: list) -> None:
        n = self.db.mark_source_failure(src["id"], error)
        failed.append({"source_id": src["id"], "error": error[:200], "consecutive": n})
        if n >= FAILURE_ALERT_THRESHOLD:
            warnings.append(f"source {src['id']} failed {n} times in a row")

    def _ingest(self, raw: RawItem, src: dict) -> bool:
        """새 항목을 저장했거나 공식 본문으로 재분석 대상이 됐으면 True"""
        item_id = make_id(canonical_url(raw.url))
        hn = raw.extra.get("hn_points", 0)
        fetch = "pending" if src.get("fetch_full") else None
        existing = self.db.get_item(item_id)

        if existing:
            canon_id = existing["duplicate_of"] or item_id
            self.db.link_source(canon_id, src["id"], raw.url, src["tier"], hn)
            if (existing["kind"] == "article" and not existing["duplicate_of"]
                    and _rank(src["tier"]) < _rank(existing["tier"])):
                # 같은 URL 을 커뮤니티가 먼저 올렸고 이제 공식 소스로 들어옴 → 공식 본문으로 재분석
                self.db.update_item(item_id, source_id=src["id"], tier=src["tier"],
                                    title=raw.title,
                                    content=raw.content[: self.s.max_input_chars * 2],
                                    status="new", analysis_json=None, importance=None,
                                    alert=None, notify=0, retry_count=0, synced=0,
                                    fetch_status=fetch, fetch_attempts=0)
                return True
            canon = self.db.get_item(canon_id)
            if canon and canon["status"] == "analyzed":
                self._rescore(canon)
            return False

        status = "new"
        if (src["kind"] == "hn" or src.get("keyword_filter")) and not keyword_match(
                f"{raw.title} {raw.content[:500]}", self.taxonomy.get("ai_keywords", [])):
            status = "filtered"

        dup_of = self._find_duplicate(raw, src) if status == "new" else None
        self.db.insert_item({
            "id": item_id, "source_id": raw.source_id, "kind": raw.kind, "url": raw.url,
            "title": raw.title, "content": raw.content[: self.s.max_input_chars * 2],
            "published_at": iso(raw.published_at), "tier": src["tier"], "extra": raw.extra,
            "status": "duplicate" if dup_of else status, "duplicate_of": dup_of,
            "fetch_status": fetch if status == "new" and not dup_of else None,
        })
        if not dup_of:
            self.db.link_source(item_id, src["id"], raw.url, src["tier"], hn)
            return True

        canon = self.db.get_item(dup_of)
        if _rank(src["tier"]) < _rank(canon["tier"]):
            # 더 신뢰할 수 있는 출처가 같은 사건을 다룸 → 이 글이 대표, 기존 사건은 superseded
            self.db.update_item(item_id, status="new", duplicate_of=None, fetch_status=fetch)
            self.db.link_source(item_id, src["id"], raw.url, src["tier"], hn)
            self.db.move_links(dup_of, item_id)
            self.db.update_item(dup_of, status="duplicate", duplicate_of=item_id,
                                alert="none", notify=0)
            self.db.supersede_item_events(dup_of, item_id)
            self.db._exec("UPDATE items SET duplicate_of = ? WHERE duplicate_of = ?",
                          (item_id, dup_of))
            return True

        self.db.link_source(dup_of, src["id"], raw.url, src["tier"], hn)
        if canon["status"] == "analyzed":
            self._rescore(canon)
        return True

    def _find_duplicate(self, raw: RawItem, src: dict) -> str | None:
        title = _norm_title(raw.title)
        if len(title.split()) < 4:
            return None
        for c in self.db.recent_canonical_titles(self.s.dup_window_days):
            if c["source_id"] == src["id"]:
                continue
            if fuzz.token_sort_ratio(title, _norm_title(c["title"])) >= self.s.title_dup_threshold:
                return c["id"]
        return None

    # ------------------------------------------------------------------ 크롤링 결과
    def _landed_in_allowed(self, src: dict, res: dict) -> bool:
        final = res.get("final_url") or res["url"]
        return domain_allowed(host_of(final), allowed_domains_for(src))

    def _handle_article(self, src: dict, res: dict, warnings: list) -> None:
        item = self.db.get_item(res["item_id"])
        if not item:
            return
        ok = res.get("ok") and self._landed_in_allowed(src, res)
        reason = None
        if res.get("ok") and not ok:
            reason = f"redirected outside allowed domains: {res.get('final_url')}"
            warnings.append(f"article {reason}")
        elif not ok:
            reason = f"HTTP {res.get('status')}: {res.get('error')}" if res.get("status") \
                else str(res.get("error") or "fetch failed")
        if not ok:
            n = item["fetch_attempts"] + 1
            # 실패가 쌓이면 피드 요약으로 분석 진행. 이유는 남겨서 원인 파악
            self.db.update_item(item["id"], fetch_attempts=n,
                                fetch_status="failed" if n >= MAX_FETCH_ATTEMPTS else "pending",
                                last_error=f"fetch #{n}: {reason}"[:500])
            return
        text = extract_main(res["html"], res.get("final_url"), res.get("selector"))
        fields: dict[str, Any] = {"fetch_status": "done"}
        if len(text) > len(item["content"]):
            fields["content"] = text[: self.s.max_input_chars * 2]
        self.db.update_item(item["id"], **fields)

    def _handle_watch(self, src: dict, res: dict, failed: list, warnings: list) -> bool:
        if not res.get("ok"):
            self._fail(src, res.get("error", "fetch failed"), failed, warnings)
            return False
        if not self._landed_in_allowed(src, res):
            self._fail(src, f"redirected outside allowed domains: {res.get('final_url')}",
                       failed, warnings)
            return False
        text = extract_main(res["html"], res.get("final_url"), src.get("selector"))
        ignore = src.get("ignore_patterns", [])
        h = content_hash(normalize_lines(text, ignore))
        last = self.db.last_snapshot(src["id"])

        if len(text) < MIN_SNAPSHOT_CHARS or (
                last and len(text) < len(last["content"]) * SNAPSHOT_SHRINK_RATIO):
            self._fail(src, f"suspicious snapshot ({len(text)} chars), skipped", failed, warnings)
            return False
        self.db.mark_source_success(src["id"])

        if last is None:
            self.db.insert_snapshot(src["id"], h, text)
            return False
        if last["content_hash"] == h:
            return False
        d = compute_diff(last["content"], text, ignore)

        with self.db.transaction():
            snap_id = self.db.insert_snapshot(src["id"], h, text)
            if d is None:
                return False
            item_id = make_id(src["id"], "snapshot", str(snap_id))
            self.db.insert_item({
                "id": item_id, "source_id": src["id"], "kind": "change", "url": src["url"],
                "title": f"[변경 감지] {src['name']}",
                "content": d.as_llm_input(self.s.max_input_chars),
                # 검증용 원문: 추가된 줄 + 변경 후 스냅샷. 삭제된 줄은 현재 사실이 아님
                "verify_text": "\n".join(d.added) + "\n" + text,
                "published_at": iso(utcnow()), "tier": src["tier"],
                "extra": {"added_lines": len(d.added), "removed_lines": len(d.removed),
                          "snapshot_id": snap_id, "prev_snapshot_id": last["id"]},
                "status": "new",
            })
            self.db.link_source(item_id, src["id"], src["url"], src["tier"])
        return True

    # ------------------------------------------------------------------ 분석
    @property
    def analyzer(self) -> Analyzer | None:
        if self._analyzer is None and self.s.anthropic_api_key:
            self._analyzer = ClaudeAnalyzer(self.s, self.taxonomy)
        return self._analyzer

    def _estimate(self, item: dict, src: dict) -> int:
        est = getattr(self.analyzer, "estimate_input_tokens", None)
        if est:
            return est(item, src, item["content"])
        return estimate_tokens(item["content"][: self.s.max_input_chars]) + 6000

    def _analyze_pending(self, by_id: dict, guard: BudgetGuard,
                         warnings: list) -> tuple[int, int]:
        pending = self.db.items_to_analyze()
        if not pending:
            return 0, 0
        if self.analyzer is None:
            warnings.append("ANTHROPIC_API_KEY not set: analysis skipped")
            return 0, 0

        done = failed = 0
        for idx, item in enumerate(pending):
            src = by_id.get(item["source_id"], {"name": item["source_id"], "tier": item["tier"]})
            try:
                reserve = guard.check(self._estimate(item, src), self.s.max_output_tokens)
            except BudgetExceeded as e:
                warnings.append(f"analysis paused: {e}; {len(pending) - idx} items queued")
                for rest in pending[idx:]:
                    if rest["status"] != "retry":
                        self.db.update_item(rest["id"], status="pending_budget")
                break

            usage_id = self.db.reserve_usage(self.run_id, item["id"], reserve)
            try:
                res: AnalysisResult = self.analyzer.analyze(item, src, item["content"])
            except Exception as e:
                self.db.settle_usage(usage_id, "api_error", 0, 0, 0.0)  # 응답 없음 = 과금 없음
                self._fail_item(item, e, permanent=is_permanent_error(e))
                failed += 1
                continue

            cost = guard.record(res.input_tokens, res.output_tokens)
            try:
                if res.stop_reason == "max_tokens":
                    raise OutputInvalid("response truncated (max_tokens)")
                if res.facts is None:
                    raise OutputInvalid("no tool_use block in response")
                doc = validate_facts(res.facts, self.validator)
            except OutputInvalid as e:
                self.db.settle_usage(usage_id, "invalid_output", res.input_tokens,
                                     res.output_tokens, cost)
                self._fail_item(item, e, permanent=False)
                failed += 1
                continue
            self.db.settle_usage(usage_id, "ok", res.input_tokens, res.output_tokens, cost)

            if not doc["is_ai_related"]:
                self.db.update_item(item["id"], status="irrelevant", last_error=None,
                                    analysis_json=json.dumps(doc, ensure_ascii=False))
                continue
            self._score_and_save(item, doc)
            done += 1
        return done, failed

    def _fail_item(self, item: dict, e: Exception, permanent: bool) -> None:
        n = item["retry_count"] + 1
        err = f"{type(e).__name__}: {e}"[:500]
        if permanent or n >= MAX_RETRIES:
            self.db.update_item(item["id"], status="error", retry_count=n, last_error=err)
            log.warning("analyze gave up on %s: %s", item["id"], err)
            return
        nxt = utcnow() + timedelta(minutes=RETRY_BASE_MINUTES * 2 ** (n - 1))
        self.db.update_item(item["id"], status="retry", retry_count=n,
                            next_retry_at=iso(nxt), last_error=err)

    def _score_and_save(self, item: dict, doc: dict) -> None:
        if not doc["changes"]:  # 의미 있는 변경이 없는 문서 (사소한 수정만 있는 릴리스 등)
            with self.db.transaction():
                self.db.replace_events(item["id"], [])
                self.db.update_item(item["id"], status="minor", importance=1, alert="none",
                                    notify=0, last_error=None, synced=0,
                                    analysis_json=json.dumps(doc, ensure_ascii=False))
            return
        # 제목도 출처가 쓴 원문이므로 검증 대상에 포함
        verify_text = item["title"] + "\n" + (item.get("verify_text") or item["content"])
        suspect = injection_suspect(item["title"], item["content"])
        src_stats = self.db.source_stats(item["id"])
        src = self._src_by_id.get(item["source_id"]) or {"id": item["source_id"],
                                                         "tier": item["tier"]}
        channel = channel_of(src)
        layer = doc.get("layer_primary", "other")
        changes = doc["changes"][:1] if channel == "research" else doc["changes"]  # 논문은 1개
        events = []
        for i, ch in enumerate(changes):
            checks = verify_change(ch, verify_text)
            checks["injection_suspect"] = suspect
            fields = build_fields({**ch, "layer_primary": layer}, item["tier"],
                                  src_stats["coverage"], src_stats["hn_points"], checks, channel)
            importance, applied = compute_importance(fields, self.rules)
            relevance = compute_relevance(importance, layer, self.taxonomy)
            fp_text = normalize_evidence(ch["evidence"])
            fp = make_id(item["source_id"], "fp", fp_text)
            ev = {
                "id": make_id(item["id"], "event", str(i)), "item_id": item["id"], "idx": i,
                "change_type": ch["change_type"], "breaking": int(ch["breaking"]),
                "deadline": ch["deadline"], "price_direction": ch["price_direction"],
                "summary_ko": ch["summary_ko"], "evidence": ch["evidence"],
                "checks_json": json.dumps(checks, ensure_ascii=False),
                "importance": importance, "applied_rules": ",".join(applied),
                "relevance": relevance, "fingerprint": fp, "fp_text": fp_text,
                "alert": alert_level(importance, relevance, item["tier"], checks, self.taxonomy),
            }
            dup = (self.db.find_event_by_fingerprint(fp, exclude_item=item["id"])
                   or self._similar_event(item, fp_text))
            if dup:  # 다른 릴리스에 이미 나온 같은 변경 (백포트 등) → 알림 없음
                ev.update(state="duplicate", superseded_by=dup["id"], alert="none",
                          applied_rules=ev["applied_rules"] + ",D_duplicate_event")
            events.append(ev)
        active = [e for e in events if e.get("state", "active") == "active"] or events
        with self.db.transaction():
            self.db.replace_events(item["id"], events)
            top = max(active, key=lambda e: (e["importance"], ALERT_RANK[e["alert"]]))
            self.db.update_item(
                item["id"], status="analyzed",
                analysis_json=json.dumps(doc, ensure_ascii=False),
                importance=top["importance"], applied_rules=top["applied_rules"],
                relevance=top["relevance"], alert=top["alert"],
                notify=int(any(e["alert"] in ("urgent", "normal") for e in events)),
                checks_json=top["checks_json"], coverage=src_stats["coverage"],
                synced=0, last_error=None,
            )

    def _similar_event(self, item: dict, fp_text: str) -> dict | None:
        """같은 출처에서 거의 같은 문장의 사건 (백포트 표기 차이). 짧은 문장은 비교 안 함"""
        if len(fp_text.split()) < DUP_MIN_TOKENS:
            return None
        for cand in self.db.recent_event_texts(item["source_id"], item["id"]):
            other = cand["fp_text"]
            if len(other.split()) < DUP_MIN_TOKENS:
                continue
            if fuzz.token_set_ratio(fp_text, other) >= DUP_SIMILARITY:
                return cand
        return None

    def _rescore(self, item: dict) -> None:
        doc = json.loads(item["analysis_json"] or "{}")
        if doc.get("changes"):
            self._score_and_save(item, doc)

    # ------------------------------------------------------------------ 동기화
    def _sync_sheets(self, by_id: dict) -> int:
        if self._sheets is None:
            self._sheets = SheetsSync(self.s)
        events = self.db.unsynced_events()
        if not self._sheets.enabled or not events:
            return 0
        n = self._sheets.upsert(events, {k: v["name"] for k, v in by_id.items()})
        self.db.mark_events_synced([e["id"] for e in events])
        return n
