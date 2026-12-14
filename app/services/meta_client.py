"""Async Meta Graph API client with 24h window and Private Reply guards."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import httpx

logger = logging.getLogger(__name__)


class MetaAPIError(RuntimeError):
    """Raised when Meta Graph API rejects a request or policy check fails."""


class MetaClient(Protocol):
    """Protocol for Meta Graph API operations."""

    async def send_messenger_message(
        self,
        *,
        psid: str,
        text: str,
        last_user_msg_at: datetime | None,
    ) -> dict[str, Any]:
        """Send a standard Messenger reply within the 24-hour window."""
        ...

    async def reply_to_comment(self, *, comment_id: str, text: str) -> dict[str, Any]:
        """Post a public reply to a Facebook Page comment."""
        ...

    async def send_private_reply(
        self,
        *,
        comment_id: str,
        text: str,
        comment_created_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Send one permitted Private Reply to a comment within 7 days."""
        ...

    async def publish_page_post(
        self,
        *,
        caption: str,
        image_url: str | None = None,
        media_path: str | None = None,
    ) -> dict[str, Any]:
        """Publish a post, photo, or video to the Facebook Page feed."""
        ...

    async def fetch_recent_comments(
        self, *, post_limit: int = 5, comment_limit: int = 10
    ) -> list[dict[str, Any]]:
        """Fetch recent comments across latest Page posts as normalized feed-change dicts."""
        ...


def _validate_24h_window(last_user_msg_at: datetime | None) -> None:
    if last_user_msg_at is None:
        raise MetaAPIError("Cannot send standard Messenger message without user interaction.")
    aware = (
        last_user_msg_at.replace(tzinfo=UTC)
        if last_user_msg_at.tzinfo is None
        else last_user_msg_at
    )
    if datetime.now(UTC) - aware > timedelta(hours=24):
        raise MetaAPIError("24-hour Messenger standard messaging window has expired.")


def _validate_private_reply_window(comment_created_at: datetime | None) -> None:
    if comment_created_at is None:
        return
    aware = (
        comment_created_at.replace(tzinfo=UTC)
        if comment_created_at.tzinfo is None
        else comment_created_at
    )
    if datetime.now(UTC) - aware > timedelta(days=7):
        raise MetaAPIError("Private Reply window (7 days from comment) has expired.")


