"""Tests for Bangladesh crop seasonality, Vision mismatch rejection, and open-source providers."""

import base64
from datetime import date
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from app.automation.auto_post import AutoPostAutomation
from app.db.database import create_async_engine_from_url, create_session_factory
from app.db.models import Base
from app.integrations.telegram import MockTelegramClient
from app.services.gemini_agent import load_system_instructions
from app.services.image_service import (
    GeminiImageService,
    HuggingFaceDiffusersClient,
    OpenSourceWebUIImageClient,
    WikimediaCommonsPhotoSearcher,
)
from app.services.meta_client import MockMetaGraphClient
from app.services.notification_service import NotificationService
from app.services.seasonal_calendar import (
    get_bangladesh_season_context,
    pick_seasonal_theme,
)
from app.services.vision_verifier import ImageVerificationResult


def test_december_seasonality_forbids_premature_mustard_harvest_and_morning_in_evening() -> None:
    dec20_morning = get_bangladesh_season_context(date(2026, 12, 20), slot="morning")
    assert dec20_morning.bengali_month == "পৌষ"
    assert dec20_morning.season_name_bn == "শীতকাল"
    assert "হলুদ সরিষা ফুল" in dec20_morning.mustard_stage_bn
    assert "মাঠ থেকে পাকা সরিষা তুলে আনলাম" in dec20_morning.forbidden_claims_bn

    dec20_evening = get_bangladesh_season_context(date(2026, 12, 20), slot="evening")
    evening_theme = pick_seasonal_theme(dec20_evening, slot="evening")
    assert evening_theme.slot_group in {"evening", "any"}
    assert "সকালের" not in evening_theme.story_focus_bn

    feb25_harvest = get_bangladesh_season_context(date(2026, 2, 25), slot="morning")
    assert feb25_harvest.bengali_month == "ফাল্গুন"
    assert "ফাল্গুন" in feb25_harvest.mustard_stage_bn

    instructions = load_system_instructions("prelaunch")
    assert "তাকওয়া মশলা বাজার" in instructions
    assert "ফাল্গুন" in instructions


@pytest.mark.asyncio
async def test_vision_verifier_rejects_wrong_crop_and_grounds_caption(tmp_path: Path) -> None:
    buf = BytesIO()
    Image.new("RGB", (600, 600), color=(210, 175, 65)).save(buf, format="JPEG")
    b64_img = base64.b64encode(buf.getvalue()).decode("ascii")

    class _FakeResp:
        headers = {"content-type": "application/json"}

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"result": {"image": b64_img}, "images": [b64_img]}

    class _RejectFirstAcceptSecondVerifier:
        def __init__(self) -> None:
            self.calls = 0

        async def verify_image(
            self,
            *,
            image_path: Path,
            intended_subject_en: str,
            seasonal_note_bn: str = "",
        ) -> ImageVerificationResult:
            self.calls += 1
            if self.calls == 1:
                return ImageVerificationResult(
                    is_acceptable=False,
                    matches_intended_subject=False,
                    wrong_crop_detected=True,
                    rejection_reason="Generated wheat/fenugreek seeds instead of mustard.",
                    accurate_visual_summary_bn="",
                )
            return ImageVerificationResult(
                is_acceptable=True,
                matches_intended_subject=True,
                wrong_crop_detected=False,
                rejection_reason="",
                accurate_visual_summary_bn="মাঠে ফোটা হলুদ সরিষা ফুল ও পরিষ্কার আকাশ।",
                visible_items_en=("yellow mustard flowers", "green field"),
            )

    verifier = _RejectFirstAcceptSecondVerifier()
    logo = tmp_path / "logo.jpg"
    Image.new("RGB", (200, 200), color=(20, 120, 40)).save(logo, format="JPEG")

    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=_FakeResp())):
        svc = GeminiImageService(
            opensource_image_webui_url="http://localhost:7860",
            cloudflare_account_id="cf-acc",
            cloudflare_api_token="cf-tok",
            wikimedia_commons_enabled=False,
            vision_verifier=verifier,
            brand_logo_path=logo,
        )

        class _CapturingContentGen:
            def __init__(self) -> None:
                self.last_visual_grounding: str | None = None
                self.last_seasonal_context: str | None = None

            async def generate_morning_caption(
                self,
                *,
                category: str,
                launch_mode: str,
                slot: str = "morning",
                recent_captions: list[str] | None = None,
                photo_focus: str | None = None,
                page_insights_summary: str | None = None,
                topic_hint: str | None = None,
                visual_grounding: str | None = None,
                seasonal_context: str | None = None,
            ) -> str:
                self.last_visual_grounding = visual_grounding
                self.last_seasonal_context = seasonal_context
                return "মাঠে এখন হলুদ সরিষা ফুল—খুব শীঘ্রই আসছি আমরা!"

            async def generate_afternoon_reel(
                self, *, topic_seed: int, launch_mode: str, page_insights_summary: str | None = None
            ) -> str:
                return "রিলস স্ক্রিপ্ট"

        engine = create_async_engine_from_url(f"sqlite+aiosqlite:///{tmp_path}/vis.db")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_factory = create_session_factory(engine)

        cgen = _CapturingContentGen()
        auto_post = AutoPostAutomation(
            session_factory=session_factory,
            meta_client=MockMetaGraphClient(),
            notification_service=NotificationService(
                telegram_client=MockTelegramClient(), session_factory=session_factory
            ),
            content_generator=cgen,
            image_service=svc,
            media_dir=tmp_path / "media",
            prefer_ai_images=True,
        )
        created = await auto_post.generate_daily_posts(
            target_date=date(2026, 12, 20),
            launch_mode="prelaunch",
            include_reel=False,
            owner_auto_approve=True,
            notify_owner=False,
            slot="morning",
        )
        assert len(created) == 1
        assert verifier.calls == 2  # Rejected first hallucination, accepted second provider
        assert cgen.last_visual_grounding == "মাঠে ফোটা হলুদ সরিষা ফুল ও পরিষ্কার আকাশ।"
        assert cgen.last_seasonal_context is not None and "পৌষ" in cgen.last_seasonal_context

        await engine.dispose()

    assert "Mustard field Bangladesh" in WikimediaCommonsPhotoSearcher.derive_query(
        "blooming mustard flower field"
    )
    hf = HuggingFaceDiffusersClient(api_token="hf_test")
    assert hf._model == "black-forest-labs/FLUX.1-dev"
    webui = OpenSourceWebUIImageClient(base_url="http://127.0.0.1:7860/")
    assert webui._base_url == "http://127.0.0.1:7860"

    # Foreign/Indian label JSON flag strictly rejects candidate images
    from app.services.vision_verifier import _parse_vision_json

    bad_label = _parse_vision_json(
        '{"is_acceptable": true, "matches_intended_subject": true, '
        '"wrong_crop_detected": false, "has_foreign_or_printed_label": true, '
        '"rejection_reason": "Bottle shows Indian Devanagari label", '
        '"visible_items_en": ["bottle"], "accurate_visual_summary_bn": "..."}'
    )
    assert bad_label.has_foreign_or_printed_label is True
    assert bad_label.is_acceptable is False

    # Kitchen/spice themes should not inject mustard flower field stories into caption prompts
    dec20_ev = get_bangladesh_season_context(date(2026, 12, 20), slot="evening")
    non_field_block = dec20_ev.to_prompt_block(include_crop_field_story=False)
    assert "হলুদ সরিষা ফুল" not in non_field_block
    assert "ছবিতে মাঠ বা সরিষা ফুল না থাকলে" in non_field_block
