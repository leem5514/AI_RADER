"""
Google Sheets 동기화 (upsert).
기계가 쓰는 열과 사람이 쓰는 열(판정 등)을 분리해서, 재점수로 행을 갱신해도
사람이 입력한 값은 덮어쓰지 않는다.
"""

import json
import logging
from pathlib import Path
from typing import Any

from .config import Settings, load_yaml

log = logging.getLogger(__name__)

MACHINE_COLS = ["id", "수집일", "출처", "등급", "제목", "층", "부 층", "태그", "유형",
                "중요도", "관련도", "알림", "요약", "근거", "적용 규칙", "검증", "마감일", "URL"]
HUMAN_COLS = ["판정", "판정 이유", "처리 상태"]
ALL_COLS = MACHINE_COLS + HUMAN_COLS
SHEET_NAME = "items"
ALERT_LABELS = {"urgent": "긴급", "normal": "일반", "review": "검토 필요", "none": ""}


def item_to_row(item: dict[str, Any], source_names: dict[str, str],
                layer_labels: dict[str, str]) -> list[str]:
    facts = json.loads(item.get("analysis_json") or "{}")
    checks = json.loads(item.get("checks_json") or "{}")
    problems = []
    if not checks.get("evidence_ok"):
        problems.append("근거 불일치")
    if checks.get("deadline_ok") is False:
        problems.append("마감일 불일치")
    if checks.get("injection_suspect"):
        problems.append("인젝션 의심")
    check_txt = "OK" if not problems else "확인 필요: " + ", ".join(problems)
    secondary = facts.get("layer_secondary", "none")
    return [
        item["id"],
        (item.get("created_at") or "")[:16].replace("T", " "),
        source_names.get(item["source_id"], item["source_id"]),
        item.get("tier", ""),
        item.get("title", ""),
        layer_labels.get(facts.get("layer_primary", ""), facts.get("layer_primary", "")),
        "" if secondary == "none" else layer_labels.get(secondary, secondary),
        ", ".join(facts.get("tags", [])),
        facts.get("change_type", ""),
        str(item.get("importance") or ""),
        str(item.get("relevance") or ""),
        ALERT_LABELS.get(item.get("alert") or "none", ""),
        facts.get("summary_ko", ""),
        "\n".join(facts.get("evidence", [])),
        item.get("applied_rules") or "",
        check_txt,
        facts.get("deadline", ""),
        item.get("url", ""),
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
        if ws.row_values(1) != ALL_COLS:
            ws.update(range_name="A1", values=[ALL_COLS])
        return ws

    def upsert(self, items: list[dict[str, Any]], source_names: dict[str, str]) -> int:
        if not self.enabled or not items:
            return 0
        layers = load_yaml(self.settings.config_dir, "taxonomy.yaml").get("layers", {})
        labels = {k: v.get("label", k) for k, v in layers.items()}

        ws = self._worksheet()
        row_of = {v: i + 1 for i, v in enumerate(ws.col_values(1))}
        a1 = self._gspread.utils.rowcol_to_a1
        updates, appends = [], []
        for item in items:
            row = item_to_row(item, source_names, labels)
            r = row_of.get(item["id"])
            if r:
                updates.append({"range": f"A{r}:{a1(r, len(MACHINE_COLS))}", "values": [row]})
            else:
                appends.append(row + ["", "", "신규"])
        if updates:
            ws.batch_update(updates, value_input_option="RAW")
        if appends:
            ws.append_rows(appends, value_input_option="RAW")
        return len(items)