class HttpMetaGraphClient:
    """Real Meta Graph API client using httpx.AsyncClient and retry backoff."""

    def __init__(
        self,
        *,
        page_id: str,
        page_access_token: str,
        api_version: str = "v26.0",
        transport: httpx.AsyncBaseTransport | None = None,
        max_retries: int = 3,
    ) -> None:
        if not page_access_token:
            raise ValueError("META_PAGE_ACCESS_TOKEN is required.")
        self._page_id = page_id
        self._token = page_access_token
        self._base_url = f"https://graph.facebook.com/{api_version}"
        self._transport = transport
        self._max_retries = max_retries
        self._private_replied_comments: set[str] = set()

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._base_url}/{path.lstrip('/')}"
        headers = {"Authorization": f"Bearer {self._token}"}

        async with httpx.AsyncClient(transport=self._transport, timeout=15.0) as client:
            for attempt in range(self._max_retries):
                resp = await client.post(url, json=payload, headers=headers)
                if resp.status_code in {429, 500, 502, 503, 504} and attempt < (
                    self._max_retries - 1
                ):
                    await asyncio.sleep(0.2 * (2**attempt))
                    continue
                if resp.status_code >= 400:
                    # Never include token in raised error messages
                    raise MetaAPIError(
                        f"Meta Graph API error {resp.status_code} on /{path}: {resp.text[:300]}"
                    )
                return resp.json()
        raise MetaAPIError(f"Meta Graph API retries exhausted on /{path}")

    async def send_messenger_message(
        self,
        *,
        psid: str,
        text: str,
        last_user_msg_at: datetime | None,
    ) -> dict[str, Any]:
        """Send a Messenger text response within the 24-hour messaging window."""
        _validate_24h_window(last_user_msg_at)
        return await self._post(
            f"{self._page_id}/messages",
            {
                "messaging_type": "RESPONSE",
                "recipient": {"id": psid},
                "message": {"text": text},
            },
        )

    async def reply_to_comment(self, *, comment_id: str, text: str) -> dict[str, Any]:
        """Post a public reply beneath a Facebook comment."""
        return await self._post(f"{comment_id}/comments", {"message": text})

    async def send_private_reply(
        self,
        *,
        comment_id: str,
        text: str,
        comment_created_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Send one permitted Private Reply within 7 days of comment creation."""
        _validate_private_reply_window(comment_created_at)
        if comment_id in self._private_replied_comments:
            raise MetaAPIError(f"Private reply already sent for comment {comment_id}.")
        result = await self._post(
            f"{self._page_id}/messages",
            {
                "recipient": {"comment_id": comment_id},
                "message": {"text": text},
            },
        )
        self._private_replied_comments.add(comment_id)
        return result

    async def _post_multipart(
        self, path: str, data: dict[str, Any], file_field: str, file_path: Path
    ) -> dict[str, Any]:
        url = f"{self._base_url}/{path.lstrip('/')}"
        headers = {"Authorization": f"Bearer {self._token}"}
        raw_bytes = file_path.read_bytes()
        files = {file_field: (file_path.name, raw_bytes)}
        async with httpx.AsyncClient(transport=self._transport, timeout=30.0) as client:
            resp = await client.post(url, data=data, files=files, headers=headers)
            if resp.status_code >= 400:
                raise MetaAPIError(
                    f"Meta Graph API error {resp.status_code} on /{path}: {resp.text[:300]}"
                )
            return resp.json()

    async def publish_page_post(
        self,
        *,
        caption: str,
        image_url: str | None = None,
        media_path: str | None = None,
    ) -> dict[str, Any]:
        """Publish a feed post, photo post, or video Reel to the Facebook Page."""
        if media_path:
            local_file = Path(media_path)
            if local_file.exists():
                suffix = local_file.suffix.lower()
                if suffix in {".mp4", ".mov"}:
                    return await self._post_multipart(
                        f"{self._page_id}/videos",
                        {"description": caption},
                        "source",
                        local_file,
                    )
                if suffix in {".png", ".jpg", ".jpeg", ".webp"}:
                    return await self._post_multipart(
                        f"{self._page_id}/photos",
                        {"caption": caption},
                        "source",
                        local_file,
                    )
        if image_url:
            return await self._post(
                f"{self._page_id}/photos",
                {"caption": caption, "url": image_url},
            )
        return await self._post(f"{self._page_id}/feed", {"message": caption})

    async def fetch_recent_comments(
        self, *, post_limit: int = 5, comment_limit: int = 10
    ) -> list[dict[str, Any]]:
        """Fetch recent Page post comments as normalized feed-change payloads."""
        url = f"{self._base_url}/{self._page_id}/posts"
        headers = {"Authorization": f"Bearer {self._token}"}
        params = {
            "fields": f"id,comments.limit({comment_limit}){{id,message,from,created_time}}",
            "limit": str(post_limit),
        }
        async with httpx.AsyncClient(transport=self._transport, timeout=15.0) as client:
            resp = await client.get(url, params=params, headers=headers)
            if resp.status_code >= 400:
                raise MetaAPIError(
                    f"Meta Graph API error {resp.status_code} on /{self._page_id}/posts: "
                    f"{resp.text[:300]}"
                )
            data = resp.json().get("data") or []

        results: list[dict[str, Any]] = []
        for post in data:
            comments = ((post.get("comments") or {}).get("data")) or []
            for c in comments:
                cid = str(c.get("id", "")).strip()
                msg = str(c.get("message", "")).strip()
                if not cid or not msg:
                    continue
                raw_ts = c.get("created_time")
                created_epoch: int | None = None
                if isinstance(raw_ts, str):
                    try:
                        created_epoch = int(datetime.fromisoformat(raw_ts).timestamp())
                    except ValueError:
                        created_epoch = None
                results.append(
                    {
                        "item": "comment",
                        "verb": "add",
                        "comment_id": cid,
                        "from": c.get("from") or {},
                        "message": msg,
                        "created_time": created_epoch,
                    }
                )
        return results

    async def fetch_page_engagement_insights(self, *, post_limit: int = 10) -> dict[str, Any]:
        """Analyze recent Page posts by reactions, comments, and shares for growth optimization."""
        url = f"{self._base_url}/{self._page_id}/posts"
        params = {
            "fields": "id,message,created_time,likes.summary(true),comments.summary(true),shares",
            "limit": post_limit,
        }
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.get(url, params=params, headers=self._headers())
            if resp.status_code >= 400:
                return {"summary_text": "", "top_posts": []}
            posts = resp.json().get("data") or []
        except Exception:
            return {"summary_text": "", "top_posts": []}

        scored: list[dict[str, Any]] = []
        for p in posts:
            msg = str(p.get("message", "")).strip()
            likes = int(((p.get("likes") or {}).get("summary") or {}).get("total_count") or 0)
            comments = int(((p.get("comments") or {}).get("summary") or {}).get("total_count") or 0)
            shares = int((p.get("shares") or {}).get("count") or 0)
            score = likes + (comments * 3) + (shares * 4)
            scored.append(
                {
                    "id": str(p.get("id", "")),
                    "snippet": msg[:120],
                    "likes": likes,
                    "comments": comments,
                    "shares": shares,
                    "score": score,
                }
            )
        scored.sort(key=lambda item: int(item["score"]), reverse=True)
        top = scored[:3]
        lines = [
            f"- (লাইক: {p['likes']}, কমেন্ট: {p['comments']}, শেয়ার: {p['shares']}) {p['snippet']}"
            for p in top
            if p["snippet"]
        ]
        return {"summary_text": "\n".join(lines), "top_posts": top}


class MockMetaGraphClient:
    """In-memory Meta Graph API mock enforcing identical platform constraints."""

    def __init__(self) -> None:
        self.sent_messages: list[dict[str, Any]] = []
        self.comment_replies: list[dict[str, Any]] = []
        self.private_replies: list[dict[str, Any]] = []
        self.published_posts: list[dict[str, Any]] = []
        self._private_replied_comments: set[str] = set()
        self.should_fail = False

    async def send_messenger_message(
        self,
        *,
        psid: str,
        text: str,
        last_user_msg_at: datetime | None,
    ) -> dict[str, Any]:
        if self.should_fail:
            raise MetaAPIError("Simulated Meta Send API outage.")
        _validate_24h_window(last_user_msg_at)
        msg_id = f"m_mock_{len(self.sent_messages) + 1}"
        self.sent_messages.append({"psid": psid, "text": text, "message_id": msg_id})
        return {"recipient_id": psid, "message_id": msg_id}

    async def reply_to_comment(self, *, comment_id: str, text: str) -> dict[str, Any]:
        if self.should_fail:
            raise MetaAPIError("Simulated Meta Comment API outage.")
        reply_id = f"c_mock_{len(self.comment_replies) + 1}"
        self.comment_replies.append({"comment_id": comment_id, "text": text, "id": reply_id})
        return {"id": reply_id}

    async def send_private_reply(
        self,
        *,
        comment_id: str,
        text: str,
        comment_created_at: datetime | None = None,
    ) -> dict[str, Any]:
        if self.should_fail:
            raise MetaAPIError("Simulated Meta Private Reply API outage.")
        _validate_private_reply_window(comment_created_at)
        if comment_id in self._private_replied_comments:
            raise MetaAPIError(f"Private reply already sent for comment {comment_id}.")
        self._private_replied_comments.add(comment_id)
        msg_id = f"pr_mock_{len(self.private_replies) + 1}"
        self.private_replies.append({"comment_id": comment_id, "text": text, "message_id": msg_id})
        return {"message_id": msg_id}

    async def publish_page_post(
        self,
        *,
        caption: str,
        image_url: str | None = None,
        media_path: str | None = None,
    ) -> dict[str, Any]:
        if self.should_fail:
            raise MetaAPIError("Simulated Meta Page Publish outage.")
        post_id = f"248750388325614_{len(self.published_posts) + 1}"
        self.published_posts.append(
            {
                "id": post_id,
                "caption": caption,
                "image_url": image_url,
                "media_path": media_path,
            }
        )
        return {"id": post_id}

    async def fetch_recent_comments(
        self, *, post_limit: int = 5, comment_limit: int = 10
    ) -> list[dict[str, Any]]:
        """Return queued mock comments for local tests."""
        return list(getattr(self, "mock_recent_comments", []))

    async def fetch_page_engagement_insights(self, *, post_limit: int = 10) -> dict[str, Any]:
        """Return optional mock page engagement insights for local tests."""
        return dict(getattr(self, "mock_page_insights", {"summary_text": "", "top_posts": []}))
