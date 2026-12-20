"""Application configuration loaded from environment variables."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed application configuration."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "TAQWA MASALA BAZAR Automation"
    app_env: str = "development"
    log_level: str = "INFO"

    meta_page_id: str = "248750388325614"
    meta_verify_token: str = ""
    meta_app_secret: str = ""
    enforce_webhook_signature: bool = True

    # Phase 2: Database, Redis & Background Worker
    database_url: str = "sqlite+aiosqlite:///./data/taqwa_masala.db"
    redis_url: str = "redis://127.0.0.1:6379/0"
    queue_backend: str = "arq"  # "arq" (Redis+ARQ) or "sqlite" (local fallback)
    arq_max_tries: int = 5
    arq_retry_delay_seconds: int = 10
    backup_dir: str = "./backups"

    # Phase 3: Google Sheets & Product Catalog
    google_sheets_spreadsheet_name: str = "TAQWA_MASALA_BUSINESS_DATABASE"
    google_sheets_spreadsheet_id: str = ""
    google_service_account_file: str = ""
    price_cache_ttl_seconds: int = 60

    # Phase 4: Google GenAI (Gemini) & Optional FreeLLMAPI/OpenAI-compatible Fallback
    gemini_api_key: str = ""
    gemini_model: str = "gemini-4-hydrogen"
    gemini_classifier_model: str = "gemini-3.5-flash-lite"
    gemini_image_model: str = "gemini-nano-banana-2.1"
    cloudflare_account_id: str = ""
    cloudflare_api_token: str = ""
    cloudflare_image_worker_url: str = ""
    cloudflare_image_worker_key: str = ""
    cloudflare_image_model: str = "@cf/black-forest-labs/flux-1-schnell"
    huggingface_api_token: str = ""
    huggingface_image_model: str = "black-forest-labs/FLUX.1-dev"
    opensource_image_webui_url: str = ""
    pollinations_enabled: bool = False
    wikimedia_commons_enabled: bool = True
    pexels_api_key: str = ""
    llm_fallback_base_url: str = ""
    llm_fallback_api_key: str = ""
    llm_fallback_model: str = "auto"
    business_launch_mode: str = "prelaunch"  # "prelaunch" (upcoming/pre-order) or "live"

    # Phase 6: Meta Graph API, Telegram, WhatsApp & Courier
    meta_page_access_token: str = ""
    meta_graph_api_version: str = "v26.0"
    telegram_bot_token: str = ""
    telegram_owner_chat_id: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_access_token: str = ""
    whatsapp_owner_phone: str = "8801764764129"
    courier_provider: str = "manual"
    courier_api_key: str = ""
    courier_secret_key: str = ""

    # Phase 8: Admin Dashboard & Production Security
    admin_api_key: str = ""
    rate_limit_per_minute: int = 120


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()
