"""Independent courier adapter interface with manual, Steadfast, and Pathao support."""

from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

import httpx


class CourierIntegrationError(RuntimeError):
    """Raised when a courier provider API rejects a shipment request."""


@dataclass(frozen=True)
class ShipmentRequest:
    """Validated shipment payload passed to a courier adapter."""

    order_id: str
    recipient_name: str
    recipient_phone: str
    recipient_address: str
    cod_amount_bdt: int


@dataclass(frozen=True)
class ShipmentResult:
    """Tracking response returned by a courier adapter."""

    provider: str
    tracking_id: str
    status: str


class CourierAdapter(Protocol):
    """Abstract interface isolating external courier providers."""

    provider_name: str

    async def create_parcel(self, request: ShipmentRequest) -> ShipmentResult:
        """Create a parcel booking with the courier and return its tracking ID."""
        ...


class ManualCourierAdapter:
    """Zero-cost local adapter generating an internal tracking ID for manual booking."""

    provider_name = "manual"

    async def create_parcel(self, request: ShipmentRequest) -> ShipmentResult:
        """Record a manual courier booking reference."""
        return ShipmentResult(
            provider=self.provider_name,
            tracking_id=f"MAN-{request.order_id}-{uuid4().hex[:6].upper()}",
            status="BOOKED_MANUAL",
        )


class SteadfastCourierAdapter:
    """Steadfast merchant API adapter (requires official API-Key & Secret-Key)."""

    provider_name = "steadfast"

    def __init__(
        self,
        *,
        api_key: str,
        secret_key: str,
        base_url: str = "https://portal.packzy.com/api/v1",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not api_key or not secret_key:
            raise ValueError("COURIER_API_KEY and COURIER_SECRET_KEY are required for Steadfast.")
        self._api_key = api_key
        self._secret_key = secret_key
        self._base_url = base_url.rstrip("/")
        self._transport = transport

    async def create_parcel(self, request: ShipmentRequest) -> ShipmentResult:
        """Submit a parcel order to Steadfast API."""
        headers = {
            "Api-Key": self._api_key,
            "Secret-Key": self._secret_key,
            "Content-Type": "application/json",
        }
        payload = {
            "invoice": request.order_id,
            "recipient_name": request.recipient_name,
            "recipient_phone": request.recipient_phone,
            "recipient_address": request.recipient_address,
            "cod_amount": request.cod_amount_bdt,
        }
        async with httpx.AsyncClient(transport=self._transport, timeout=15.0) as client:
            resp = await client.post(
                f"{self._base_url}/create_order",
                json=payload,
                headers=headers,
            )
            if resp.status_code >= 400:
                raise CourierIntegrationError(
                    f"Steadfast API error {resp.status_code}"
                )
            data = resp.json()
            consignment = data.get("consignment") or {}
            tracking_code = consignment.get("tracking_code")
            if not tracking_code:
                raise CourierIntegrationError("Steadfast response missing tracking_code.")
            return ShipmentResult(
                provider=self.provider_name,
                tracking_id=str(tracking_code),
                status="BOOKED",
            )


class PathaoCourierAdapter:
    """Pathao merchant API adapter placeholder requiring explicit OAuth/merchant setup."""

    provider_name = "pathao"

    def __init__(self, *, access_token: str, store_id: int) -> None:
        if not access_token:
            raise ValueError("Pathao access_token is required.")
        self._access_token = access_token
        self._store_id = store_id

    async def create_parcel(self, request: ShipmentRequest) -> ShipmentResult:
        raise CourierIntegrationError(
            "Pathao merchant credentials and city/zone mapping must be configured first."
        )
