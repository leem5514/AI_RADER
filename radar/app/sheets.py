"""
Google Sheets 동기화 (upsert).
기계가 쓰는 열과 사람이 쓰는 열(판정 등)을 분리해서, 재점수로 행을 갱신해도
사람이 입력한 값은 덮어쓰지 않는다. 행은 id 열로 매번 다시 찾으므로 정렬해도 안전하다.

v1.2
- 행 단위 = 변경 사건(event). 문서 하나에서 사건이 여러 개면 행도 여러 개
- 대표 항목이 바뀌어 사건이 superseded 되면 기존 행의 '상태'를 '중복'으로 갱신 (행이 남아 헷갈리지 않게)
- 헤더가 다르고 이미 데이터가 있으면 덮어쓰지 않고 실패 (사람이 열을 바꾼 경우 보호)
"""

import json
import logging
from pathlib import Path
from typing import Any

from .config import Settings, load_yaml

log = logging.getLogger(__name__)

MACHINE_COLS = ["id", "수집일", "출처", "등급", "제목", "층", "부 층", "태그", "유형",
                "중요도", "관련도", "알림", "사건 요약", "근거", "적용 규칙", "검증", "마감일",
                "상태", "URL"]
HUMAN_COLS = ["판정", "판정 이유", "처리 상태"]
ALL_COLS = MACHINE_COLS + HUMAN_COLS
SHEET_NAME = "items"
ALERT_LABELS = {"urgent": "긴급", "normal": "일반", "review": "검토 필요", "none": ""}
CLAIM_LABELS = {"breaking": "breaking", "deprecation": "지원 종료", "security": "보안",
                "pricing": "가격"}


class SheetSchemaMismatch(Exception):
    pass


def check_text(checks: dict[str, Any]) -> str:
    problems = []
    if not checks.get("evidence_ok"):
        problems.append("근거가 원문(현재 내용)에 없음")
    if checks.get("deadline_ok") is False:
        problems.append("마감일이 근거에 없음")
    if checks.get("unsupported_claims"):
        problems.append("근거가 주장 미지원(" + ", ".join(
            CLAIM_LABELS.get(c, c) for c in checks["unsupported_claims"]) + ")")
    if checks.get("injection_suspect"):
        problems.append("인젝션 의심")
    return "OK" if not problems else "확인 필요: " + "; ".join(problems)


def event_to_row(ev: dict[str, Any], source_names: dict[str, str],
                 layer_labels: dict[str, str]) -> list[str]:
    doc = json.loads(ev.get("analysis_json") or "{}")
    checks = json.loads(ev.get("checks_json") or "{}")
    secondary = doc.get("layer_secondary", "none")
    state = ev.get("state", "active")
    superseded = state != "active"
    return [
        ev["id"],
        (ev.get("item_created_at") or ev.get("created_at") or "")[:16].replace("T", " "),
        source_names.get(ev["source_id"], ev["source_id"]),
        ev.get("tier", ""),
        ev.get("title", ""),
        layer_labels.get(doc.get("layer_primary", ""), doc.get("layer_primary", "")),
        "" if secondary == "none" else layer_labels.get(secondary, secondary),
        ", ".join(doc.get("tags", [])),
        ev.get("change_type", ""),
        str(ev.get("importance") or ""),
        str(ev.get("relevance") or ""),
        "" if superseded else ALERT_LABELS.get(ev.get("alert") or "none", ""),
        ev.get("summary_ko", ""),
        ev.get("evidence", ""),
        ev.get("applied_rules") or "",
        check_text(checks),
        ev.get("deadline", ""),
        {"superseded": f"중복 → {ev.get('superseded_by')}",
         "duplicate": f"중복 사건 → {ev.get('superseded_by')}"}.get(state, "유효"),
        ev.get("url", ""),
    ]


class SheetsSync:
    def __init__(self, settings: Settings):
        self.enabled = bool(settings.sheet_id) and Path(settings.google_service_account_file).exists()
        self.settings = settings
        if not self.enabled:
            log.warning("Sheets sync disabled (SHEET_ID or service account file missing)")
            return
        import gspread

        self._gspread = gspread
        gc = gspread.service_account(filename=settings.google_service_account_file)
        self.sh = gc.open_by_key(settings.sheet_id)

    def _worksheet(self):
        gs = self._gspread
        try:
            ws = self.sh.worksheet(SHEET_NAME)
        except gs.WorksheetNotFound:
            ws = self.sh.add_worksheet(SHEET_NAME, rows=1000, cols=len(ALL_COLS))
        header = ws.row_values(1)
        if header != ALL_COLS:
            if len(ws.col_values(1)) > 1:  # 데이터가 있으면 사람이 바꾼 헤더를 덮어쓰지 않음
                raise SheetSchemaMismatch(
                    f"sheet header differs from expected columns; fix the header or use a new "
                    f"sheet. expected={ALL_COLS} got={header}")
            ws.update(range_name="A1", values=[ALL_COLS])
        return ws

    def upsert(self, events: list[dict[str, Any]], source_names: dict[str, str]) -> int:
        if not self.enabled or not events:
            return 0
        layers = load_yaml(self.settings.config_dir, "taxonomy.yaml").get("layers", {})
        labels = {k: v.get("label", k) for k, v in layers.items()}

        ws = self._worksheet()
        row_of = {v: i + 1 for i, v in enumerate(ws.col_values(1))}
        a1 = self._gspread.utils.rowcol_to_a1
        updates, appends = [], []
        for ev in events:
            row = event_to_row(ev, source_names, labels)
            r = row_of.get(ev["id"])
            if r:
                updates.append({"range": f"A{r}:{a1(r, len(MACHINE_COLS))}", "values": [row]})
            elif ev.get("state", "active") == "active":
                appends.append(row + ["", "", "신규"])
        if updates:
            ws.batch_update(updates, value_input_option="RAW")
        if appends:
            ws.append_rows(appends, value_input_option="RAW")
        return len(events)
