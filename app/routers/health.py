"""Health check and 1-click documentation download endpoints."""

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db.database import get_db_session

router = APIRouter(tags=["health"])

DOCS_DIR = Path(__file__).resolve().parent.parent.parent / "docs"


@router.get("/health")
async def health_check(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, str]:
    """Return service, database, and queue health metadata."""
    await session.execute(text("SELECT 1"))

    if settings.queue_backend != "arq":
        redis_status = "disabled"
    elif getattr(request.app.state, "arq_pool", None) is not None:
        redis_status = "connected"
    else:
        redis_status = "unavailable_db_persisted"

    return {
        "status": "ok",
        "service": settings.app_name,
        "environment": settings.app_env,
        "page_id": settings.meta_page_id,
        "database": "ok",
        "redis": redis_status,
    }


@router.get("/download/slides")
async def download_slides() -> FileResponse:
    """Serve the interactive Bengali automation slides as a 1-click attachment download."""
    target = DOCS_DIR / "taqwa-automation-slides.html"
    if not target.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Slides file not found.",
        )
    return FileResponse(
        path=target,
        media_type="text/html; charset=utf-8",
        filename="taqwa-automation-slides.html",
    )


@router.get("/download/summary")
async def download_summary() -> FileResponse:
    """Serve the full Bengali automation architecture summary as a 1-click download."""
    target = DOCS_DIR / "taqwa-automation-summary.md"
    if not target.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Summary file not found.",
        )
    return FileResponse(
        path=target,
        media_type="text/markdown; charset=utf-8",
        filename="taqwa-automation-summary.md",
    )
