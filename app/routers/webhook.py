"""Meta webhook verification and durable event ingestion endpoints."""

import hmac
import json
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db.database import get_db_session
from app.db.repository import AutomationRepository
from app.security import extract_webhook_event_ids, verify_meta_signature
from app.workers.event_worker import enqueue_webhook_event

logger = logging.getLogger(__name__)

router = APIRouter(tags=["webhook"])


@router.get("/webhook", response_class=PlainTextResponse)
async def verify_webhook(
    settings: Annotated[Settings, Depends(get_settings)],
    hub_mode: Annotated[str | None, Query(alias="hub.mode")] = None,
    hub_verify_token: Annotated[str | None, Query(alias="hub.verify_token")] = None,
    hub_challenge: Annotated[str | None, Query(alias="hub.challenge")] = None,
) -> PlainTextResponse:
    """Handle Meta webhook subscription verification challenge."""
    if (
        hub_mode == "subscribe"
        and hub_challenge is not None
        and hub_verify_token is not None
        and settings.meta_verify_token
        and hmac.compare_digest(hub_verify_token, settings.meta_verify_token)
    ):
        logger.info("Meta webhook verification succeeded.")
        return PlainTextResponse(content=hub_challenge, status_code=status.HTTP_200_OK)

    logger.warning("Meta webhook verification failed.")
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Webhook verification failed.",
    )


@router.post("/webhook")
async def receive_webhook(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    x_hub_signature_256: Annotated[str | None, Header(alias="X-Hub-Signature-256")] = None,
) -> dict[str, Any]:
    """Verify signature, persist events durably in DB, enqueue jobs, and return 200 OK."""
    raw_body = await request.body()

    if settings.enforce_webhook_signature and not verify_meta_signature(
        raw_body=raw_body,
        signature_header=x_hub_signature_256,
        app_secret=settings.meta_app_secret,
    ):
        logger.warning("Rejected webhook request due to invalid or missing signature.")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid webhook signature.",
        )

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Malformed JSON payload.",
        ) from exc

    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook payload must be a JSON object.",
        )

    repo = AutomationRepository(session)
    arq_pool = getattr(request.app.state, "arq_pool", None)
    event_ids = extract_webhook_event_ids(payload)
    canonical_payload = json.dumps(payload, ensure_ascii=False)
    object_type = payload.get("object") if isinstance(payload.get("object"), str) else None

    accepted_count = 0
    duplicate_count = 0
    queued_to_redis = 0

    for event_id in event_ids:
        is_new = await repo.record_event_and_enqueue_job(
            event_id=event_id,
            payload_json=canonical_payload,
            object_type=object_type,
            max_attempts=settings.arq_max_tries,
        )
        if not is_new:
            duplicate_count += 1
            continue

        accepted_count += 1
        try:
            if await enqueue_webhook_event(event_id, arq_pool=arq_pool):
                queued_to_redis += 1
        except Exception as exc:
            logger.warning("ARQ enqueue failed for %s; persisted in DB: %s", event_id, exc)

    response_status = "accepted" if accepted_count > 0 else "duplicate_ignored"
    logger.info(
        "Webhook persisted: object=%s accepted=%d duplicate=%d redis_queued=%d",
        object_type,
        accepted_count,
        duplicate_count,
        queued_to_redis,
    )

    return {
        "status": response_status,
        "object": object_type,
        "accepted_events": accepted_count,
        "duplicate_events": duplicate_count,
        "queued_to_redis": queued_to_redis,
    }
