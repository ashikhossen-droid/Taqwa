"""Tests for OpenAI-compatible FreeLLMAPI fallback gateway integration."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.automation.auto_post import GeminiContentGenerator
from app.automation.comment_to_dm import GeminiCommentReplyGenerator
from app.config import Settings
from app.db.database import create_async_engine_from_url, create_session_factory
from app.db.models import Base
from app.integrations.google_sheets import InMemorySheetsClient
from app.services.gemini_agent import (
    AgentToolkit,
    build_tool_declarations,
    load_system_instructions,
)
from app.services.llm_factory import build_messenger_backend
from app.services.openai_compat import (
    FallbackAgentBackend,
    OpenAICompatAgentBackend,
    OpenAICompatClient,
)
from app.services.sheets_sync import ProductCatalogService


class _FailingPrimaryBackend:
    async def generate_turn(self, **kwargs: Any) -> tuple[Any, str | None]:
        raise RuntimeError("429 RESOURCE_EXHAUSTED")


@pytest.mark.asyncio
async def test_fallback_agent_backend_executes_tools_when_primary_fails(tmp_path: Path) -> None:
    db_url = f"sqlite+aiosqlite:///{tmp_path}/fallback.db"
    engine = create_async_engine_from_url(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    catalog = ProductCatalogService(
        sheets_client=InMemorySheetsClient(
            initial_catalog=[
                {
                    "SKU": "OIL-1L",
                    "Product Name": "Ghani Mustard Oil",
                    "Category": "Retail",
                    "Pack Size": "1 Liter",
                    "Price": 240,
                    "Stock Status": "Available",
                }
            ]
        ),
        session_factory=session_factory,
    )
    toolkit = AgentToolkit(
        session_factory=session_factory,
        catalog_service=catalog,
        customer_id=1,
        launch_mode="prelaunch",
    )

    turn_calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer freellmapi-test-key"
        turn_calls["count"] += 1
        if turn_calls["count"] == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "get_product_price",
                                            "arguments": json.dumps({"sku": "OIL-1L"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "১ লিটার খাঁটি ঘানির সরিষার তেলের দাম ২৪০ টাকা।",
                        }
                    }
                ]
            },
        )

    client = OpenAICompatClient(
        base_url="http://127.0.0.1:31415/v1",
        api_key="freellmapi-test-key",
        model="auto",
        transport=httpx.MockTransport(handler),
    )
    secondary = OpenAICompatAgentBackend(
        client=client,
        instructions_loader=load_system_instructions,
        tool_declarations_builder=build_tool_declarations,
        launch_mode="prelaunch",
    )
    backend = FallbackAgentBackend(primary=_FailingPrimaryBackend(), fallback=secondary)

    output, interaction_id = await backend.generate_turn(
        user_message="১ লিটার তেলের দাম কত?",
        history=[],
        previous_interaction_id=None,
        toolkit=toolkit,
    )
    assert interaction_id is None
    assert "২৪০ টাকা" in output.reply_text
    assert "get_product_price" in output.tool_calls_executed
    await engine.dispose()


@pytest.mark.asyncio
async def test_comment_and_content_generators_use_fallback_gateway() -> None:
    def comment_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "public_reply": "ধন্যবাদ! ইনবক্স চেক করুন।",
                                    "private_reply": "আসসালামু আলাইকুম! ১ লিটার তেলের সম্ভাব্য দাম ২৪০ টাকা।",
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
        )

    comment_client = OpenAICompatClient(
        base_url="http://127.0.0.1:31415/v1",
        api_key="freellmapi-test-key",
        transport=httpx.MockTransport(comment_handler),
    )
    comment_gen = GeminiCommentReplyGenerator(api_key="", fallback_client=comment_client)
    pub, priv = await comment_gen.generate_replies(
        comment_text="দাম কত?",
        catalog_summary="OIL-1L: 240 BDT",
        launch_mode="prelaunch",
    )
    assert "ইনবক্স" in pub
    assert "২৪০" in priv

    def content_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": "খাঁটি ঘানির সরিষার তেল নিয়ে শীঘ্রই আসছি। #তাকওয়া_মশলা_বাজার"}}
                ]
            },
        )

    content_client = OpenAICompatClient(
        base_url="http://127.0.0.1:31415/v1",
        api_key="freellmapi-test-key",
        transport=httpx.MockTransport(content_handler),
    )
    content_gen = GeminiContentGenerator(api_key="", fallback_client=content_client)
    caption = await content_gen.generate_morning_caption(
        category="Mustard Oil Quality",
        launch_mode="prelaunch",
    )
    assert "সরিষার তেল" in caption


def test_factory_builds_fallback_wrapped_backend() -> None:
    settings = Settings(
        gemini_api_key="dummy-gemini-key",
        llm_fallback_base_url="http://127.0.0.1:31415/v1",
        llm_fallback_api_key="freellmapi-dummy",
        llm_fallback_model="auto",
    )
    backend = build_messenger_backend(settings)
    assert isinstance(backend, FallbackAgentBackend)


@pytest.mark.asyncio
async def test_image_service_falls_back_to_freellmapi_and_rotates_slots(tmp_path: Path) -> None:
    import base64

    from app.automation.auto_post import AutoPostAutomation
    from app.services.image_service import GeminiImageService
    from app.services.meta_client import MockMetaGraphClient

    fake_jpg = b"\xff\xd8\xff\xe0" + b"test-image-bytes"

    def img_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/images/generations")
        return httpx.Response(
            200,
            json={"data": [{"b64_json": base64.b64encode(fake_jpg).decode("ascii")}]},
        )

    client = OpenAICompatClient(
        base_url="http://127.0.0.1:31415/v1",
        api_key="freellmapi-test-key",
        transport=httpx.MockTransport(img_handler),
    )
    img_svc = GeminiImageService(api_key="", fallback_client=client)

    db_url = f"sqlite+aiosqlite:///{tmp_path}/img_auto.db"
    engine = create_async_engine_from_url(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    auto_post = AutoPostAutomation(
        session_factory=session_factory,
        meta_client=MockMetaGraphClient(),
        image_service=img_svc,
        media_dir=tmp_path / "gen",
        prefer_ai_images=True,
    )
    from datetime import date

    morning = await auto_post.generate_daily_posts(
        target_date=date(2026, 12, 13),
        include_reel=False,
        owner_auto_approve=True,
        notify_owner=False,
        slot="morning",
    )
    evening = await auto_post.generate_daily_posts(
        target_date=date(2026, 12, 13),
        include_reel=False,
        owner_auto_approve=True,
        notify_owner=False,
        slot="evening",
    )
    assert len(morning) == 1 and len(evening) == 1
    assert morning[0].media_path is not None and evening[0].media_path is not None
    assert morning[0].media_path != evening[0].media_path
    assert Path(morning[0].media_path).read_bytes() == fake_jpg
    assert Path(evening[0].media_path).read_bytes() == fake_jpg
    await engine.dispose()
