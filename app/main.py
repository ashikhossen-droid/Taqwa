"""FastAPI application entrypoint for TAQWA MASALA BAZAR automation."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings
from fastapi import FastAPI

from app.config import Settings, get_settings
from app.db.database import create_async_engine_from_url, create_session_factory
from app.db.models import Base
from app.routers import admin, health, webhook

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    init_tables: bool = True,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    resolved_settings = settings or get_settings()

    logging.basicConfig(
        level=getattr(logging, resolved_settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        engine = create_async_engine_from_url(resolved_settings.database_url)
        if init_tables:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

        application.state.engine = engine
        application.state.session_factory = create_session_factory(engine)
        application.state.arq_pool = None

        if resolved_settings.queue_backend == "arq":
            try:
                redis_settings = RedisSettings.from_dsn(resolved_settings.redis_url)
                arq_pool: ArqRedis = await create_pool(redis_settings)
                await arq_pool.ping()
                application.state.arq_pool = arq_pool
            except Exception as exc:
                logger.warning(
                    "Redis/ARQ unavailable (%s); events remain durably persisted in DB.",
                    exc,
                )

        try:
            yield
        finally:
            arq_pool_obj: ArqRedis | None = application.state.arq_pool
            if arq_pool_obj is not None:
                await arq_pool_obj.aclose()
            await engine.dispose()

    application = FastAPI(
        title=resolved_settings.app_name,
        version="0.2.0",
        lifespan=lifespan,
    )

    if settings is not None:
        application.dependency_overrides[get_settings] = lambda: resolved_settings

    application.include_router(health.router)
    application.include_router(webhook.router)
    application.include_router(admin.router)
    return application


app = create_app()
