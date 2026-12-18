"""Health check and 1-click documentation download endpoints."""

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse, HTMLResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db.database import get_db_session

router = APIRouter(tags=["health"])

DOCS_DIR = Path(__file__).resolve().parent.parent.parent / "docs"


@router.api_route("/", methods=["GET", "HEAD"])
async def root_status(
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, str]:
    """Return lightweight 200 OK status on root for HTTP/HEAD monitors."""
    return {"status": "ok", "service": settings.app_name}


@router.api_route("/health", methods=["GET", "HEAD"])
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


@router.get("/privacy-policy", response_class=HTMLResponse)
async def privacy_policy() -> HTMLResponse:
    """Serve Meta App Review & Live Mode compliant Privacy Policy page."""
    html = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Privacy Policy — TAQWA MASALA BAZAR</title>
  <style>
    body {
      font-family: system-ui, -apple-system, sans-serif;
      max-width: 780px; margin: 40px auto; padding: 0 20px;
      line-height: 1.65; color: #1f2937;
    }
    h1, h2 { color: #14532d; }
    .card {
      background: #f8fafc; border: 1px solid #e2e8f0;
      border-radius: 10px; padding: 20px; margin-top: 20px;
    }
  </style>
</head>
<body>
  <h1>Privacy Policy — TAQWA MASALA BAZAR (তাকওয়া মশলা বাজার)</h1>
  <p><strong>Effective Date:</strong> December 2026</p>
  <p>
    TAQWA MASALA BAZAR ("we", "our", "us"), located in Ishwardi, Pabna, Bangladesh,
    operates an official Facebook Page and automated Messenger customer support assistant.
  </p>
  <h2>1. Information We Collect</h2>
  <ul>
    <li>
      Public Facebook Page comments, Page-scoped Messenger IDs (PSID),
      and message text sent voluntarily to our Facebook Page.
    </li>
    <li>
      Contact details (name, phone number, delivery address) only when voluntarily
      provided by a customer for product inquiries or future orders.
    </li>
  </ul>
  <h2>2. How We Use Information</h2>
  <p>
    Information is used solely to answer product questions (Ghani Mustard Oil
    and pure spices), reply to Facebook comments and Messenger inquiries, and
    provide business updates. We never sell or share customer data with advertisers.
  </p>
  <h2>3. Data Retention &amp; Deletion</h2>
  <p>
    Customers may request deletion of their conversation logs or contact details
    at any time by messaging our Facebook Page or contacting us directly.
    See our <a href="/data-deletion">Data Deletion page</a>.
  </p>
  <div class="card">
    <h2>Contact Us</h2>
    <p><strong>Business Name:</strong> TAQWA MASALA BAZAR<br />
    <strong>Location:</strong> Ishwardi, Pabna, Bangladesh<br />
    <strong>Phone:</strong> +880 1764-764129<br />
    <strong>Facebook Page ID:</strong> 248750388325614</p>
  </div>
</body>
</html>"""
    return HTMLResponse(content=html)


@router.get("/data-deletion", response_class=HTMLResponse)
async def data_deletion() -> HTMLResponse:
    """Serve Meta User Data Deletion instructions page."""
    html = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>User Data Deletion — TAQWA MASALA BAZAR</title>
  <style>
    body {
      font-family: system-ui, -apple-system, sans-serif;
      max-width: 780px; margin: 40px auto; padding: 0 20px;
      line-height: 1.65; color: #1f2937;
    }
    h1 { color: #14532d; }
  </style>
</head>
<body>
  <h1>User Data Deletion Instructions — TAQWA MASALA BAZAR</h1>
  <p>
    To request permanent deletion of any Messenger conversation history,
    comments, or contact details stored by TAQWA MASALA BAZAR automation:
  </p>
  <ol>
    <li>
      Send a message saying <strong>"Delete my data"</strong> to the
      TAQWA MASALA BAZAR Facebook Page, or
    </li>
    <li>
      Call or message us at <strong>+880 1764-764129</strong> with your
      Facebook profile name.
    </li>
  </ol>
  <p>All requested records are deleted within 48 hours.</p>
</body>
</html>"""
    return HTMLResponse(content=html)
