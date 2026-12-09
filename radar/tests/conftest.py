import shutil
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "crawler"))  # Scrapy 프로젝트 패키지 (crawler.middlewares)

from app.config import Settings  # noqa: E402

TEST_SOURCES = [
    {"id": "vendor", "name": "Vendor Blog", "kind": "rss", "url": "https://vendor.example/rss",
     "track": "wide", "tier": "T1"},
    {"id": "hn", "name": "Hacker News", "kind": "hn", "url": "https://hn.example/api",
     "track": "wide", "tier": "T3"},
    {"id": "pricing", "name": "Vendor Pricing", "kind": "page_watch",
     "url": "https://vendor.example/pricing", "track": "deep", "tier": "T1", "render": "static"},
]


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    d = tmp_path / "config"
    d.mkdir()
    for name in ("taxonomy.yaml", "rules.yaml", "prompt_extract.md"):
        shutil.copy(REPO / "config" / name, d / name)
    (d / "sources.yaml").write_text(yaml.safe_dump({"sources": TEST_SOURCES}), encoding="utf-8")
    return d


@pytest.fixture
def settings(tmp_path: Path, config_dir: Path) -> Settings:
    return Settings(_env_file=None, data_dir=tmp_path / "data", config_dir=config_dir,
                    anthropic_api_key="", sheet_id="", max_llm_calls_per_run=50,
                    radar_api_token="test-token")


@pytest.fixture
def rules():
    return yaml.safe_load((REPO / "config" / "rules.yaml").read_text(encoding="utf-8"))


@pytest.fixture
def taxonomy():
    return yaml.safe_load((REPO / "config" / "taxonomy.yaml").read_text(encoding="utf-8"))
