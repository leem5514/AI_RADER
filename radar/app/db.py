"""SQLite 저장소. 운영 데이터의 원본은 여기, Google Sheets 는 사람이 보는 화면.

v1.1
- transaction(): 여러 쓰기를 하나로 묶음 (수집 체크포인트 + 항목 저장, 스냅샷 + 변경 이벤트)
- item_sources: 사건 하나에 여러 출처를 각자 보존 (등급 승격 없음)
- llm_usage: 호출마다 즉시 기록 → 프로세스가 죽어도 비용이 사라지지 않음
- 재시도 컬럼, 경량 마이그레이션

v1.2
- events: 문서 하나에서 나온 변경 사건들 (1:N). 알림·Sheets 행의 단위
- items.verify_text: 사실 검증용 원문 (변경 감지에서는 추가된 줄 + 변경 후 스냅샷, 삭제 줄 제외)
- items.fetch_status: 원문 수집 상태를 DB 에 남겨 중단돼도 이어서 처리
- runs.kind: full(수집 포함) / maintenance(분석·재시도·동기화만)
- llm_usage: 호출 전 'reserved' 행으로 예상 비용을 먼저 기록하고, 응답 후 실제 값으로 정산
- 기동 시 'running' 으로 남은 실행을 interrupted 로 정리, v1.0 실행 비용을 llm_usage 로 이관
"""

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from .models import utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_state (
    source_id            TEXT PRIMARY KEY,
    etag                 TEXT,
    modified             TEXT,
    last_success_at      TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_error           TEXT
);

CREATE TABLE IF NOT EXISTS items (
    id            TEXT PRIMARY KEY,
    source_id     TEXT NOT NULL,             -- 이 항목 본문의 출처
    kind          TEXT NOT NULL CHECK (kind IN ('article', 'change')),
    url           TEXT NOT NULL,
    title         TEXT NOT NULL,
    content       TEXT NOT NULL DEFAULT '',
    published_at  TEXT,
    created_at    TEXT NOT NULL,
    tier          TEXT NOT NULL CHECK (tier IN ('T1', 'T2', 'T3')),  -- 본문 출처의 등급 (승격 없음)
    coverage      INTEGER NOT NULL DEFAULT 1,
    duplicate_of  TEXT,
    extra_json    TEXT NOT NULL DEFAULT '{}',
    status        TEXT NOT NULL DEFAULT 'new',
        -- new | analyzed | irrelevant | filtered | duplicate | pending_budget | retry | error
    analysis_json TEXT,
    importance    INTEGER,
    applied_rules TEXT,
    relevance     REAL,
    notify        INTEGER NOT NULL DEFAULT 0,
    alert         TEXT,                      -- urgent | normal | review | none
    checks_json   TEXT,
    synced        INTEGER NOT NULL DEFAULT 0,
    retry_count   INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    last_error    TEXT
);
CREATE INDEX IF NOT EXISTS idx_items_status  ON items(status);
CREATE INDEX IF NOT EXISTS idx_items_created ON items(created_at);

CREATE TABLE IF NOT EXISTS item_sources (
    item_id   TEXT NOT NULL,
    source_id TEXT NOT NULL,
    url       TEXT NOT NULL,
    tier      TEXT NOT NULL,
    hn_points INTEGER NOT NULL DEFAULT 0,
    seen_at   TEXT NOT NULL,
    PRIMARY KEY (item_id, source_id)
);

CREATE TABLE IF NOT EXISTS snapshots (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id    TEXT NOT NULL,
    fetched_at   TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    content      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snap_source ON snapshots(source_id, id);

CREATE TABLE IF NOT EXISTS runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at     TEXT NOT NULL,
    finished_at    TEXT,
    status         TEXT NOT NULL DEFAULT 'running',  -- running | success | partial | failed
    collected      INTEGER DEFAULT 0,
    new_items      INTEGER DEFAULT 0,
    changes        INTEGER DEFAULT 0,
    analyzed       INTEGER DEFAULT 0,
    failed_sources TEXT DEFAULT '[]',
    llm_calls      INTEGER DEFAULT 0,
    input_tokens   INTEGER DEFAULT 0,
    output_tokens  INTEGER DEFAULT 0,
    cost_usd       REAL DEFAULT 0,
    warnings       TEXT DEFAULT '[]',
    error          TEXT
);

