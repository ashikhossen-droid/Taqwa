"""Bengali Messenger AI conversation orchestrator with DB session persistence."""

import json
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import MessageLog, SessionStatus
from app.db.repository import AutomationRepository
from app.schemas.order import AgentTurnOutput
from app.services.gemini_agent import AgentToolkit, GeminiBackend
from app.services.sheets_sync import ProductCatalogService


class MessengerBotService:
    """Orchestrates incoming Messenger turns with persistent DB state and logging."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        catalog_service: ProductCatalogService,
        backend: GeminiBackend,
        launch_mode: str = "live",
        mode_file: Path | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._catalog_service = catalog_service
        self._backend = backend
        self._launch_mode = launch_mode
        self._mode_file = mode_file

    async def handle_message(
        self,
        *,
        psid: str,
        message_text: str,
        external_message_id: str | None = None,
    ) -> AgentTurnOutput:
        """Process one Messenger message and persist history, session state, and logs."""
        async with self._session_factory() as session:
            repo = AutomationRepository(session)
            customer = await repo.get_or_create_customer(psid=psid)
            cust_session = await repo.get_or_create_session(customer)

            history: list[dict[str, str]] = json.loads(cust_session.history_json or "[]")
            previous_interaction_id = cust_session.interaction_id
            customer_id = customer.id

            session.add(
                MessageLog(
                    customer_id=customer_id,
                    channel="messenger",
                    direction="inbound",
                    external_id=external_message_id,
                    content=message_text,
                )
            )
            await session.commit()

        toolkit = AgentToolkit(
            catalog_service=self._catalog_service,
            session_factory=self._session_factory,
            customer_id=customer_id,
            launch_mode=self._launch_mode,
            mode_file=self._mode_file,
        )
        turn_output, new_interaction_id = await self._backend.generate_turn(
            user_message=message_text,
            history=history,
            previous_interaction_id=previous_interaction_id,
            toolkit=toolkit,
        )

        history.append({"role": "user", "text": message_text})
        history.append({"role": "model", "text": turn_output.reply_text})
        # Keep bounded transcript in DB for fast restart recovery
        bounded_history = history[-20:]

        async with self._session_factory() as session:
            repo = AutomationRepository(session)
            customer = await repo.get_or_create_customer(psid=psid)
            cust_session = await repo.get_or_create_session(customer)
            cust_session.history_json = json.dumps(bounded_history, ensure_ascii=False)
            cust_session.interaction_id = new_interaction_id
            cust_session.last_user_msg_at = datetime.now(UTC)
            cust_session.status = (
                SessionStatus.HUMAN_HANDOFF
                if turn_output.requires_human_handoff
                else turn_output.session_status
            )
            session.add(
                MessageLog(
                    customer_id=customer_id,
                    channel="messenger",
                    direction="outbound",
                    content=turn_output.reply_text,
                )
            )
            await session.commit()

        return turn_output
