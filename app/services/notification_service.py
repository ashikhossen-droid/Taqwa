"""Owner notification service dispatching safe alerts via Telegram."""

import logging
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import AuditLog, MessageLog, Order, OrderItem, ScheduledPost
from app.integrations.telegram import TelegramClient
from app.services.gemini_agent import (
    BUSINESS_MODE_FILE,
    get_effective_launch_mode,
    set_effective_launch_mode,
)
from app.services.owner_preferences import OWNER_PREFS_FILE
from app.services.telegram_owner_assistant import TelegramOwnerAssistant

logger = logging.getLogger(__name__)


class NotificationService:
    """Dispatches formatted business and system alerts without leaking credentials."""

    def __init__(
        self,
        *,
        telegram_client: TelegramClient,
        session_factory: async_sessionmaker[AsyncSession],
        owner_assistant: Any = None,
        prefs_file: Path | None = None,
    ) -> None:
        self._telegram = telegram_client
        self._session_factory = session_factory
        self._owner_assistant = owner_assistant
        self._prefs_file = prefs_file

    async def notify_owner(self, *, event_type: str, title: str, details: str) -> None:
        """Send an owner alert and log it cleanly."""
        message = f"[{event_type.upper()}] {title}\n{details}"
        await self._telegram.send_message(message)
        async with self._session_factory() as session:
            session.add(
                AuditLog(
                    actor="notification_service",
                    action=f"owner_notified:{event_type}",
                    entity_type="notification",
                    entity_id=event_type,
                    details_json=title[:200],
                )
            )
            await session.commit()

    async def notify_new_order(
        self, *, order_id: str, customer_name: str, phone: str, total_bdt: int, location: str
    ) -> None:
        """Notify owner when a COD order is confirmed."""
        await self.notify_owner(
            event_type="new_order",
            title=f"নতুন অর্ডার কনফার্ম হয়েছে ({order_id})",
            details=(
                f"ক্রেতা: {customer_name}\n"
                f"ফোন: {phone}\n"
                f"ঠিকানা: {location}\n"
                f"মোট বিল: {total_bdt} টাকা (COD)"
            ),
        )

    async def notify_low_stock(self, *, sku: str, available_qty: int) -> None:
        """Notify owner when product stock drops below threshold."""
        await self.notify_owner(
            event_type="low_stock",
            title=f"স্টক কমে গেছে: {sku}",
            details=f"বর্তমান ব্যবহারযোগ্য স্টক: {available_qty} পিস",
        )

    async def notify_human_handoff(self, *, psid: str, reason: str) -> None:
        """Notify owner for wholesale inquiry, complaint, or manual support."""
        await self.notify_owner(
            event_type="human_handoff",
            title="মানব প্রতিনিধির সহায়তা প্রয়োজন",
            details=f"কাস্টমার PSID: {psid}\nকারণ: {reason}",
        )

    async def notify_order_by_id(
        self,
        *,
        order_id: str,
        launch_mode: str = "prelaunch",
    ) -> bool:
        """Load confirmed order + items from DB and dispatch owner Telegram alert."""
        async with self._session_factory() as session:
            order = (
                await session.execute(select(Order).where(Order.order_id == order_id))
            ).scalar_one_or_none()
            if order is None:
                return False
            items = (
                await session.execute(select(OrderItem).where(OrderItem.order_id == order_id))
            ).scalars().all()

        items_summary = ", ".join(f"{it.product_sku} x{it.quantity}" for it in items) or "N/A"
        tag = "প্রি-অর্ডার" if launch_mode == "prelaunch" else "নতুন অর্ডার"
        await self.notify_owner(
            event_type="new_order",
            title=f"{tag} কনফার্ম হয়েছে ({order.order_id})",
            details=(
                f"পণ্য: {items_summary}\n"
                f"ক্রেতা: {order.customer_name}\n"
                f"ফোন: {order.phone}\n"
                f"ঠিকানা: {order.full_address}\n"
                f"মোট বিল: {order.total_bdt} টাকা (ডেলিভারি {order.delivery_charge} টাকা, COD)"
            ),
        )
        return True

    async def handle_telegram_command(
        self,
        *,
        text: str,
        default_launch_mode: str = "prelaunch",
        mode_file: Path | None = None,
        auto_post: Any = None,
    ) -> str:
        """Process owner control commands received in Telegram chat."""
        cmd = text.strip()
        lowered = cmd.lower()
        target_mode_file = mode_file or BUSINESS_MODE_FILE

        if lowered.startswith("/start") or lowered.startswith("/help"):
            reply = (
                "তাকওয়া মশলা বাজার — টেলিগ্রাম কন্ট্রোল ও এআই বন্ধু:\n"
                "এখন আপনি সরাসরি বাংলায় যেকোনো কথা বলেই পুরো সিস্টেম নিয়ন্ত্রণ করতে পারবেন!\n"
                "যেমন লিখতে পারেন:\n"
                "• 'পোস্ট এখন বন্ধ রাখো' / 'প্রতিদিন তিনবেলা নতুন ছবি দিয়ে পোস্ট করো'\n"
                "• 'এখনই সরিষার তেল নিয়ে একটা নতুন পোস্ট দাও'\n"
                "• 'কমেন্টের রিপ্লাই ছোট করে দিবা' / 'বড় করে দিবা'\n"
                "• 'এখন থেকে সব কমেন্টে ক্রেতাদের নাম ধরে কথা বলবে'\n\n"
                "চাইলে শর্টকাট কমান্ডও চলবে: /status, /orders, /posts, /draftpost, "
                "/approvepost, /unapprovepost"
            )
            await self._telegram.send_message(reply)
            return reply

        if lowered.startswith("/status"):
            mode = get_effective_launch_mode(default_launch_mode, state_file=target_mode_file)
            async with self._session_factory() as session:
                order_count = int(
                    (await session.execute(select(func.count()).select_from(Order))).scalar_one()
                )
                msg_count = int(
                    (
                        await session.execute(select(func.count()).select_from(MessageLog))
                    ).scalar_one()
                )
            mode_bn = "প্রি-লঞ্চ (প্রি-অর্ডার বুকিং)" if mode == "prelaunch" else "লাইভ স্টক (নিয়মিত অর্ডার)"
            reply = (
                f"সিস্টেম স্ট্যাটাস:\n"
                f"• ব্যবসার মোড: {mode_bn}\n"
                f"• মোট মেসেজ লগ: {msg_count}\n"
                f"• মোট অর্ডার/প্রি-অর্ডার: {order_count}"
            )
            await self._telegram.send_message(reply)
            return reply

        if lowered.startswith("/orders"):
            async with self._session_factory() as session:
                orders = (
                    await session.execute(select(Order).order_by(Order.id.desc()).limit(5))
                ).scalars().all()
            if not orders:
                reply = "এখনো কোনো অর্ডার বা প্রি-অর্ডার রেকর্ড হয়নি।"
            else:
                lines = ["সর্বশেষ অর্ডার/প্রি-অর্ডারসমূহ:"]
                for o in orders:
                    lines.append(
                        f"• {o.order_id} | {o.customer_name} ({o.phone}) | "
                        f"{o.total_bdt} টাকা | {o.order_status}"
                    )
                reply = "\n".join(lines)
            await self._telegram.send_message(reply)
            return reply

        if lowered.startswith("/mode"):
            parts = lowered.split(maxsplit=1)
            if len(parts) < 2:
                mode = get_effective_launch_mode(default_launch_mode, state_file=target_mode_file)
                reply = f"বর্তমান মোড: {mode}। বদলাতে লিখুন: /mode preorder অথবা /mode live"
            else:
                try:
                    new_mode = set_effective_launch_mode(parts[1], state_file=target_mode_file)
                    label = "প্রি-লঞ্চ ও প্রি-অর্ডার" if new_mode == "prelaunch" else "লাইভ স্টক"
                    reply = f"মোড সফলভাবে পরিবর্তন হয়েছে: {label} ({new_mode})"
                except ValueError:
                    reply = "সঠিক মোড দিন: /mode preorder অথবা /mode live"
            await self._telegram.send_message(reply)
            return reply

        if lowered.startswith("/draftpost"):
            if auto_post is None:
                reply = "দৈনিক পোস্ট জেনারেটর এই মুহূর্তে সংযুক্ত নয়।"
                await self._telegram.send_message(reply)
                return reply
            mode = get_effective_launch_mode(default_launch_mode, state_file=target_mode_file)
            posts = await auto_post.generate_daily_posts(
                launch_mode=mode,
                include_reel=True,
                owner_auto_approve=False,
                notify_owner=False,
            )
            if not posts:
                reply = "আজকের সকালের পোস্ট ও বিকালের রিলস ড্রাফট আগেই তৈরি আছে! দেখতে /posts লিখুন।"
                await self._telegram.send_message(reply)
                return reply
            lines = [f"আজকের নতুন এআই কনটেন্ট তৈরি হয়েছে ({mode} মোড):"]
            for p in posts:
                slot = "সকালের পোস্ট" if "morning" in p.idempotency_key else "বিকালের রিলস স্ক্রিপ্ট"
                lines.append(f"\n📌 ID #{p.id} ({slot}):\n{p.caption[:500]}")
                if p.media_path and hasattr(self._telegram, "send_photo"):
                    img_file = Path(p.media_path)
                    if img_file.exists():
                        await self._telegram.send_photo(
                            photo_path=img_file,
                            caption=f"সকালের পোস্ট প্রিভিউ (ID #{p.id})",
                        )
            lines.append("\nঅনুমোদন করতে লিখুন: /approve <ID>")
            reply = "\n".join(lines)
            await self._telegram.send_message(reply)
            return reply

        if lowered.startswith("/posts"):
            async with self._session_factory() as session:
                posts = (
                    await session.execute(
                        select(ScheduledPost).order_by(ScheduledPost.id.desc()).limit(5)
                    )
                ).scalars().all()
            if not posts:
                reply = "এখনো কোনো পোস্ট ড্রাফট নেই। তৈরি করতে লিখুন: /draftpost"
            else:
                lines = ["সর্বশেষ ৫টি পোস্ট/রিলস:"]
                for p in posts:
                    slot = "সকাল" if "morning" in p.idempotency_key else "রিলস"
                    lines.append(
                        f"• #{p.id} [{p.status}] ({slot} | {p.category}): {p.caption[:60]}..."
                    )
                reply = "\n".join(lines)
            await self._telegram.send_message(reply)
            return reply

        if lowered == "/approve" or lowered.startswith("/approve "):
            parts = lowered.split(maxsplit=1)
            if len(parts) < 2 or not parts[1].strip().isdigit():
                reply = "সঠিক পোস্ট আইডি দিন, যেমন: /approve 1"
                await self._telegram.send_message(reply)
                return reply
            if auto_post is None:
                reply = "অটো-পোস্ট মডিউল সংযুক্ত নয়।"
                await self._telegram.send_message(reply)
                return reply
            post_id = int(parts[1].strip())
            try:
                approved = await auto_post.approve_post(post_id=post_id)
                res = await auto_post.publish_due_posts()
                if res.get("published", 0) > 0:
                    reply = f"পোস্ট #{approved.id} অনুমোদিত এবং ফেসবুক পেজে পাবলিশ হয়েছে!"
                elif res.get("failed", 0) > 0:
                    reply = (
                        f"পোস্ট #{approved.id} অনুমোদিত হয়েছে, কিন্তু ফেসবুকে পাবলিশ আটকে গেছে "
                        "(টোকেনে pages_manage_posts পারমিশন না থাকলে Meta কনসোল থেকে যোগ করতে হবে)।"
                    )
                else:
                    reply = f"পোস্ট #{approved.id} অনুমোদিত হয়েছে (নির্ধারিত সময়ে পাবলিশ হবে)।"
            except Exception as exc:
                reply = f"পোস্ট #{post_id} অনুমোদনে সমস্যা: {exc}"
            await self._telegram.send_message(reply)
            return reply

        if (
            lowered.startswith("/approvepost")
            or lowered == "approve post"
            or lowered.startswith("/unapprovepost")
            or lowered == "unapprove post"
            or lowered.startswith("/autopost")
        ):
            from app.automation.auto_post import (
                AUTO_PUBLISH_FILE,
                get_auto_publish_enabled,
                set_auto_publish_enabled,
            )

            parts = lowered.split(maxsplit=1)
            if lowered.startswith("/approvepost") or lowered == "approve post":
                set_auto_publish_enabled(True, state_file=AUTO_PUBLISH_FILE)
                reply = (
                    "✅ /approvepost চালু হয়েছে! আজ থেকে প্রতিদিন সকাল ৭:০০ ও সন্ধ্যা ৭:০০ টায় "
                    "স্বয়ংক্রিয়ভাবে রিয়েলিস্টিক ছবি ও ক্যাপশনসহ ফেসবুক পেজে পোস্ট হবে—যতক্ষণ না "
                    "আপনি /unapprovepost কমান্ড দিচ্ছেন।"
                )
            elif lowered.startswith("/unapprovepost") or lowered == "unapprove post":
                set_auto_publish_enabled(False, state_file=AUTO_PUBLISH_FILE)
                reply = (
                    "⏸️ /unapprovepost কার্যকর হয়েছে! স্বয়ংক্রিয় দৈনিক পোস্ট আপলোড বন্ধ রাখা হলো—"
                    "আবার চালু করতে /approvepost লিখুন।"
                )
            elif len(parts) < 2:
                curr = get_auto_publish_enabled(default=True, state_file=AUTO_PUBLISH_FILE)
                state_bn = "চালু (ON)" if curr else "বন্ধ (OFF)"
                reply = (
                    f"দৈনিক অটো-পাবলিশ বর্তমানে {state_bn}। "
                    "চালু করতে লিখুন /approvepost অথবা বন্ধ করতে /unapprovepost।"
                )
            elif parts[1].strip() in {"on", "true", "1", "চালু"}:
                set_auto_publish_enabled(True, state_file=AUTO_PUBLISH_FILE)
                reply = (
                    "✅ স্বয়ংক্রিয় দৈনিক পোস্ট চালু হয়েছে (সকাল ৭:০০ ও সন্ধ্যা ৭:০০)!"
                )
            elif parts[1].strip() in {"off", "false", "0", "বন্ধ"}:
                set_auto_publish_enabled(False, state_file=AUTO_PUBLISH_FILE)
                reply = "⏸️ স্বয়ংক্রিয় দৈনিক পোস্ট বন্ধ করা হয়েছে।"
            else:
                reply = "সঠিক কমান্ড দিন: /approvepost অথবা /unapprovepost"
            await self._telegram.send_message(reply)
            return reply

        assistant = self._owner_assistant
        if assistant is None:
            assistant = TelegramOwnerAssistant()
            self._owner_assistant = assistant
        return await assistant.handle_message(
            text=cmd,
            session_factory=self._session_factory,
            telegram_client=self._telegram,
            default_launch_mode=default_launch_mode,
            mode_file=target_mode_file,
            prefs_file=self._prefs_file or OWNER_PREFS_FILE,
            auto_post=auto_post,
        )
