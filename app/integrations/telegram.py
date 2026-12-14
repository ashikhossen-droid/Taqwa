"""Telegram Bot API owner notification integration."""

from pathlib import Path
from typing import Any, Protocol

import httpx


class TelegramIntegrationError(RuntimeError):
    """Raised when Telegram Bot API returns an error."""


class TelegramClient(Protocol):
    """Protocol for Telegram alert delivery."""

    async def send_message(self, text: str) -> dict[str, Any]:
        """Send an alert message to the configured owner chat."""
        ...


class HttpTelegramClient:
    """Real Telegram Bot API client using httpx.AsyncClient."""

    def __init__(
        self,
        *,
        bot_token: str,
        chat_id: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not bot_token or not chat_id:
            raise ValueError("TELEGRAM_BOT_TOKEN and TELEGRAM_OWNER_CHAT_ID are required.")
        self._bot_token = bot_token
        self._chat_id = chat_id
        self._transport = transport

    async def send_message(self, text: str) -> dict[str, Any]:
        """Send a plain-text Telegram message without exposing bot token in exceptions."""
        url = f"https://api.telegram.org/bot{self._bot_token}/sendMessage"
        async with httpx.AsyncClient(transport=self._transport, timeout=10.0) as client:
            resp = await client.post(url, json={"chat_id": self._chat_id, "text": text})
            if resp.status_code >= 400:
                raise TelegramIntegrationError(
                    f"Telegram sendMessage failed with status {resp.status_code}"
                )
            return resp.json()

    async def get_updates(
        self, *, offset: int | None = None, timeout: int = 0
    ) -> list[dict[str, Any]]:
        """Fetch incoming bot updates for owner commands."""
        url = f"https://api.telegram.org/bot{self._bot_token}/getUpdates"
        params: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            params["offset"] = offset
        async with httpx.AsyncClient(transport=self._transport, timeout=10.0) as client:
            resp = await client.get(url, params=params)
            if resp.status_code >= 400:
                raise TelegramIntegrationError(
                    f"Telegram getUpdates failed with status {resp.status_code}"
                )
            data = resp.json()
            result = data.get("result")
            return result if isinstance(result, list) else []

    async def send_photo(self, *, photo_path: Path, caption: str = "") -> dict[str, Any]:
        """Send a local image file with caption to the owner Telegram chat."""
        url = f"https://api.telegram.org/bot{self._bot_token}/sendPhoto"
        raw_bytes = photo_path.read_bytes()
        async with httpx.AsyncClient(transport=self._transport, timeout=20.0) as client:
            resp = await client.post(
                url,
                data={"chat_id": self._chat_id, "caption": caption[:1000]},
                files={"photo": (photo_path.name, raw_bytes)},
            )
            if resp.status_code >= 400:
                raise TelegramIntegrationError(
                    f"Telegram sendPhoto failed with status {resp.status_code}"
                )
            return resp.json()


class MockTelegramClient:
    """In-memory Telegram alert recorder for local tests."""

    def __init__(self) -> None:
        self.messages: list[str] = []
        self.should_fail = False

    async def send_message(self, text: str) -> dict[str, Any]:
        if self.should_fail:
            raise TelegramIntegrationError("Simulated Telegram API failure.")
        self.messages.append(text)
        return {"ok": True, "result": {"message_id": len(self.messages)}}
