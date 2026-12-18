"""Facebook Comment-to-Messenger automation honoring Meta Private Reply limits."""

import asyncio
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from google import genai
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import AuditLog
from app.services.gemini_agent import get_effective_launch_mode
from app.services.meta_client import MetaAPIError, MetaClient
from app.services.owner_preferences import format_owner_instructions_block, get_owner_preferences
from app.services.sheets_sync import ProductCatalogService

logger = logging.getLogger(__name__)

INQUIRY_KEYWORDS = (
    "দাম",
    "কত",
    "লিটার",
    "অর্ডার",
    "লাগবে",
    "পাইকারি",
    "পাইকারী",
    "তেল",
    "মশলা",
    "হলুদ",
    "মরিচ",
    "বিস্তারিত",
    "price",
    "order",
    "oil",
    "details",
)


class CommentReplyGenerator(Protocol):
    """Protocol for generating comment-specific public + Private Reply pairs."""

    async def generate_replies(
        self,
        *,
        comment_text: str,
        catalog_summary: str,
        launch_mode: str,
    ) -> tuple[str, str]:
        """Return (public_reply, private_reply) tailored to the exact comment."""
        ...


class GeminiCommentReplyGenerator:
    """Uses Gemini Flash Lite (with optional OpenAI-compatible fallback) to answer comments."""

    def __init__(
        self,
        *,
        api_key: str = "",
        model: str = "gemini-3.5-flash-lite",
        fallback_client: Any = None,
    ) -> None:
        if not api_key and fallback_client is None:
            raise ValueError("Either api_key or fallback_client is required.")
        self._client = genai.Client(api_key=api_key) if api_key else None
        self._model = model
        self._fallback_client = fallback_client

    @staticmethod
    def _parse_reply_json(raw: str) -> tuple[str, str]:
        cleaned = raw.strip()
        if "```" in cleaned:
            cleaned = cleaned.split("```")[1]
            if cleaned.startswith("json"):
                cleaned = cleaned[4:]
            cleaned = cleaned.strip()
        data = json.loads(cleaned)
        pub = str(data.get("public_reply", "")).strip()
        priv = str(data.get("private_reply", "")).strip()
        if not pub or not priv:
            raise ValueError("Missing public_reply or private_reply in AI response.")
        return pub, priv

    def _ask_sync(self, prompt: str) -> tuple[str, str]:
        if self._client is None:
            raise RuntimeError("Primary Gemini client is not configured.")
        interaction = self._client.interactions.create(model=self._model, input=prompt)
        raw = str(getattr(interaction, "output_text", "") or "")
        return self._parse_reply_json(raw)

    async def generate_replies(
        self,
        *,
        comment_text: str,
        catalog_summary: str,
        launch_mode: str,
    ) -> tuple[str, str]:
        mode_rule = (
            "বর্তমান অবস্থা: প্রি-লঞ্চ (এখনো বিক্রি বা অর্ডার নেওয়া শুরু হয়নি—আমরা খুব শীঘ্রই আসছি; "
            "কখনোই 'কয় মাস পর' বা অর্ডার নেওয়ার কথা বলবে না। শুধু সাধারণ মানুষের মতো আন্তরিকভাবে "
            "আলোচনা করো, সম্ভাব্য দাম জানতে চাইলে রেফারেন্স হিসেবে বলো, আর অবশ্যই জানাও যে "
            "তাদের মতামত আমাদের কাছে অনেক গুরুত্বপূর্ণ)।"
            if launch_mode == "prelaunch"
            else "বর্তমান অবস্থা: লাইভ স্টক (নিয়মিত অর্ডার ও ডেলিভারি চালু)।"
        )
        owner_notes = format_owner_instructions_block()
        prefs = get_owner_preferences()
        rl = prefs.get("reply_length", "normal")
        if rl == "short":
            json_guide = (
                '{"public_reply": "অত্যন্ত সংক্ষিপ্ত ১ লাইনের (৮-১৫ শব্দ) মানবিক উত্তর", '
                '"private_reply": "সংক্ষিপ্ত ১-২ লাইনের সরাসরি উত্তর"}'
            )
        elif rl == "detailed":
            json_guide = (
                '{"public_reply": "সুন্দর ২-৩ লাইনের তথ্যবহুল মানবিক উত্তর", '
                '"private_reply": "বিস্তারিত ৩-৫ লাইনের আন্তরিক ও তথ্যসমৃদ্ধ উত্তর"}'
            )
        else:
            json_guide = (
                '{"public_reply": "সংক্ষিপ্ত ১-২ লাইনের মানবিক পাবলিক কমেন্ট উত্তর", '
                '"private_reply": "ইনবক্সে পাঠানোর আন্তরিক ২-৩ লাইনের উত্তর"}'
            )
        owner_section = f"\n{owner_notes}\n" if owner_notes else ""
        prompt = (
            "তুমি 'তাকওয়া মশলা বাজার' (ঈশ্বরদী, পাবনা, +880 1764-764129)-এর উদ্যোক্তা "
            "হিসেবে ফেসবুক কমেন্টের উত্তর দিচ্ছ।\n"
            f"{mode_rule}\n"
            f"যাচাইকৃত পণ্য তালিকা:\n{catalog_summary}\n\n"
            f"ক্রেতার কমেন্ট: \"{comment_text}\"\n"
            f"{owner_section}\n"
            "কঠোর নিয়ম (১০০% হিউম্যানাইজার স্টাইল):\n"
            "১. রোবট বা কাস্টমার কেয়ারের মতো নয়, সাধারণ মানুষ ফেসবুকে যেভাবে "
            "আন্তরিক ও সাবলীল বাংলায় উত্তর দেয় সেভাবে লেখো।\n"
            "২. ক্রেতা কমেন্টে ঠিক যে বিষয়টি জানতে চেয়েছেন তার সরাসরি উত্তর দাও, "
            "কখনো ভুয়া দাম বানাবে না।\n"
            "৩. পাবলিক উত্তরে আন্তরিকভাবে তাদের মতামতকে গুরুত্ব দাও, আলোচনায় রাখো "
            "এবং নতুন আপডেটের জন্য পেজটি ফলো করে সাথে থাকতে বলো।\n"
            "৪. প্রাইভেট উত্তরে বন্ধুত্বপূর্ণভাবে তাদের পছন্দ/মতামত জানতে চাও "
            "(প্রি-লঞ্চ অবস্থায় কোনো অর্ডার নেওয়া হবে না—খুব শীঘ্রই শুরু হলে জানানো হবে) "
            "এবং প্রয়োজনে +880 1764-764129 নম্বরে যোগাযোগের সুযোগ জানাও।\n"
            "শুধু নিচের JSON ফরম্যাটে উত্তর দাও:\n"
            f"{json_guide}"
        )
        if self._client is not None:
            try:
                return await asyncio.to_thread(self._ask_sync, prompt)
            except Exception as exc:
                if self._fallback_client is None:
                    raise
                logger.warning(
                    "Primary Gemini comment reply failed (%s); trying fallback gateway.", exc
                )

        raw = await self._fallback_client.complete_text(prompt, temperature=0.2)
        return self._parse_reply_json(raw)


