"""
한 번의 실행 = 수집 → 원문/페이지 크롤링 → 변경 감지 → LLM 추출 → 검증·규칙 점수 → Sheets 동기화

v1.1 핫픽스 요약
- 수집 체크포인트는 항목 저장과 같은 트랜잭션에서만 전진 (중간 장애 시 유실 방지)
- 마지막 성공 시각보다 COLLECT_OVERLAP_HOURS 앞부터 다시 조회 (늦게 올라온 글 포착, 중복은 id 로 거름)
- 스냅샷과 변경 이벤트를 같은 트랜잭션으로 저장, 이벤트 id 는 스냅샷 id 기반 (A→B→A→B 도 감지)
- 출처는 item_sources 에 각자 보존. 비공식 분석을 공식 등급으로 승격하지 않음
  · 같은 URL 이 공식 소스로 다시 들어오면 공식 본문으로 교체해 '재분석'
  · 제목이 비슷한 공식 글이 나중에 오면 공식 글이 대표 항목이 되고 기존 항목은 중복으로 내려감
- LLM 출력은 Pydantic 검증, 실패·일시 오류는 지수 백오프로 재시도 (최대 3회)
- 호출 전 최대 비용 확인, 호출마다 비용 즉시 기록
- 알림 등급: 공식 + 검증 통과일 때만 urgent, 그 외 알림감은 review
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
from .config import Settings, load_sources, load_yaml
from .db import DB, iso, parse_iso
from .diff import compute_diff, content_hash, normalize_lines
from .llm import (AnalysisResult, Analyzer, BudgetExceeded, BudgetGuard, ClaudeAnalyzer,
                  estimate_tokens, is_permanent_error)
from .models import TIER_RANK, RawItem, canonical_url, make_id, utcnow
from .netsafe import UnsafeUrl, allowed_domains_for, check_url
from .normalize import extract_main
from .scoring import alert_level, build_fields, compute_importance, compute_relevance, \
    keyword_match
from .sheets import SheetsSync
from .validation import OutputInvalid, build_validator, injection_suspect, validate_facts, \
    verify_facts

log = logging.getLogger(__name__)

FAILURE_ALERT_THRESHOLD = 3
FAILED_RUN_RATIO = 0.5          # 이 비율 이상 소스가 실패하면 실행을 실패로 보고 30분 뒤 재시도
MIN_SNAPSHOT_CHARS = 200
SNAPSHOT_SHRINK_RATIO = 0.3
MAX_RETRIES = 3
RETRY_BASE_MINUTES = 30
_NON_WORD = re.compile(r"[^\w\s]")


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

    # ------------------------------------------------------------------ 스케줄
    def is_due(self) -> bool:
        last = self.db.last_success_run()
        if not last or not last.get("finished_at"):
            return True
        elapsed = utcnow() - parse_iso(last["finished_at"])
        return elapsed >= timedelta(hours=self.s.run_interval_hours)

    # ------------------------------------------------------------------ 실행
    def run(self) -> dict[str, Any]:
        self.run_id = run_id = self.db.start_run()
        stats: Counter = Counter()
        failed: list[dict] = []
        warnings: list[str] = []
        guard: BudgetGuard | None = None
        status, error = "failed", None
        attempted = 0
        log.info("run %s started", run_id)

        try:
            sources = load_sources(self.s.config_dir)
            by_id = {s["id"]: s for s in sources}

            # 1) 피드·API 수집 → 소스 단위 트랜잭션으로 저장 + 체크포인트
            fetch_reqs: list[dict] = []
            for src in sources:
                attempted += 1
                if src["kind"] == "page_watch":
                    req = self._watch_request(src, failed, warnings)
                    if req:
                        fetch_reqs.append(req)
                    continue
                fetch_reqs.extend(self._collect_and_store(src, stats, failed, warnings))

            # 2) Scrapy 로 한 번에 크롤링
            results = self.fetcher.fetch(fetch_reqs, self.s.runs_dir / str(run_id))
            for res in results:
                src = by_id.get(res["source_id"])
                if not src:
                    continue
                try:
                    if res["purpose"] == "article":
                        self._handle_article(res)
                    elif res["purpose"] == "watch":
                        if not res.get("ok"):
                            self._fail(src, res.get("error", "fetch failed"), failed, warnings)
                            continue
                        if self._handle_watch(src, res, warnings):
                            stats["changes"] += 1
                except Exception as e:  # 한 결과의 처리 실패가 나머지를 막지 않게
                    log.exception("processing %s failed", res.get("req_id"))
                    self._fail(src, f"processing failed: {e!r}", failed, warnings)
            cleanup_runs(self.s.runs_dir)

            # 3) LLM 추출 + 검증 + 규칙 점수
            guard = BudgetGuard(
                max_calls=self.s.max_llm_calls_per_run,
                monthly_budget=self.s.monthly_budget_usd,
                warn_ratio=self.s.budget_warn_ratio,
                month_cost_before=self.db.month_cost(),
                price_in=self.s.price_input_per_mtok,
                price_out=self.s.price_output_per_mtok,
            )
            stats["analyzed"] = self._analyze_pending(by_id, guard, warnings)
            warnings.extend(guard.warnings)

            # 4) Sheets
            try:
                stats["synced"] = self._sync_sheets(by_id)
            except Exception as e:  # 시트 장애가 실행 전체를 실패시키지 않게. 다음 실행에서 재동기화
                log.exception("sheets sync failed")
                warnings.append(f"sheets sync failed: {e!r}"[:300])

            fail_ratio = len({f["source_id"] for f in failed}) / attempted if attempted else 0
            if not failed:
                status = "success"
            elif fail_ratio < FAILED_RUN_RATIO:
                status = "partial"
            else:
                status = "failed"
                warnings.append(f"{fail_ratio:.0%} of sources failed: run marked failed, "
                                "will retry on next check")
        except Exception as e:
            log.exception("run %s failed", run_id)
            error = repr(e)[:1000]
        finally:
            self.db.finish_run(
                run_id, status=status, error=error,
                collected=stats["collected"], new_items=stats["new_items"],
                changes=stats["changes"], analyzed=stats["analyzed"],
                failed_sources=failed, warnings=warnings,
                llm_calls=guard.calls if guard else 0,
                input_tokens=guard.input_tokens if guard else 0,
                output_tokens=guard.output_tokens if guard else 0,
                cost_usd=round(guard.cost, 6) if guard else 0,
            )
        counts = {k: stats[k] for k in ("collected", "new_items", "changes", "analyzed", "synced")}
        summary = {"run_id": run_id, "status": status, **counts, "failed_sources": failed,
                   "warnings": warnings, "cost_usd": round(guard.cost, 4) if guard else 0}
        log.info("run %s finished: %s", run_id, summary)
        return summary

    # ------------------------------------------------------------------ 수집
    def _since(self, src: dict, state: dict):
        last = parse_iso(state.get("last_success_at"))
        if last is None:
            return utcnow() - timedelta(days=self.s.backfill_days)
        return last - timedelta(hours=self.s.collect_overlap_hours)

    def _fetch_feed(self, src: dict, state: dict) -> tuple[list[RawItem], dict]:
        since, ua = self._since(src, state), self.s.user_agent
        if src["kind"] == "rss":
            return collect_rss(src, state, since, ua)
        if src["kind"] == "hf_papers":
            return collect_hf_papers(src, since, ua, self.s.hf_papers_top_n), {}
        if src["kind"] == "hn":
            return collect_hn(src, since, ua, self.s.hn_min_points), {}
        raise ValueError(f"unknown source kind: {src['kind']}")

    def _collect_and_store(self, src: dict, stats: Counter, failed: list,
                           warnings: list) -> list[dict]:
        state = self.db.get_source_state(src["id"])
        try:
            raws, new_state = self._fetch_feed(src, state)
        except Exception as e:
            self._fail(src, repr(e), failed, warnings)
            return []

        new_ids: list[tuple[str, RawItem]] = []
        try:
            with self.db.transaction():  # 전부 저장된 뒤에만 체크포인트(시각·ETag) 전진
                for raw in raws:
                    item_id, needs_fetch = self._ingest(raw, src)
                    if item_id:
                        stats["new_items"] += 1
                        if needs_fetch:
                            new_ids.append((item_id, raw))
                self.db.mark_source_success(src["id"], **new_state)
        except Exception as e:
            log.exception("store failed for %s", src["id"])
            self._fail(src, f"store failed: {e!r}", failed, warnings)
            return []
        stats["collected"] += len(raws)

        reqs = []
        if src.get("fetch_full"):
            allowed = allowed_domains_for(src)
            for item_id, raw in new_ids:
                try:
                    check_url(raw.url, allowed, resolve_dns=self.resolve_dns)
                except UnsafeUrl as e:
                    warnings.append(f"skipped unsafe article url ({src['id']}): {e}")
                    continue
                reqs.append({"req_id": f"article:{item_id}", "purpose": "article",
                             "item_id": item_id, "source_id": src["id"], "url": raw.url,
                             "render": src.get("render", "static"),
                             "selector": src.get("selector"), "allowed_domains": allowed})
        return reqs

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

    def _fail(self, src: dict, error: str, failed: list, warnings: list) -> None:
        n = self.db.mark_source_failure(src["id"], error)
        failed.append({"source_id": src["id"], "error": error[:200], "consecutive": n})
        if n >= FAILURE_ALERT_THRESHOLD:
            warnings.append(f"source {src['id']} failed {n} times in a row")

    def _ingest(self, raw: RawItem, src: dict) -> tuple[str | None, bool]:
        """반환: (새로 저장한 id 또는 None, 원문 보강 크롤링이 필요한지)"""
        item_id = make_id(canonical_url(raw.url))
        hn = raw.extra.get("hn_points", 0)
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
                                    alert=None, notify=0, retry_count=0, synced=0)
                return item_id, bool(src.get("fetch_full"))
            canon = self.db.get_item(canon_id)
            if canon and canon["status"] == "analyzed":
                self._rescore(canon)  # 출처 수·HN 점수 변화 반영
            return None, False

        status = "new"
        if (src["kind"] == "hn" or src.get("keyword_filter")) and not keyword_match(
                f"{raw.title} {raw.content[:500]}", self.taxonomy.get("ai_keywords", [])):
            status = "filtered"  # LLM 호출 전 1차 필터 (비용 절감)

        dup_of = self._find_duplicate(raw, src) if status == "new" else None
        self.db.insert_item({
            "id": item_id, "source_id": raw.source_id, "kind": raw.kind, "url": raw.url,
            "title": raw.title, "content": raw.content[: self.s.max_input_chars * 2],
            "published_at": iso(raw.published_at), "tier": src["tier"], "extra": raw.extra,
            "status": "duplicate" if dup_of else status, "duplicate_of": dup_of,
        })

        if not dup_of:
            self.db.link_source(item_id, src["id"], raw.url, src["tier"], hn)
            return item_id, status == "new"

        canon = self.db.get_item(dup_of)
        if _rank(src["tier"]) < _rank(canon["tier"]):
            # 더 신뢰할 수 있는 출처가 같은 사건을 다룸 → 이 글이 대표가 되어 자기 본문으로 분석
            self.db.update_item(item_id, status="new", duplicate_of=None)
            self.db.link_source(item_id, src["id"], raw.url, src["tier"], hn)
            self.db.move_links(dup_of, item_id)
            self.db.update_item(dup_of, status="duplicate", duplicate_of=item_id,
                                alert="none", notify=0)
            self.db._exec("UPDATE items SET duplicate_of = ? WHERE duplicate_of = ?",
                          (item_id, dup_of))
            return item_id, True

        self.db.link_source(dup_of, src["id"], raw.url, src["tier"], hn)
        if canon["status"] == "analyzed":
            self._rescore(canon)
        return item_id, False

    def _find_duplicate(self, raw: RawItem, src: dict) -> str | None:
        """
        다른 출처의 같은 사건 찾기. 같은 출처끼리는 비교하지 않고(v1.0.1 vs v1.0.2 오탐 방지),
        4단어 미만 제목도 비교하지 않음("v0.6.3" 같은 릴리스명 오탐 방지).
        """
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
    def _handle_article(self, res: dict) -> None:
        if not res.get("ok"):
            log.info("article fetch failed (feed summary kept): %s", res.get("error"))
            return
        item = self.db.get_item(res["item_id"])
        if not item:
            return
        text = extract_main(res["html"], res.get("final_url"), res.get("selector"))
        if len(text) > len(item["content"]):
            self.db.update_item(item["id"], content=text[: self.s.max_input_chars * 2])

    def _handle_watch(self, src: dict, res: dict, warnings: list) -> bool:
        text = extract_main(res["html"], res.get("final_url"), src.get("selector"))
        ignore = src.get("ignore_patterns", [])
        h = content_hash(normalize_lines(text, ignore))
        last = self.db.last_snapshot(src["id"])

        # 렌더링 실패로 본문이 비었을 때 "전부 삭제됨"으로 오탐하지 않도록
        if len(text) < MIN_SNAPSHOT_CHARS or (
                last and len(text) < len(last["content"]) * SNAPSHOT_SHRINK_RATIO):
            warnings.append(f"suspicious snapshot for {src['id']} ({len(text)} chars), skipped")
            self.db.mark_source_failure(src["id"], "suspicious snapshot")
            return False
        self.db.mark_source_success(src["id"])

        if last is None:
            self.db.insert_snapshot(src["id"], h, text)  # 기준 스냅샷. 알림 없음
            return False
        if last["content_hash"] == h:
            return False
        d = compute_diff(last["content"], text, ignore)

        with self.db.transaction():  # 스냅샷과 변경 이벤트는 함께 저장되거나 함께 취소
            snap_id = self.db.insert_snapshot(src["id"], h, text)
            if d is None:
                return False
            self.db.insert_item({
                "id": make_id(src["id"], "snapshot", str(snap_id)),
                "source_id": src["id"], "kind": "change", "url": src["url"],
                "title": f"[변경 감지] {src['name']}",
                "content": d.as_llm_input(self.s.max_input_chars),
                "published_at": iso(utcnow()), "tier": src["tier"],
                "extra": {"added_lines": len(d.added), "removed_lines": len(d.removed),
                          "snapshot_id": snap_id, "prev_snapshot_id": last["id"]},
                "status": "new",
            })
            self.db.link_source(make_id(src["id"], "snapshot", str(snap_id)), src["id"],
                                src["url"], src["tier"])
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
        return estimate_tokens(item["content"][: self.s.max_input_chars]) + 1500

    def _analyze_pending(self, by_id: dict, guard: BudgetGuard, warnings: list) -> int:
        pending = self.db.items_to_analyze()
        if not pending:
            return 0
        if self.analyzer is None:
            warnings.append("ANTHROPIC_API_KEY not set: analysis skipped")
            return 0

        done = 0
        for idx, item in enumerate(pending):
            src = by_id.get(item["source_id"], {"name": item["source_id"], "tier": item["tier"]})
            try:
                guard.check(self._estimate(item, src), self.s.max_output_tokens)
            except BudgetExceeded as e:
                warnings.append(f"analysis paused: {e}; {len(pending) - idx} items queued")
                for rest in pending[idx:]:
                    if rest["status"] != "retry":
                        self.db.update_item(rest["id"], status="pending_budget")
                break

            try:
                res: AnalysisResult = self.analyzer.analyze(item, src, item["content"])
            except Exception as e:
                # 응답을 못 받은 실패는 과금되지 않음. 기록은 남김
                self.db.record_usage(self.run_id, item["id"], "api_error", 0, 0, 0.0)
                self._fail_item(item, e, permanent=is_permanent_error(e))
                continue

            cost = guard.record(res.input_tokens, res.output_tokens)
            try:
                if res.stop_reason == "max_tokens":
                    raise OutputInvalid("response truncated (max_tokens)")
                if res.facts is None:
                    raise OutputInvalid("no tool_use block in response")
                facts = validate_facts(res.facts, self.validator)
            except OutputInvalid as e:
                self.db.record_usage(self.run_id, item["id"], "invalid_output",
                                     res.input_tokens, res.output_tokens, cost)
                self._fail_item(item, e, permanent=False)
                continue
            self.db.record_usage(self.run_id, item["id"], "ok",
                                 res.input_tokens, res.output_tokens, cost)

            if not facts["is_ai_related"]:
                self.db.update_item(item["id"], status="irrelevant", last_error=None,
                                    analysis_json=json.dumps(facts, ensure_ascii=False))
                continue
            self._score_and_save(item, facts)
            done += 1
        return done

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

    def _score_and_save(self, item: dict, facts: dict, checks: dict | None = None) -> None:
        if checks is None:
            checks = verify_facts(facts, item["content"])
            checks["injection_suspect"] = injection_suspect(item["content"])
        src_stats = self.db.source_stats(item["id"])
        fields = build_fields(facts, item["tier"], src_stats["coverage"],
                              src_stats["hn_points"], checks)
        importance, applied = compute_importance(fields, self.rules)
        relevance = compute_relevance(importance, facts.get("layer_primary", "other"),
                                      self.taxonomy)
        alert = alert_level(importance, relevance, item["tier"], checks, self.taxonomy)
        self.db.update_item(
            item["id"], status="analyzed",
            analysis_json=json.dumps(facts, ensure_ascii=False),
            importance=importance, applied_rules=",".join(applied), relevance=relevance,
            alert=alert, notify=int(alert in ("urgent", "normal")),
            checks_json=json.dumps(checks), coverage=src_stats["coverage"],
            synced=0, last_error=None,
        )

    def _rescore(self, item: dict) -> None:
        facts = json.loads(item["analysis_json"] or "{}")
        if facts:
            checks = json.loads(item["checks_json"] or "{}") or None
            self._score_and_save(item, facts, checks)

    # ------------------------------------------------------------------ 동기화
    def _sync_sheets(self, by_id: dict) -> int:
        if self._sheets is None:
            self._sheets = SheetsSync(self.s)
        items = self.db.unsynced_items()
        if not self._sheets.enabled or not items:
            return 0
        n = self._sheets.upsert(items, {k: v["name"] for k, v in by_id.items()})
        self.db.mark_synced([i["id"] for i in items])
        return n
