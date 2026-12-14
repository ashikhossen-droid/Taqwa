"""Unit tests for Meta signature verification, event ID extraction, and deduplication."""

import pytest

from app.security import (
    EventDeduplicator,
    compute_meta_signature,
    extract_webhook_event_ids,
    verify_meta_signature,
)


def test_verify_meta_signature_valid_utf8_payload() -> None:
    secret = "test-app-secret"
    raw_body = '{"text":"১ লিটার সরিষার তেলের দাম কত?"}'.encode()
    header = compute_meta_signature(raw_body, secret)

    assert verify_meta_signature(raw_body, header, secret) is True


def test_verify_meta_signature_rejects_invalid_or_missing() -> None:
    secret = "test-app-secret"
    raw_body = b'{"entry":[]}'
    valid_header = compute_meta_signature(raw_body, secret)

    assert verify_meta_signature(raw_body, None, secret) is False
    assert verify_meta_signature(raw_body, "", secret) is False
    assert verify_meta_signature(raw_body, "sha1=abc", secret) is False
    assert verify_meta_signature(raw_body, valid_header + "0", secret) is False
    assert verify_meta_signature(b'{"entry":[1]}', valid_header, secret) is False
    # Fail closed if app secret is missing
    assert verify_meta_signature(raw_body, valid_header, "") is False


def test_extract_webhook_event_ids_messenger_and_comments() -> None:
    payload = {
        "object": "page",
        "entry": [
            {
                "id": "248750388325614",
                "messaging": [
                    {"message": {"mid": "m_12345", "text": "দাম কত?"}},
                    {"postback": {"mid": "p_67890", "payload": "ORDER_OIL"}},
                ],
                "changes": [
                    {
                        "field": "feed",
                        "value": {"item": "comment", "comment_id": "c_111", "verb": "add"},
                    }
                ],
            }
        ],
    }

    ids = extract_webhook_event_ids(payload)
    assert ids == ["msg:m_12345", "postback:p_67890", "comment:c_111:add"]


@pytest.mark.asyncio
async def test_event_deduplicator_detects_duplicates_and_bounds_size() -> None:
    dedup = EventDeduplicator(max_entries=2)

    assert await dedup.mark_if_new("evt-1") is True
    assert await dedup.mark_if_new("evt-1") is False
    assert await dedup.is_seen("evt-1") is True

    assert await dedup.mark_if_new("evt-2") is True
    assert await dedup.mark_if_new("evt-3") is True
    # evt-1 was evicted when evt-3 exceeded max_entries=2
    assert await dedup.is_seen("evt-1") is False
    assert await dedup.is_seen("evt-2") is True
    assert await dedup.is_seen("evt-3") is True
