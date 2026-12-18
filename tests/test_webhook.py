"""Integration tests for health, durable webhook ingestion, and restart persistence."""

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.security import compute_meta_signature


def _make_settings(
    db_path: Path,
    *,
    verify_token: str = "taqwa-verify-secret",
    app_secret: str = "taqwa-app-secret",
    enforce_signature: bool = True,
) -> Settings:
    return Settings(
        app_env="test",
        meta_page_id="248750388325614",
        meta_verify_token=verify_token,
        meta_app_secret=app_secret,
        enforce_webhook_signature=enforce_signature,
        database_url=f"sqlite+aiosqlite:///{db_path}",
        queue_backend="sqlite",
    )


def test_health_endpoint(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path / "health.db")
    with TestClient(create_app(settings=settings)) as client:
        response = client.get("/health")
        head_health = client.head("/health")
        root_get = client.get("/")
        root_head = client.head("/")

    assert response.status_code == 200
    assert head_health.status_code == 200
    assert root_get.status_code == 200
    assert root_head.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "TAQWA MASALA BAZAR Automation",
        "environment": "test",
        "page_id": "248750388325614",
        "database": "ok",
        "redis": "disabled",
    }


def test_download_endpoints_return_attachment(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path / "dl.db")
    with TestClient(create_app(settings=settings)) as client:
        slides_resp = client.get("/download/slides")
        summary_resp = client.get("/download/summary")

    assert slides_resp.status_code == 200
    assert "attachment" in slides_resp.headers.get("content-disposition", "")
    assert "taqwa-automation-slides.html" in slides_resp.headers.get("content-disposition", "")
    assert summary_resp.status_code == 200
    assert "attachment" in summary_resp.headers.get("content-disposition", "")


def test_webhook_verification_success_and_failures(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path / "verify.db", verify_token="my-verify-token")
    with TestClient(create_app(settings=settings)) as client:
        ok_resp = client.get(
            "/webhook",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "my-verify-token",
                "hub.challenge": "1158201444",
            },
        )
        assert ok_resp.status_code == 200
        assert ok_resp.text == "1158201444"

        bad_token_resp = client.get(
            "/webhook",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "wrong-token",
                "hub.challenge": "1158201444",
            },
        )
        assert bad_token_resp.status_code == 403

        bad_mode_resp = client.get(
            "/webhook",
            params={
                "hub.mode": "unsubscribe",
                "hub.verify_token": "my-verify-token",
                "hub.challenge": "1158201444",
            },
        )
        assert bad_mode_resp.status_code == 403


def test_webhook_post_persists_across_restart_and_blocks_duplicates(tmp_path: Path) -> None:
    secret = "super-secret-key"
    db_path = tmp_path / "persist.db"
    settings = _make_settings(db_path, app_secret=secret)

    payload = {
        "object": "page",
        "entry": [
            {
                "id": "248750388325614",
                "messaging": [
                    {
                        "sender": {"id": "user-1"},
                        "message": {"mid": "mid.001", "text": "১ লিটার সরিষার তেল লাগবে"},
                    }
                ],
            }
        ],
    }
    raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    signature = compute_meta_signature(raw_body, secret)
    headers = {"Content-Type": "application/json", "X-Hub-Signature-256": signature}

    with TestClient(create_app(settings=settings)) as client1:
        first = client1.post("/webhook", content=raw_body, headers=headers)
        assert first.status_code == 200
        assert first.json() == {
            "status": "accepted",
            "object": "page",
            "accepted_events": 1,
            "duplicate_events": 0,
            "queued_to_redis": 0,
        }

    # Simulate full application restart against the same SQLite database
    with TestClient(create_app(settings=settings)) as client2:
        second = client2.post("/webhook", content=raw_body, headers=headers)
        assert second.status_code == 200
        assert second.json() == {
            "status": "duplicate_ignored",
            "object": "page",
            "accepted_events": 0,
            "duplicate_events": 1,
            "queued_to_redis": 0,
        }


def test_webhook_post_rejects_invalid_and_missing_signature(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path / "sig.db", app_secret="super-secret-key")
    raw_body = b'{"object":"page","entry":[]}'

    with TestClient(create_app(settings=settings)) as client:
        missing = client.post("/webhook", content=raw_body)
        assert missing.status_code == 403

        invalid = client.post(
            "/webhook",
            content=raw_body,
            headers={"X-Hub-Signature-256": "sha256=deadbeef"},
        )
        assert invalid.status_code == 403


def test_webhook_post_rejects_malformed_json(tmp_path: Path) -> None:
    secret = "super-secret-key"
    settings = _make_settings(tmp_path / "json.db", app_secret=secret)
    raw_body = b"{not-valid-json"
    signature = compute_meta_signature(raw_body, secret)

    with TestClient(create_app(settings=settings)) as client:
        resp = client.post(
            "/webhook",
            content=raw_body,
            headers={"X-Hub-Signature-256": signature},
        )
        assert resp.status_code == 400