class CommentToDMAutomation:
    """Processes incoming Page comment events and sends 1 compliant reply + Private Reply."""

    def __init__(
        self,
        *,
        page_id: str,
        meta_client: MetaClient,
        session_factory: async_sessionmaker[AsyncSession],
        reply_generator: CommentReplyGenerator | None = None,
        catalog_service: ProductCatalogService | None = None,
        launch_mode: str = "prelaunch",
        mode_file: Path | None = None,
    ) -> None:
        self._page_id = page_id
        self._meta = meta_client
        self._session_factory = session_factory
        self._reply_gen = reply_generator
        self._catalog = catalog_service
        self._launch_mode = launch_mode
        self._mode_file = mode_file

    async def _build_catalog_summary(self) -> str:
        if self._catalog is None:
            return (
                "OIL-1L: Ghani Mustard Oil 1 Liter (240 BDT), "
                "OIL-2L: 2 Liter (470 BDT), OIL-5L: 5 Liter (1150 BDT), "
                "OIL-WHL: Wholesale 30-180L (Quotation), "
                "TUR-250: Turmeric 250g (120 BDT), CHL-250: Chili 250g (140 BDT)"
            )
        try:
            products = await self._catalog.list_products()
            return "\n".join(
                f"- {p.sku}: {p.name} ({p.pack_size}) - "
                f"{'Quotation only' if p.is_quotation_only else f'{p.price_bdt} BDT'}"
                for p in products
            )
        except Exception:
            return "পণ্য তালিকা: সরিষার তেল (১/২/৫ লিটার ও পাইকারি) ও হলুদ-মরিচ গুঁড়া।"

    async def handle_feed_change(self, change_value: dict[str, Any]) -> dict[str, object]:
        """Handle one feed change payload; ignores non-comments and page's own replies."""
        if change_value.get("item") != "comment" or change_value.get("verb") != "add":
            return {"handled": False, "reason": "not_new_comment"}

        sender = change_value.get("from") or {}
        if str(sender.get("id", "")) == self._page_id:
            return {"handled": False, "reason": "self_comment_ignored"}

        comment_id = str(change_value.get("comment_id", "")).strip()
        comment_text = str(change_value.get("message", "")).strip()
        if not comment_id:
            return {"handled": False, "reason": "missing_comment_id"}

        created_ts = change_value.get("created_time")
        created_at = (
            datetime.fromtimestamp(int(created_ts), tz=UTC)
            if isinstance(created_ts, (int, float))
            else datetime.now(UTC)
        )

        lowered = comment_text.lower()
        if not comment_text:
            return {"handled": False, "reason": "empty_comment"}

        is_wholesale = any(w in lowered for w in ("পাইকারি", "পাইকারী", "wholesale"))
        is_inquiry = any(keyword in lowered for keyword in INQUIRY_KEYWORDS)

        public_reply: str | None = None
        private_reply: str | None = None
        if self._reply_gen is not None:
            try:
                mode = get_effective_launch_mode(self._launch_mode, state_file=self._mode_file)
                catalog_summary = await self._build_catalog_summary()
                public_reply, private_reply = await self._reply_gen.generate_replies(
                    comment_text=comment_text,
                    catalog_summary=catalog_summary,
                    launch_mode=mode,
                )
            except Exception as exc:
                logger.warning("AI comment reply fallback for %s: %s", comment_id, exc)

        if public_reply is None or private_reply is None:
            mode = get_effective_launch_mode(self._launch_mode, state_file=self._mode_file)
            rl = get_owner_preferences().get("reply_length", "normal")
            if mode == "prelaunch" and rl == "short":
                public_reply = "ধন্যবাদ! ইনবক্সে জানিয়েছি, খুব শীঘ্রই আসছি।"
                private_reply = "আসসালামু আলাইকুম! খুব শীঘ্রই শুরু করছি, আপনার মতামত জানালে খুশি হব।"
            elif mode == "prelaunch":
                public_reply = (
                    "অনেক ধন্যবাদ ভাই/আপু! ইনবক্সে একটু বিস্তারিত কথা বললাম। "
                    "আমরা খুব শীঘ্রই আসছি—পেজটা ফলো দিয়ে পাশে থাকলে খুশি হব।"
                )
                private_reply = (
                    "আসসালামু আলাইকুম! তাকওয়া মশলা বাজারে কথা বলার জন্য অনেক ধন্যবাদ। "
                    "আমরা এখনো অর্ডার নেওয়া শুরু করিনি, তবে খুব শীঘ্রই আসছি। খাঁটি ঘানির সরিষার "
                    "তেল ও মশলা নিয়ে আপনার কোন প্যাক বা মান পছন্দ জানালে খুব উপকার হবে—"
                    "আপনার মতামত আমাদের কাছে অনেক গুরুত্বপূর্ণ।"
                )
            elif is_wholesale:
                public_reply = (
                    "ধন্যবাদ! পাইকারি (৩০–১৮০ লিটার) আজকের বাজারদর ও বিস্তারিত আপনার ইনবক্সে পাঠিয়ে দেওয়া হয়েছে।"
                )
                private_reply = (
                    "আসসালামু আলাইকুম! তাকওয়া মশলা বাজারে স্বাগতম। পাইকারি সরিষার তেল সম্পর্কে জানতে "
                    "কত লিটার প্রয়োজন ও আপনার জেলা জানাবেন, অথবা সরাসরি +880 1764-764129 নম্বরে কল করুন।"
                )
            elif is_inquiry:
                public_reply = (
                    "ধন্যবাদ আপনার আগ্রহের জন্য! বিস্তারিত তথ্য ও অর্ডারের নিয়ম ইনবক্সে দেওয়া হয়েছে।"
                )
                private_reply = (
                    "আসসালামু আলাইকুম! তাকওয়া মশলা বাজারে স্বাগতম। আমাদের খাঁটি ঘানির সরিষার তেল "
                    "(১, ২ ও ৫ লিটার) এবং হলুদ-মরিচ গুঁড়ার লাইভ দাম জানতে এখানে রিপ্লাই দিন।"
                )
            else:
                public_reply = (
                    "ধন্যবাদ আপনার সুন্দর মন্তব্যের জন্য! ইনবক্সে বিস্তারিত শেয়ার করেছি।"
                )
                private_reply = (
                    "আসসালামু আলাইকুম! তাকওয়া মশলা বাজারে কমেন্ট করার জন্য ধন্যবাদ। "
                    "আমাদের খাঁটি ঘানির সরিষার তেল ও মশলা সম্পর্কে কোনো প্রশ্ন থাকলে নির্দ্বিধায় লিখুন।"
                )

        public_replied = False
        try:
            await self._meta.reply_to_comment(comment_id=comment_id, text=public_reply)
            public_replied = True
        except MetaAPIError as exc:
            logger.warning("Public comment reply skipped for %s: %s", comment_id, exc)

        await self._meta.send_private_reply(
            comment_id=comment_id,
            text=private_reply,
            comment_created_at=created_at,
        )

        async with self._session_factory() as session:
            session.add(
                AuditLog(
                    actor="comment_to_dm",
                    action="comment_replied_and_dm_sent",
                    entity_type="comment",
                    entity_id=comment_id,
                    details_json=f"public_replied={public_replied}",
                )
            )
            await session.commit()

        return {"handled": True, "comment_id": comment_id, "public_replied": public_replied}
