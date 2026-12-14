"""Webhook signature verification, event ID extraction, and deduplication."""

import asyncio
import hashlib
import hmac
import json
from collections import OrderedDict
from typing import Any


def compute_meta_signature(raw_body: bytes, app_secret: str) -> str:
    """Compute Meta X-Hub-Signature-256 header value for a raw payload."""
    digest = hmac.new(
        key=app_secret.encode("utf-8"),
        msg=raw_body,
        digestmod=hashlib.sha256,
    ).hexdigest()
    return f"sha256={digest}"


def verify_meta_signature(
    raw_body: bytes,
    signature_header: str | None,
    app_secret: str,
) -> bool:
    """Verify Meta X-Hub-Signature-256 in constant time.

    Fails closed when app_secret or signature_header is missing or malformed.
    """
    if not app_secret or not signature_header:
        return False
    if not signature_header.startswith("sha256="):
        return False

    expected = compute_meta_signature(raw_body, app_secret)
    return hmac.compare_digest(expected, signature_header)


def _canonical_hash(data: Any) -> str:
    encoded = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def extract_webhook_event_ids(payload: dict[str, Any]) -> list[str]:
    """Extract deterministic unique event IDs from a Meta webhook payload.

    Supports Messenger (`entry[].messaging[]`) and Page Feed (`entry[].changes[]`)
    events, with a canonical SHA-256 fallback if no explicit platform ID exists.
    """
    event_ids: list[str] = []
    entries = payload.get("entry")

    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            entry_id = str(entry.get("id", "unknown"))

            messaging_items = entry.get("messaging")
            if isinstance(messaging_items, list):
                for item in messaging_items:
                    if not isinstance(item, dict):
                        continue
                    message = item.get("message")
                    postback = item.get("postback")
                    if isinstance(message, dict) and message.get("mid"):
                        event_ids.append(f"msg:{message['mid']}")
                    elif isinstance(postback, dict) and postback.get("mid"):
                        event_ids.append(f"postback:{postback['mid']}")
                    else:
                        digest = _canonical_hash({"entry": entry_id, "item": item})
                        event_ids.append(f"msg_hash:{digest}")

            changes = entry.get("changes")
            if isinstance(changes, list):
                for change in changes:
                    if not isinstance(change, dict):
                        continue
                    value = change.get("value")
                    field = change.get("field", "unknown")
                    if isinstance(value, dict) and value.get("comment_id"):
                        verb = value.get("verb", "event")
                        event_ids.append(f"comment:{value['comment_id']}:{verb}")
                    else:
                        digest = _canonical_hash(
                            {"entry": entry_id, "field": field, "change": change}
                        )
                        event_ids.append(f"change_hash:{digest}")

    if not event_ids:
        event_ids.append(f"payload_hash:{_canonical_hash(payload)}")

    # Preserve order while removing duplicates within the same batch
    return list(dict.fromkeys(event_ids))


class EventDeduplicator:
    """Async-safe bounded in-memory event deduplicator for Phase 1.

    Phase 2 upgrades event persistence to SQLite/PostgreSQL and Redis.
    """

    def __init__(self, max_entries: int = 10_000) -> None:
        self._max_entries = max_entries
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._lock = asyncio.Lock()

    async def mark_if_new(self, event_id: str) -> bool:
        """Record event_id if unseen. Returns True if new, False if duplicate."""
        async with self._lock:
            if event_id in self._seen:
                self._seen.move_to_end(event_id)
                return False
            self._seen[event_id] = None
            if len(self._seen) > self._max_entries:
                self._seen.popitem(last=False)
            return True

    async def is_seen(self, event_id: str) -> bool:
        """Check whether event_id has already been seen."""
        async with self._lock:
            return event_id in self._seen

    async def clear(self) -> None:
        """Clear all recorded event IDs."""
        async with self._lock:
            self._seen.clear()