CREATE TABLE IF NOT EXISTS llm_usage (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER,
    item_id       TEXT,
    at            TEXT NOT NULL,
    status        TEXT NOT NULL,   -- reserved | ok | invalid_output | api_error | migrated
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd      REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_usage_at ON llm_usage(at);

CREATE TABLE IF NOT EXISTS events (
    id              TEXT PRIMARY KEY,
    item_id         TEXT NOT NULL,
    idx             INTEGER NOT NULL,
    change_type     TEXT NOT NULL,
    breaking        INTEGER NOT NULL DEFAULT 0,
    deadline        TEXT NOT NULL DEFAULT '',
    price_direction TEXT NOT NULL DEFAULT 'none',
    summary_ko      TEXT NOT NULL,
    evidence        TEXT NOT NULL,
    checks_json     TEXT NOT NULL DEFAULT '{}',
    importance      INTEGER,
    applied_rules   TEXT,
    relevance       REAL,
    alert           TEXT,                    -- urgent | normal | review | none
    state           TEXT NOT NULL DEFAULT 'active',  -- active | superseded | duplicate
    superseded_by   TEXT,
    synced          INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_item ON events(item_id);
"""

# v1.0 → v1.1 에서 items 에 추가된 컬럼 (기존 DB 자동 보강)
ITEM_MIGRATIONS = {
    "alert": "TEXT",
    "retry_count": "INTEGER NOT NULL DEFAULT 0",
    "next_retry_at": "TEXT",
    "last_error": "TEXT",
    "verify_text": "TEXT",
    "fetch_status": "TEXT",          # NULL(불필요) | pending | done | failed
    "fetch_attempts": "INTEGER NOT NULL DEFAULT 0",
}
RUN_MIGRATIONS = {"kind": "TEXT NOT NULL DEFAULT 'full'"}
EVENT_MIGRATIONS = {"fingerprint": "TEXT",   # v1.3: 같은 변경이 여러 릴리스에 반복될 때 한 번만
                    "fp_text": "TEXT"}       # v1.3.1: 유사도 비교용 정규화 근거 문장
MAX_FETCH_ATTEMPTS = 3

KEEP_SNAPSHOTS = 5


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def parse_iso(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._tx_depth = 0
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        for table, cols in (("items", ITEM_MIGRATIONS), ("runs", RUN_MIGRATIONS),
                            ("events", EVENT_MIGRATIONS)):
            have = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for col, ddl in cols.items():
                if col not in have:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        # v1.0 → v1.1+: 실행 단위로만 남아 있던 비용을 llm_usage 로 이관 (월 예산 계산 누락 방지)
        if not self.conn.execute("SELECT 1 FROM llm_usage LIMIT 1").fetchone():
            self.conn.execute(
                "INSERT INTO llm_usage (run_id, at, status, input_tokens, output_tokens, cost_usd) "
                "SELECT id, started_at, 'migrated', input_tokens, output_tokens, cost_usd "
                "FROM runs WHERE cost_usd > 0")
        # 이전 프로세스가 죽으면서 남긴 '실행 중' 기록 정리
        self.conn.execute("UPDATE runs SET status = 'failed', error = 'interrupted' "
                          "WHERE status = 'running'")
        # v1.1 이하 기존 항목도 출처 연결 보강
        self.conn.execute(
            "INSERT OR IGNORE INTO item_sources (item_id, source_id, url, tier, hn_points, seen_at) "
            "SELECT id, source_id, url, tier, 0, created_at FROM items WHERE duplicate_of IS NULL")

    # ---------- 트랜잭션 ----------
    @contextmanager
    def transaction(self) -> Iterator[None]:
        """블록 안의 모든 쓰기가 함께 반영되거나 함께 취소된다. 중첩 가능."""
        with self._lock:
            outer = self._tx_depth == 0
            if outer:
                self.conn.execute("BEGIN IMMEDIATE")
            self._tx_depth += 1
            try:
                yield
            except BaseException:
                self._tx_depth -= 1
                if outer:
                    self.conn.execute("ROLLBACK")
                raise
            else:
                self._tx_depth -= 1
                if outer:
                    self.conn.execute("COMMIT")

    # ---------- 공통 ----------
    def _exec(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, params)  # autocommit (트랜잭션 밖), 안에서는 COMMIT 대기

    def _all(self, sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def _one(self, sql: str, params: tuple | dict = ()) -> dict[str, Any] | None:
        rows = self._all(sql, params)
        return rows[0] if rows else None

    def _update(self, table: str, key: str, key_val: Any, fields: dict[str, Any]) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = :{k}" for k in fields)
        self._exec(f"UPDATE {table} SET {cols} WHERE {key} = :_key", {**fields, "_key": key_val})

    # ---------- source_state ----------
    def get_source_state(self, source_id: str) -> dict[str, Any]:
        self._exec("INSERT OR IGNORE INTO source_state (source_id) VALUES (?)", (source_id,))
        return self._one("SELECT * FROM source_state WHERE source_id = ?", (source_id,))

    def mark_source_success(self, source_id: str, **state: Any) -> None:
        self.get_source_state(source_id)
        self._update("source_state", "source_id", source_id, {
            **state,
            "last_success_at": iso(utcnow()),
            "consecutive_failures": 0,
            "last_error": None,
        })

    def mark_source_failure(self, source_id: str, error: str) -> int:
        st = self.get_source_state(source_id)
        n = st["consecutive_failures"] + 1
        self._update("source_state", "source_id", source_id,
                     {"consecutive_failures": n, "last_error": error[:500]})
        return n

    def all_source_states(self) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM source_state ORDER BY source_id")

    # ---------- items ----------
    def get_item(self, item_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM items WHERE id = ?", (item_id,))

    def insert_item(self, item: dict[str, Any]) -> None:
        item = {**item}
        item.setdefault("created_at", iso(utcnow()))
        item["extra_json"] = json.dumps(item.pop("extra", {}) or {}, ensure_ascii=False)
        cols = ", ".join(item)
        vals = ", ".join(f":{k}" for k in item)
        self._exec(f"INSERT INTO items ({cols}) VALUES ({vals})", item)

    def update_item(self, item_id: str, **fields: Any) -> None:
        self._update("items", "id", item_id, fields)

    def recent_canonical_titles(self, days: int) -> list[dict[str, Any]]:
        since = iso(utcnow() - timedelta(days=days))
        return self._all(
            "SELECT id, source_id, title, tier FROM items "
            "WHERE duplicate_of IS NULL AND kind = 'article' "
            "AND status NOT IN ('filtered', 'irrelevant') AND created_at >= ?", (since,))

    def items_by_status(self, *statuses: str, limit: int = 1000) -> list[dict[str, Any]]:
        marks = ",".join("?" for _ in statuses)
        return self._all(
            f"SELECT * FROM items WHERE status IN ({marks}) ORDER BY created_at LIMIT ?",
            (*statuses, limit))

    def items_to_analyze(self, limit: int = 1000) -> list[dict[str, Any]]:
        now = iso(utcnow())
        return self._all(
            "SELECT * FROM items WHERE (fetch_status IS NULL OR fetch_status != 'pending') AND ("
            "status IN ('new', 'pending_budget') OR (status = 'retry' AND next_retry_at <= ?)) "
            # 호출 상한에 걸려도 중요한 것부터: 페이지 변경 > T1 > T2 > T3, 같은 등급은 오래된 순
            "ORDER BY CASE kind WHEN 'change' THEN 0 ELSE 1 END, "
            "CASE tier WHEN 'T1' THEN 0 WHEN 'T2' THEN 1 ELSE 2 END, created_at LIMIT ?",
            (now, limit))

    def pending_fetches(self, limit: int = 200) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM items WHERE fetch_status = 'pending' "
                         "ORDER BY created_at LIMIT ?", (limit,))

    def has_due_work(self) -> bool:
        """수집 시점이 아니어도 처리할 일이 있는가 (분석 대기·재시도·원문 수집·미동기화)"""
        return bool(self.items_to_analyze(limit=1) or self.pending_fetches(limit=1)
                    or self.unsynced_events())

    # ---------- events ----------
    def replace_events(self, item_id: str, events: list[dict[str, Any]]) -> None:
        """재분석 시 이전 사건은 superseded 로 남기고(시트 행 정리용) 새 사건을 넣는다"""
        with self.transaction():
            new_ids = {e["id"] for e in events}
            for old in self._all("SELECT id FROM events WHERE item_id = ? AND state = 'active'",
                                 (item_id,)):
                if old["id"] not in new_ids:
                    self.update_event(old["id"], state="superseded", superseded_by=item_id,
                                      alert="none", synced=0)
            for e in events:
                e = {**e, "created_at": e.get("created_at") or iso(utcnow()),
                     "state": e.get("state", "active"), "superseded_by": e.get("superseded_by"),
                     "synced": 0}
                cols = ", ".join(e)
                vals = ", ".join(f":{k}" for k in e)
                updates = ", ".join(f"{k} = excluded.{k}" for k in e if k not in ("id", "created_at"))
                self._exec(f"INSERT INTO events ({cols}) VALUES ({vals}) "
                           f"ON CONFLICT(id) DO UPDATE SET {updates}", e)

    def update_event(self, event_id: str, **fields: Any) -> None:
        self._update("events", "id", event_id, fields)

    def events_of(self, item_id: str, active_only: bool = True) -> list[dict[str, Any]]:
        cond = "AND state = 'active'" if active_only else ""
        return self._all(f"SELECT * FROM events WHERE item_id = ? {cond} ORDER BY idx", (item_id,))

    def find_event_by_fingerprint(self, fingerprint: str, exclude_item: str,
                                  days: int = 60) -> dict[str, Any] | None:
        since = iso(utcnow() - timedelta(days=days))
        return self._one(
            "SELECT * FROM events WHERE fingerprint = ? AND item_id != ? AND state = 'active' "
            "AND created_at >= ? ORDER BY created_at LIMIT 1", (fingerprint, exclude_item, since))

    def recent_event_texts(self, source_id: str, exclude_item: str,
                           days: int = 60) -> list[dict[str, Any]]:
        since = iso(utcnow() - timedelta(days=days))
        return self._all(
            "SELECT e.id, e.fp_text FROM events e JOIN items i ON i.id = e.item_id "
            "WHERE i.source_id = ? AND e.item_id != ? AND e.state = 'active' "
            "AND e.fp_text IS NOT NULL AND e.created_at >= ?", (source_id, exclude_item, since))

    def supersede_item_events(self, item_id: str, by_item: str) -> None:
        self._exec("UPDATE events SET state = 'superseded', superseded_by = ?, alert = 'none', "
                   "synced = 0 WHERE item_id = ? AND state = 'active'", (by_item, item_id))

    def unsynced_events(self) -> list[dict[str, Any]]:
        return self._all(
            "SELECT e.*, i.source_id, i.tier, i.title, i.url, i.analysis_json, i.created_at AS "
            "item_created_at FROM events e JOIN items i ON i.id = e.item_id "
            "WHERE e.synced = 0 ORDER BY e.created_at, e.idx")

    def mark_events_synced(self, ids: list[str]) -> None:
        with self.transaction():
            for i in ids:
                self.update_event(i, synced=1)

    # ---------- item_sources ----------
    def link_source(self, item_id: str, source_id: str, url: str, tier: str,
                    hn_points: int = 0) -> None:
        """같은 출처가 다시 보이면 점수만 갱신 (HN 점수 상승 반영)"""
        self._exec(
            "INSERT INTO item_sources (item_id, source_id, url, tier, hn_points, seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(item_id, source_id) DO UPDATE SET "
            "hn_points = MAX(hn_points, excluded.hn_points), seen_at = excluded.seen_at",
            (item_id, source_id, url, tier, hn_points or 0, iso(utcnow())))

    def move_links(self, from_item: str, to_item: str) -> None:
        for row in self._all("SELECT * FROM item_sources WHERE item_id = ?", (from_item,)):
            self.link_source(to_item, row["source_id"], row["url"], row["tier"], row["hn_points"])
        self._exec("DELETE FROM item_sources WHERE item_id = ?", (from_item,))

    def source_stats(self, item_id: str) -> dict[str, Any]:
        row = self._one(
            "SELECT COUNT(*) AS coverage, COALESCE(MAX(hn_points), 0) AS hn_points "
            "FROM item_sources WHERE item_id = ?", (item_id,))
        return {"coverage": max(1, row["coverage"]), "hn_points": row["hn_points"]}

    def item_source_ids(self, item_id: str) -> list[str]:
        return [r["source_id"] for r in
                self._all("SELECT source_id FROM item_sources WHERE item_id = ?", (item_id,))]

    # ---------- snapshots ----------
    def last_snapshot(self, source_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM snapshots WHERE source_id = ? ORDER BY id DESC LIMIT 1",
                         (source_id,))

    def insert_snapshot(self, source_id: str, content_hash: str, content: str) -> int:
        snap_id = self._exec(
            "INSERT INTO snapshots (source_id, fetched_at, content_hash, content) "
            "VALUES (?, ?, ?, ?)", (source_id, iso(utcnow()), content_hash, content)).lastrowid
        self._exec(
            "DELETE FROM snapshots WHERE source_id = ? AND id NOT IN ("
            "SELECT id FROM snapshots WHERE source_id = ? ORDER BY id DESC LIMIT ?)",
            (source_id, source_id, KEEP_SNAPSHOTS))
        return snap_id

    # ---------- runs ----------
    def start_run(self, kind: str = "full") -> int:
        return self._exec("INSERT INTO runs (started_at, kind) VALUES (?, ?)",
                          (iso(utcnow()), kind)).lastrowid

    def finish_run(self, run_id: int, **fields: Any) -> None:
        for k in ("failed_sources", "warnings"):
            if k in fields and not isinstance(fields[k], str):
                fields[k] = json.dumps(fields[k], ensure_ascii=False)
        self._update("runs", "id", run_id, {**fields, "finished_at": iso(utcnow())})

    def last_success_run(self) -> dict[str, Any] | None:
        """수집 주기 판단용: 수집을 포함한(full) 실행만 센다"""
        return self._one("SELECT * FROM runs WHERE status IN ('success', 'partial') "
                         "AND kind = 'full' ORDER BY id DESC LIMIT 1")

    def latest_run(self) -> dict[str, Any] | None:
        return self._one("SELECT * FROM runs ORDER BY id DESC LIMIT 1")

    # ---------- llm_usage ----------
    def reserve_usage(self, run_id: int | None, item_id: str | None, est_cost: float) -> int:
        """호출 '전'에 예상 최대 비용을 기록. 응답 전에 프로세스가 죽어도 이 금액은 예산에 남는다"""
        return self._exec(
            "INSERT INTO llm_usage (run_id, item_id, at, status, cost_usd) "
            "VALUES (?, ?, ?, 'reserved', ?)",
            (run_id, item_id, iso(utcnow()), est_cost)).lastrowid

    def settle_usage(self, usage_id: int, status: str, input_tokens: int, output_tokens: int,
                     cost_usd: float) -> None:
        self._update("llm_usage", "id", usage_id, {
            "status": status, "input_tokens": input_tokens, "output_tokens": output_tokens,
            "cost_usd": cost_usd})

    def month_cost(self) -> float:
        month_prefix = utcnow().strftime("%Y-%m")
        row = self._one("SELECT COALESCE(SUM(cost_usd), 0) AS c FROM llm_usage WHERE at LIKE ?",
                        (f"{month_prefix}%",))
        return float(row["c"]) if row else 0.0

    def ping(self) -> bool:
        return self._one("SELECT 1 AS ok") is not None
