"""Optional WhatsApp Cloud API adapter for opt-in customer templates."""

from typing import Any, Protocol

import httpx


class WhatsAppIntegrationError(RuntimeError):
    """Raised when WhatsApp Cloud API returns an error."""


class WhatsAppClient(Protocol):
    """Protocol for WhatsApp Cloud API template dispatch."""

    async def send_template(
        self,
        *,
        to_phone: str,
        template_name: str,
        body_params: list[str],
    ) -> dict[str, Any]:
        """Send an approved WhatsApp template message."""
        ...


class HttpWhatsAppClient:
    """Real WhatsApp Cloud API client using httpx.AsyncClient."""

    def __init__(
        self,
        *,
        phone_number_id: str,
        access_token: str,
        api_version: str = "v26.0",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not phone_number_id or not access_token:
            raise ValueError("WHATSAPP_PHONE_NUMBER_ID and WHATSAPP_ACCESS_TOKEN are required.")
        self._url = f"https://graph.facebook.com/{api_version}/{phone_number_id}/messages"
        self._token = access_token
        self._transport = transport

    async def send_template(
        self,
        *,
        to_phone: str,
        template_name: str,
        body_params: list[str],
    ) -> dict[str, Any]:
        normalized = to_phone.lstrip("+")
        if normalized.startswith("01") and len(normalized) == 11:
            normalized = f"88{normalized}"

        payload = {
            "messaging_product": "whatsapp",
            "to": normalized,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": "bn"},
                "components": [
                    {
                        "type": "body",
                        "parameters": [{"type": "text", "text": p} for p in body_params],
                    }
                ],
            },
        }
        headers = {"Authorization": f"Bearer {self._token}"}
        async with httpx.AsyncClient(transport=self._transport, timeout=10.0) as client:
            resp = await client.post(self._url, json=payload, headers=headers)
            if resp.status_code >= 400:
                raise WhatsAppIntegrationError(
                    f"WhatsApp template send failed with status {resp.status_code}"
                )
            return resp.json()


class MockWhatsAppClient:
    """In-memory WhatsApp template recorder for local tests."""

    def __init__(self) -> None:
        self.sent_templates: list[dict[str, Any]] = []

    async def send_template(
        self,
        *,
        to_phone: str,
        template_name: str,
        body_params: list[str],
    ) -> dict[str, Any]:
        self.sent_templates.append(
            {"to_phone": to_phone, "template_name": template_name, "body_params": body_params}
        )
        return {"messages": [{"id": f"wamid.mock.{len(self.sent_templates)}"}]}
