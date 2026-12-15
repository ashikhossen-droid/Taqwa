"""Tests for Render readiness, Privacy Policy pages, Pexels query mapping, and growth rules."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db.database import normalize_database_url
from app.main import create_app
from app.services.gemini_agent import load_system_instructions
from app.services.image_service import PexelsPhotoSearcher
from app.services.meta_client import MockMetaGraphClient


def test_privacy_policy_and_data_deletion_pages(tmp_path: Path) -> None:
    settings = Settings(
        app_env="test",
        meta_page_id="248750388325614",
        meta_verify_token="t",
        meta_app_secret="s",
        database_url=f"sqlite+aiosqlite:///{tmp_path}/pp.db",
        queue_backend="sqlite",
    )
    with TestClient(create_app(settings=settings)) as client:
        pp = client.get("/privacy-policy")
        dd = client.get("/data-deletion")

    assert pp.status_code == 200
    assert "TAQWA MASALA BAZAR" in pp.text
    assert "/data-deletion" in pp.text
    assert dd.status_code == 200
    assert "Delete my data" in dd.text


def test_normalize_database_url_for_render_postgres() -> None:
    assert normalize_database_url("postgres://u:p@host/db") == "postgresql+asyncpg://u:p@host/db"
    assert (
        normalize_database_url("postgresql://u:p@host/db")
        == "postgresql+asyncpg://u:p@host/db"
    )
    assert (
        normalize_database_url("sqlite+aiosqlite:///./data/taqwa_masala.db")
        == "sqlite+aiosqlite:///./data/taqwa_masala.db"
    )


def test_pexels_query_derivation_and_no_order_prelaunch_rules() -> None:
    assert "turmeric" in PexelsPhotoSearcher.derive_query("fresh turmeric roots in wooden bowl")
    assert "mustard" in PexelsPhotoSearcher.derive_query("traditional ghani mustard oil")
    instructions = load_system_instructions("prelaunch")
    assert "অর্ডার বা প্রি-অর্ডার নেওয়া হচ্ছে না" in instructions
    assert "কয়েক মাস" not in instructions
    assert "৫-৬ মাস" not in instructions


@pytest.mark.asyncio
async def test_mock_meta_page_engagement_insights() -> None:
    mock = MockMetaGraphClient()
    mock.mock_page_insights = {  # type: ignore[attr-defined]
        "summary_text": "- (লাইক: 15, কমেন্ট: 5, শেয়ার: 2) খাঁটি ঘানির তেল",
        "top_posts": [{"id": "1", "likes": 15, "comments": 5, "shares": 2}],
    }
    res = await mock.fetch_page_engagement_insights(post_limit=5)
    assert "খাঁটি ঘানির তেল" in res["summary_text"]
