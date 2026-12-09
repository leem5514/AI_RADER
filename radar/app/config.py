from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # LLM
    anthropic_api_key: str = ""
    llm_model: str = "claude-haiku-5-5"
    price_input_per_mtok: float = 0.10
    price_output_per_mtok: float = 0.50

    # 비용 가드레일
    monthly_budget_usd: float = 5.0
    budget_warn_ratio: float = 0.8
    max_llm_calls_per_run: int = 300
    max_input_chars: int = 24000
    max_output_tokens: int = 700

    # 스케줄
    run_interval_hours: float = 12
    backfill_days: int = 14
    collect_overlap_hours: int = 48       # 마지막 성공보다 이만큼 앞부터 다시 조회
    min_force_interval_minutes: int = 10  # only_if_due 없이 강제 실행할 때 최소 간격

    # API
    radar_api_token: str = ""             # /run 호출에 X-Radar-Token 헤더 필수

    # 경로
    data_dir: Path = Path("/data")
    config_dir: Path = Path("/app/config")
    crawler_dir: Path = Path(__file__).resolve().parent.parent / "crawler"

    # Google Sheets
    google_service_account_file: str = "/secrets/google-sa.json"
    sheet_id: str = ""

    # 크롤링
    user_agent: str = "AIChangeRadar/0.1"
    hn_min_points: int = 100
    hf_papers_top_n: int = 10
    title_dup_threshold: int = 90
    dup_window_days: int = 3
    scrapy_timeout_sec: int = 900

    @property
    def db_path(self) -> Path:
        return self.data_dir / "radar.db"

    @property
    def runs_dir(self) -> Path:
        return self.data_dir / "runs"


@lru_cache
def get_settings() -> Settings:
    return Settings()


def load_yaml(config_dir: Path, name: str) -> dict[str, Any]:
    with open(config_dir / name, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_sources(config_dir: Path) -> list[dict[str, Any]]:
    sources = load_yaml(config_dir, "sources.yaml").get("sources", [])
    return [s for s in sources if s.get("enabled", True)]
