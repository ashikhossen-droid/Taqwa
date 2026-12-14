"""Customer CRM and consent management service."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Consent, Customer
from app.schemas.customer import CustomerDetailsInput


class CustomerService:
    """Manages customer profiles and communication opt-in consents."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def upsert_customer_details(
        self,
        *,
        psid: str | None,
        details: CustomerDetailsInput,
        customer_type: str = "retail",
    ) -> Customer:
        """Create or update a customer profile from validated details."""
        async with self._session_factory() as session:
            customer: Customer | None = None
            if psid:
                customer = (
                    await session.execute(select(Customer).where(Customer.psid == psid))
                ).scalar_one_or_none()

            if customer is None:
                customer = Customer(
                    psid=psid,
                    name=details.customer_name,
                    phone=details.phone,
                    district=details.district,
                    upazila=details.upazila,
                    full_address=details.full_address,
                    customer_type=customer_type,
                )
                session.add(customer)
            else:
                customer.name = details.customer_name
                customer.phone = details.phone
                customer.district = details.district
                customer.upazila = details.upazila
                customer.full_address = details.full_address
                customer.customer_type = customer_type

            await session.commit()
            await session.refresh(customer)
            return customer

    async def set_consent(
        self,
        *,
        customer_id: int,
        channel: str,
        purpose: str,
        granted: bool,
    ) -> Consent:
        """Record or update explicit customer communication consent."""
        async with self._session_factory() as session:
            existing = (
                await session.execute(
                    select(Consent).where(
                        Consent.customer_id == customer_id,
                        Consent.channel == channel,
                        Consent.purpose == purpose,
                    )
                )
            ).scalar_one_or_none()
            if existing is None:
                existing = Consent(
                    customer_id=customer_id,
                    channel=channel,
                    purpose=purpose,
                    granted=granted,
                )
                session.add(existing)
            else:
                existing.granted = granted

            await session.commit()
            await session.refresh(existing)
            return existing

    async def has_consent(self, *, customer_id: int, channel: str, purpose: str) -> bool:
        """Return True only when explicit consent is recorded as granted."""
        async with self._session_factory() as session:
            consent = (
                await session.execute(
                    select(Consent).where(
                        Consent.customer_id == customer_id,
                        Consent.channel == channel,
                        Consent.purpose == purpose,
                    )
                )
            ).scalar_one_or_none()
            return bool(consent and consent.granted)
