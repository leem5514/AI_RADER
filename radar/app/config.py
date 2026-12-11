from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # LLM
    anthropic_api_key: str = ""
    llm_model: str = "claude-haiku-5-5"
    price_input_per_mtok: float = Field(0.10, gt=0)
    price_output_per_mtok: float = Field(0.50, gt=0)

    # 비용 가드레일
    monthly_budget_usd: float = Field(5.0, gt=0, le=1000)
    budget_warn_ratio: float = Field(0.8, gt=0, le=1)
    max_llm_calls_per_run: int = Field(300, ge=1, le=5000)
    max_input_chars: int = Field(24000, ge=1000, le=200000)
    max_output_tokens: int = Field(1500, ge=200, le=8000)

    # 스케줄
    run_interval_hours: float = Field(12, gt=0)
    backfill_days: int = Field(14, ge=0, le=90)
    collect_overlap_hours: int = Field(48, ge=0, le=24 * 14)  # 마지막 성공보다 이만큼 앞부터 재조회
    min_force_interval_minutes: int = Field(10, ge=0)  # 강제 실행 최소 간격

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


def channel_of(source: dict) -> str:
    """v1.3: 점수 규칙용 출처 성격. 명시가 없으면 kind·tier 로 추정"""
    if source.get("channel"):
        return source["channel"]
    kind, url = source.get("kind"), source.get("url", "")
    if kind == "page_watch":
        return "vendor_docs"
    if kind == "hn" or source.get("tier") == "T3":
        return "community"
    if kind == "hf_papers":
        return "research"
    if "github.com" in url and url.endswith("releases.atom"):
        return "oss_release"
    return "vendor_blog"
