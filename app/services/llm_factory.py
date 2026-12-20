"""Shared factory wiring primary Google GenAI and optional OpenAI-compatible fallback."""

from pathlib import Path
from typing import Any

from app.automation.auto_post import GeminiContentGenerator
from app.automation.comment_to_dm import GeminiCommentReplyGenerator
from app.config import Settings
from app.services.gemini_agent import (
    BUSINESS_MODE_FILE,
    GoogleGenAIBackend,
    RuleBasedMockGeminiBackend,
    build_tool_declarations,
    get_effective_launch_mode,
    load_system_instructions,
)
from app.services.image_service import GeminiImageService, MockImageService
from app.services.openai_compat import (
    FallbackAgentBackend,
    OpenAICompatAgentBackend,
    OpenAICompatClient,
)
from app.services.vision_verifier import GeminiVisionVerifier


def build_fallback_client(settings: Settings) -> OpenAICompatClient | None:
    """Create OpenAI-compatible fallback client when base URL & API key are configured."""
    if not settings.llm_fallback_base_url or not settings.llm_fallback_api_key:
        return None
    return OpenAICompatClient(
        base_url=settings.llm_fallback_base_url,
        api_key=settings.llm_fallback_api_key,
        model=settings.llm_fallback_model,
    )


def build_messenger_backend(
    settings: Settings,
    *,
    fallback_client: OpenAICompatClient | None = None,
    mode_file: Path = BUSINESS_MODE_FILE,
) -> Any:
    """Build Messenger AI backend with Google GenAI primary and optional fallback gateway."""
    resolved_fallback = (
        fallback_client if fallback_client is not None else build_fallback_client(settings)
    )
    primary = (
        GoogleGenAIBackend(
            api_key=settings.gemini_api_key,
            model=settings.gemini_model,
            launch_mode=settings.business_launch_mode,
            mode_file=mode_file,
        )
        if settings.gemini_api_key
        else None
    )
    secondary = (
        OpenAICompatAgentBackend(
            client=resolved_fallback,
            instructions_loader=load_system_instructions,
            tool_declarations_builder=build_tool_declarations,
            launch_mode=settings.business_launch_mode,
            mode_resolver=lambda: get_effective_launch_mode(
                settings.business_launch_mode, state_file=mode_file
            ),
        )
        if resolved_fallback is not None
        else None
    )
    if primary is not None and secondary is not None:
        return FallbackAgentBackend(primary=primary, fallback=secondary)
    if primary is not None:
        return primary
    if secondary is not None:
        return secondary
    return RuleBasedMockGeminiBackend()


def build_comment_generator(
    settings: Settings,
    *,
    fallback_client: OpenAICompatClient | None = None,
) -> GeminiCommentReplyGenerator | None:
    """Build Comment-to-DM reply generator when Gemini or fallback gateway is configured."""
    resolved_fallback = (
        fallback_client if fallback_client is not None else build_fallback_client(settings)
    )
    if not settings.gemini_api_key and resolved_fallback is None:
        return None
    return GeminiCommentReplyGenerator(
        api_key=settings.gemini_api_key,
        model=settings.gemini_classifier_model,
        fallback_client=resolved_fallback,
    )


def build_content_generator(
    settings: Settings,
    *,
    fallback_client: OpenAICompatClient | None = None,
) -> GeminiContentGenerator | None:
    """Build scheduled post & Reel content generator when Gemini or fallback is configured."""
    resolved_fallback = (
        fallback_client if fallback_client is not None else build_fallback_client(settings)
    )
    if not settings.gemini_api_key and resolved_fallback is None:
        return None
    return GeminiContentGenerator(
        api_key=settings.gemini_api_key,
        model=settings.gemini_classifier_model,
        fallback_client=resolved_fallback,
    )


def build_image_service(
    settings: Settings,
    *,
    fallback_client: OpenAICompatClient | None = None,
) -> GeminiImageService | MockImageService:
    """Build promotional image generator with open-source engines, Vision critic, and CC stock."""
    resolved_fallback = (
        fallback_client if fallback_client is not None else build_fallback_client(settings)
    )
    has_cf = bool(
        (settings.cloudflare_account_id and settings.cloudflare_api_token)
        or (settings.cloudflare_image_worker_url and settings.cloudflare_image_worker_key)
    )
    has_opensource = bool(
        settings.huggingface_api_token
        or settings.opensource_image_webui_url
        or settings.pollinations_enabled
        or settings.wikimedia_commons_enabled
    )
    if (
        not settings.gemini_api_key
        and not has_cf
        and not has_opensource
        and resolved_fallback is None
        and not settings.pexels_api_key
    ):
        return MockImageService()
    logo_path = Path(__file__).resolve().parent.parent.parent / "media" / "brand" / "taqwa_logo.jpg"
    verifier = (
        GeminiVisionVerifier(
            api_key=settings.gemini_api_key,
            model=settings.gemini_classifier_model,
        )
        if settings.gemini_api_key
        else None
    )
    return GeminiImageService(
        api_key=settings.gemini_api_key,
        model=settings.gemini_image_model,
        fallback_client=resolved_fallback,
        pexels_api_key=settings.pexels_api_key,
        cloudflare_account_id=settings.cloudflare_account_id,
        cloudflare_api_token=settings.cloudflare_api_token,
        cloudflare_image_worker_url=settings.cloudflare_image_worker_url,
        cloudflare_image_worker_key=settings.cloudflare_image_worker_key,
        cloudflare_image_model=settings.cloudflare_image_model,
        huggingface_api_token=settings.huggingface_api_token,
        huggingface_image_model=settings.huggingface_image_model,
        opensource_image_webui_url=settings.opensource_image_webui_url,
        pollinations_enabled=settings.pollinations_enabled,
        wikimedia_commons_enabled=settings.wikimedia_commons_enabled,
        vision_verifier=verifier,
        brand_logo_path=logo_path if logo_path.exists() else None,
    )
