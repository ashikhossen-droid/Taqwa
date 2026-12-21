"""Tests for Render readiness, Privacy Policy pages, Pexels query mapping, and growth rules."""

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import Settings
from app.db.database import normalize_database_url
from app.main import create_app
from app.services.gemini_agent import load_system_instructions
from app.services.image_service import (
    CloudflareWorkersAIImageClient,
    GeminiImageService,
    PexelsPhotoSearcher,
    apply_corner_logo_badge,
)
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


@pytest.mark.asyncio
async def test_cloudflare_image_client_and_corner_logo_badge(tmp_path: Path) -> None:
    import base64
    from io import BytesIO

    base_img = tmp_path / "product.jpg"
    logo_img = tmp_path / "logo.jpg"
    Image.new("RGB", (800, 800), color=(210, 170, 60)).save(base_img, format="JPEG")
    Image.new("RGB", (300, 300), color=(20, 120, 40)).save(logo_img, format="JPEG")

    buf = BytesIO()
    Image.new("RGB", (600, 600), color=(200, 150, 40)).save(buf, format="JPEG")
    b64_bytes = base64.b64encode(buf.getvalue()).decode("ascii")

    class _FakeResp:
        headers = {"content-type": "application/json"}

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"result": {"image": b64_bytes}}

    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=_FakeResp())):
        svc = GeminiImageService(
            cloudflare_account_id="acc-123",
            cloudflare_api_token="tok-abc",
            brand_logo_path=logo_img,
        )
        out = await svc.generate_promo_image(
            prompt="Pure mustard oil",
            output_path=tmp_path / "out.jpg",
        )

    assert out.exists()
    with Image.open(out) as rendered:
        assert rendered.size == (600, 600)
        # Top-left badge region should reflect the green logo overlay, not yellow
        corner_px = rendered.getpixel((45, 45))
        assert corner_px[1] > corner_px[0]
        # Bottom-right should keep the base warm yellow background
        bottom_px = rendered.getpixel((530, 530))
        assert bottom_px[0] > bottom_px[1]

    cf = CloudflareWorkersAIImageClient(account_id="a", api_token="t")
    assert cf._model == "@cf/black-forest-labs/flux-1-schnell"
    cf_worker = CloudflareWorkersAIImageClient(
        worker_url="https://example.workers.dev/",
        worker_key="secret-k",
    )
    assert cf_worker._worker_url == "https://example.workers.dev"
    branded_direct = apply_corner_logo_badge(
        image_path=base_img,
        logo_path=logo_img,
        output_path=tmp_path / "direct.jpg",
    )
    assert branded_direct.exists()
