"""Natural-language Bengali conversational assistant for Telegram owner control."""

import asyncio
import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from google import genai
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import MessageLog, Order, ScheduledPost
from app.services.gemini_agent import (
    BUSINESS_MODE_FILE,
    get_effective_launch_mode,
    set_effective_launch_mode,
)
from app.services.owner_preferences import (
    OWNER_PREFS_FILE,
    get_owner_preferences,
    update_owner_preferences,
)

logger = logging.getLogger(__name__)


def _clean_json_text(raw: str) -> dict[str, Any]:
    cleaned = raw.strip()
    if "```" in cleaned:
        parts = cleaned.split("```")
        if len(parts) >= 2:
            cleaned = parts[1]
            if cleaned.startswith("json"):
                cleaned = cleaned[4:]
            cleaned = cleaned.strip()
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Assistant response is not a JSON object.")
    return data


def _extract_times_from_text(text: str) -> list[str] | None:
    """Detect explicit daily frequency phrases in natural Bengali or numbers."""
    lowered = text.lower()
    if any(k in lowered for k in ("তিনবেলা", "৩ বেলা", "তিন বেলা", "তিনবার", "৩ বার", "3 times")):
        return ["07:00", "13:00", "19:00"]
    if any(k in lowered for k in ("চারবেলা", "৪ বেলা", "চার বেলা", "৪ বার", "4 times")):
        return ["07:00", "12:00", "17:00", "21:00"]
    if any(k in lowered for k in ("দুইবেলা", "২ বেলা", "দুই বেলা", "দুবার", "২ বার", "2 times")):
        return ["07:00", "19:00"]
    if any(k in lowered for k in ("একবেলা", "১ বেলা", "এক বেলা", "একবার", "১ বার", "1 time")):
        return ["09:00"]
    # Explicit HH:MM tokens if specified (e.g. "08:00, 14:00, 20:00")
    explicit = re.findall(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", text)
    if explicit:
        return [f"{int(h):02d}:{m}" for h, m in explicit]
    return None


def _heuristic_intent(text: str) -> dict[str, Any]:
    """Deterministic Bengali natural-language fallback when LLM is offline or unavailable."""
    cleaned = text.strip()
    lowered = cleaned.lower()
    actions: list[dict[str, Any]] = []

    # 1. Reply length preference
    is_reply_context = any(
        k in lowered
        for k in ("রিপ্লাই", "কমেন্ট", "মেসেজ", "উত্তর", "ইনবক্স", "reply", "comment", "message")
    )
    if is_reply_context and any(
        k in lowered for k in ("ছোট", "সংক্ষিপ্ত", "শর্ট", "short", "brief", "কম শব্দ", "এক লাইন")
    ):
        actions.append({"type": "set_reply_length", "length": "short"})
    elif is_reply_context and any(
        k in lowered for k in ("বড়", "বড়", "বিস্তারিত", "ডিটেইল", "long", "detailed")
    ):
        actions.append({"type": "set_reply_length", "length": "detailed"})
    elif is_reply_context and any(
        k in lowered for k in ("মাঝারি", "স্বাভাবিক", "নরমাল", "আগের মতো", "normal")
    ):
        actions.append({"type": "set_reply_length", "length": "normal"})

    # 2. Schedule frequency ("তিনবেলা", "দুইবেলা", etc.)
    schedule_times = _extract_times_from_text(cleaned)
    if schedule_times is not None and any(
        k in lowered for k in ("পোস্ট", "সময়", "সময়", "বেলা", "বার", "প্রতিদিন", "post", "schedule")
    ):
        actions.append({"type": "set_post_schedule", "times": schedule_times})
        actions.append({"type": "set_autopost", "enabled": True})

    # 3. Auto-post pause / enable / immediate post or draft
    if any(
        k in lowered
        for k in ("এখনই", "একটা নতুন পোস্ট", "নতুন পোস্ট করো", "পোস্ট দাও এখন", "পোস্ট করে দাও")
    ) and not any(k in lowered for k in ("কোরো না", "করো না", "করোনা", "দিও না", "বন্ধ")):
        if "ড্রাফট" in lowered or "দেখাও" in lowered:
            actions.append({"type": "draft_now", "topic": cleaned})
        else:
            actions.append({"type": "publish_now", "topic": cleaned})
    elif any(k in lowered for k in ("পোস্ট", "অটো", "post")) and any(
        k in lowered
        for k in ("বন্ধ", "করো না", "কোরো না", "করোনা", "দিও না", "থামাও", "অফ", "stop", "pause")
    ):
        actions.append({"type": "set_autopost", "enabled": False})
    elif (
        any(k in lowered for k in ("পোস্ট", "অটো", "post"))
        and any(k in lowered for k in ("চালু", "শুরু", "অন", "start", "enable", "resume"))
        and not actions
    ):
        actions.append({"type": "set_autopost", "enabled": True})

    # 4. Launch mode (prelaunch / live)
    if any(k in lowered for k in ("প্রি-লঞ্চ", "প্রিলঞ্চ", "prelaunch")) or (
        "অর্ডার" in lowered and any(k in lowered for k in ("বন্ধ", "নিবে না", "নিও না", "নেবে না"))
    ):
        actions.append({"type": "set_mode", "mode": "prelaunch"})
    elif any(k in lowered for k in ("লাইভ", "live")) or (
        "অর্ডার" in lowered and any(k in lowered for k in ("চালু", "নেওয়া শুরু", "নেওয়া শুরু"))
    ):
        actions.append({"type": "set_mode", "mode": "live"})

    # 5. Queries: status / orders / posts
    if any(k in lowered for k in ("স্ট্যাটাস", "অবস্থা", "খবর", "status", "চলে কি", "চলছে")):
        actions.append({"type": "get_status"})
    if any(k in lowered for k in ("অর্ডার", "কয়টা অর্ডার", "কয়টা অর্ডার", "orders")) and not any(
        a["type"] == "set_mode" for a in actions
    ):
        actions.append({"type": "get_orders"})
    if any(k in lowered for k in ("সব পোস্ট", "পোস্টের তালিকা", "ড্রাফট তালিকা", "লিস্ট")) and not any(
        a["type"] in {"publish_now", "draft_now"} for a in actions
    ):
        actions.append({"type": "get_posts"})

    # 6. Explicit custom rules ("সব নিয়ম মুছে..." or "মনে রাখবে / এখন থেকে...")
    if any(k in lowered for k in ("নিয়ম মুছ", "নিয়ম মুছ", "সব নিয়ম বাদ", "clear rules")):
        actions.append({"type": "clear_rules"})
    elif not actions and any(
        k in lowered
        for k in (
            "এখন থেকে",
            "মনে রাখ",
            "খেয়াল রাখ",
            "খেয়াল রাখ",
            "সবসময়",
            "সবসময়",
            "প্রতিটি",
            "প্রত্যেকটা",
            "নিয়ম",
            "নিয়ম",
            "বলবে",
            "লিখবে",
            "দিবা",
            "দিবে",
        )
    ):
        actions.append({"type": "add_rule", "rule": cleaned})

    return {"actions": actions, "reply": ""}


class TelegramOwnerAssistant:
    """Understands natural Bengali owner instructions and executes automation controls."""

    def __init__(
        self,
        *,
        api_key: str = "",
        model: str = "gemini-3.5-flash-lite",
        fallback_client: Any = None,
    ) -> None:
        self._client = genai.Client(api_key=api_key) if api_key else None
        self._model = model
        self._fallback_client = fallback_client
        self._history: list[tuple[str, str]] = []

    def _ask_sync(self, prompt: str) -> str:
        if self._client is None:
            raise RuntimeError("Primary Gemini client not configured.")
        interaction = self._client.interactions.create(model=self._model, input=prompt)
        raw = str(getattr(interaction, "output_text", "") or "").strip()
        if not raw:
            raise RuntimeError("Empty response from Gemini.")
        return raw

    async def _plan_with_llm(self, text: str, state_summary: str) -> dict[str, Any]:
        recent_chat = "\n".join(
            f"মালিক: {u}\nবট: {b}" for u, b in self._history[-6:]
        )
        history_block = f"\nআগের কথাবার্তা:\n{recent_chat}\n" if recent_chat else ""
        prompt = (
            "তুমি 'তাকওয়া মশলা বাজার'-এর মালিকের ব্যক্তিগত টেলিগ্রাম এআই অ্যাসিস্ট্যান্ট ও বন্ধু। "
            "মালিক প্রাকৃতিক বাংলায় যা বলবেন, তা বুঝে প্রয়োজনীয় কাজ (actions) নির্ধারণ করবে এবং "
            "সহজ, আন্তরিক বাংলায় উত্তর দেবে।\n\n"
            f"সিস্টেমের বর্তমান অবস্থা:\n{state_summary}\n"
            f"{history_block}\n"
            f"মালিকের নতুন বার্তা: \"{text}\"\n\n"
            "সম্ভাব্য actions (প্রয়োজনে একাধিক অ্যাকশন দিতে পারো, অথবা শুধু কথা হলে "
            "actions খালি [] রাখো):\n"
            '1. {"type": "set_autopost", "enabled": true/false} — দৈনিক অটো-পোস্ট চালু বা বন্ধ।\n'
            '2. {"type": "set_post_schedule", "times": ["07:00", "13:00", "19:00"]} — '
            'প্রতিদিন কয়বেলা (যেমন তিনবেলা হলে ["07:00", "13:00", "19:00"], '
            'দুইবেলা হলে ["07:00", "19:00"]) বা নির্দিষ্ট সময়ে পোস্ট করার সময়সূচী বদলাতে।\n'
            '3. {"type": "set_reply_length", "length": "short"|"normal"|"detailed"} — '
            "ফেসবুক কমেন্ট/মেসেজের রিপ্লাই ছোট, স্বাভাবিক বা বড় করতে।\n"
            '4. {"type": "set_mode", "mode": "prelaunch"|"live"} — '
            "প্রি-লঞ্চ (অর্ডার ছাড়া) বা লাইভ মোড সেট করতে।\n"
            '5. {"type": "publish_now", "topic": "..."} — '
            "মালিক এখনই নতুন ছবি ও লেখা পোস্ট করতে বললে।\n"
            '6. {"type": "draft_now", "topic": "..."} — মালিক ড্রাফট/নমুনা বানিয়ে দেখাতে বললে।\n'
            '7. {"type": "add_rule", "rule": "..."} — মালিক যদি অটোমেশনের জন্য কোনো নতুন '
            "নিয়ম বা নির্দেশনা দেন (কথা বলার ধরন, কী লিখবে বা কী লিখবে না), তা সংরক্ষণ করতে।\n"
            '8. {"type": "clear_rules"} — সংরক্ষিত কাস্টম নিয়মগুলো মুছে ফেলতে।\n'
            '9. {"type": "get_status"} | {"type": "get_orders"} | {"type": "get_posts"} '
            "— তথ্য দেখতে চাইলে।\n\n"
            "কঠোরভাবে নিচের JSON ফরম্যাটে উত্তর দাও:\n"
            '{"actions": [...], "reply": "মালিককে বলার জন্য আন্তরিক বাংলা উত্তর"}'
        )
        if self._client is not None:
            try:
                raw = await asyncio.to_thread(self._ask_sync, prompt)
                return _clean_json_text(raw)
            except Exception as exc:
                if self._fallback_client is None:
                    raise
                logger.warning(
                    "Telegram assistant primary Gemini failed (%s); trying fallback.", exc
                )

        if self._fallback_client is not None:
            raw = await self._fallback_client.complete_text(prompt, temperature=0.2)
            return _clean_json_text(raw)

        raise RuntimeError("No LLM client configured.")

    async def handle_message(
        self,
        *,
        text: str,
        session_factory: async_sessionmaker[AsyncSession],
        telegram_client: Any,
        default_launch_mode: str = "prelaunch",
        mode_file: Path | None = None,
        prefs_file: Path | None = None,
        auto_publish_file: Path | None = None,
        auto_post: Any = None,
    ) -> str:
        """Understand natural Bengali text, execute all requested actions, and reply warmly."""
        from app.automation.auto_post import (
            AUTO_PUBLISH_FILE,
            get_auto_publish_enabled,
            set_auto_publish_enabled,
        )

        target_mode_file = mode_file or BUSINESS_MODE_FILE
        target_prefs_file = prefs_file or OWNER_PREFS_FILE
        target_autopub_file = auto_publish_file or AUTO_PUBLISH_FILE

        curr_mode = get_effective_launch_mode(default_launch_mode, state_file=target_mode_file)
        curr_autopub = get_auto_publish_enabled(default=True, state_file=target_autopub_file)
        curr_prefs = get_owner_preferences(state_file=target_prefs_file)
        async with session_factory() as session:
            order_count = int(
                (await session.execute(select(func.count()).select_from(Order))).scalar_one()
            )
            msg_count = int(
                (await session.execute(select(func.count()).select_from(MessageLog))).scalar_one()
            )

        state_summary = (
            f"মোড: {curr_mode}, অটো-পোস্ট: {'চালু' if curr_autopub else 'বন্ধ'}, "
            f"পোস্টের সময়সূচী (ঢাকা সময়): {curr_prefs['post_times']}, "
            f"রিপ্লাই সাইজ: {curr_prefs['reply_length']}, "
            f"কাস্টম নিয়ম: {curr_prefs['custom_rules']}, "
            f"মোট মেসেজ: {msg_count}, মোট অর্ডার: {order_count}"
        )

        plan: dict[str, Any]
        if self._client is not None or self._fallback_client is not None:
            try:
                plan = await self._plan_with_llm(text, state_summary)
            except Exception as exc:
                logger.warning(
                    "Telegram assistant LLM planning failed (%s); using NLU fallback.", exc
                )
                plan = _heuristic_intent(text)
        else:
            plan = _heuristic_intent(text)

        raw_actions = plan.get("actions")
        actions: list[dict[str, Any]] = (
            [a for a in raw_actions if isinstance(a, dict)] if isinstance(raw_actions, list) else []
        )
        llm_reply = str(plan.get("reply") or "").strip()

        results_notes: list[str] = []
        created_media_paths: list[Path] = []

        for act in actions:
            atype = str(act.get("type", "")).strip().lower()

            if atype == "set_autopost":
                enabled = bool(act.get("enabled", True))
                set_auto_publish_enabled(enabled, state_file=target_autopub_file)
                results_notes.append(
                    "✅ দৈনিক অটো-পোস্ট চালু করা হয়েছে।"
                    if enabled
                    else "⏸️ দৈনিক অটো-পোস্ট এখন বন্ধ রাখা হয়েছে।"
                )

            elif atype == "set_post_schedule":
                times_raw = act.get("times")
                times_list = [str(t) for t in times_raw] if isinstance(times_raw, list) else None
                updated = update_owner_preferences(
                    post_times=times_list,
                    state_file=target_prefs_file,
                )
                joined = ", ".join(updated["post_times"])
                results_notes.append(
                    f"🕒 প্রতিদিন {len(updated['post_times'])} বেলা পোস্ট সেট হয়েছে "
                    f"(ঢাকা সময়: {joined})।"
                )

            elif atype == "set_reply_length":
                length = str(act.get("length", "normal")).strip().lower()
                if length in {"short", "normal", "detailed"}:
                    update_owner_preferences(reply_length=length, state_file=target_prefs_file)
                    label_bn = {
                        "short": "ছোট (সংক্ষিপ্ত ১ লাইন)",
                        "normal": "স্বাভাবিক (মাঝারি)",
                        "detailed": "বড় ও বিস্তারিত",
                    }[length]
                    results_notes.append(
                        f"✍️ এখন থেকে ফেসবুক কমেন্ট ও ইনবক্স রিপ্লাই '{label_bn}' হবে।"
                    )

            elif atype == "set_mode":
                raw_mode = str(act.get("mode", curr_mode)).strip().lower()
                try:
                    new_mode = set_effective_launch_mode(raw_mode, state_file=target_mode_file)
                    lbl = (
                        "প্রি-লঞ্চ (শুধু পরিচিতি ও মতামত)"
                        if new_mode == "prelaunch"
                        else "লাইভ স্টক (অর্ডার চালু)"
                    )
                    results_notes.append(f"🏪 ব্যবসার মোড এখন: {lbl}।")
                except ValueError:
                    pass

            elif atype == "add_rule":
                rule_txt = str(act.get("rule", "")).strip() or text.strip()
                updated = update_owner_preferences(add_rule=rule_txt, state_file=target_prefs_file)
                results_notes.append(
                    "📌 নতুন নির্দেশটি মনে রাখা হয়েছে "
                    f"(মোট সংরক্ষিত নিয়ম: {len(updated['custom_rules'])}টি)।"
                )

            elif atype == "clear_rules":
                update_owner_preferences(clear_rules=True, state_file=target_prefs_file)
                results_notes.append("🧹 আগের সব কাস্টম নির্দেশনা মুছে ফেলা হয়েছে।")

            elif atype in {"publish_now", "draft_now"}:
                if auto_post is None:
                    results_notes.append("পোস্ট জেনারেটর এই মুহূর্তে সংযুক্ত নয়।")
                    continue
                topic_hint = str(act.get("topic") or "").strip() or None
                should_publish = atype == "publish_now"
                slot_id = f"manual_{datetime.now(UTC).strftime('%H%M%S')}"
                posts = await auto_post.generate_daily_posts(
                    launch_mode=get_effective_launch_mode(
                        default_launch_mode, state_file=target_mode_file
                    ),
                    include_reel=False,
                    owner_auto_approve=should_publish,
                    notify_owner=False,
                    slot=slot_id,
                    topic_hint=topic_hint,
                )
                for p in posts:
                    if p.media_path:
                        mp = Path(p.media_path)
                        if mp.exists():
                            created_media_paths.append(mp)
                if should_publish and posts:
                    pub_res = await auto_post.publish_due_posts()
                    if pub_res.get("published", 0) > 0:
                        results_notes.append(
                            "🚀 নতুন ছবি ও লেখাসহ ফেসবুক পেজে এখনই পোস্ট পাবলিশ হয়ে গেছে "
                            f"(ID #{posts[0].id})!"
                        )
                    else:
                        results_notes.append(
                            f"📝 নতুন পোস্ট তৈরি হয়েছে (ID #{posts[0].id}), "
                            "তবে ফেসবুক পাবলিশিংয়ে একটু সমস্যা হয়েছে।"
                        )
                elif posts:
                    results_notes.append(
                        f"📝 নতুন পোস্টের ড্রাফট তৈরি হয়েছে (ID #{posts[0].id}):\n"
                        f"{posts[0].caption[:300]}"
                    )

            elif atype == "get_status":
                latest_prefs = get_owner_preferences(state_file=target_prefs_file)
                latest_mode = get_effective_launch_mode(
                    default_launch_mode, state_file=target_mode_file
                )
                latest_pub = get_auto_publish_enabled(default=True, state_file=target_autopub_file)
                results_notes.append(
                    f"📊 বর্তমান অবস্থা: মোড={latest_mode}, অটো-পোস্ট={'চালু' if latest_pub else 'বন্ধ'}, "
                    f"পোস্ট সময়={', '.join(latest_prefs['post_times'])}, "
                    f"রিপ্লাই সাইজ={latest_prefs['reply_length']}, "
                    f"মেসেজ={msg_count}, অর্ডার={order_count}"
                )

            elif atype == "get_orders":
                async with session_factory() as session:
                    orders = (
                        await session.execute(select(Order).order_by(Order.id.desc()).limit(5))
                    ).scalars().all()
                if not orders:
                    results_notes.append("এখনো কোনো অর্ডার বা প্রি-অর্ডার রেকর্ড হয়নি।")
                else:
                    lines = ["সর্বশেষ অর্ডারসমূহ:"]
                    for o in orders:
                        lines.append(f"• {o.order_id} | {o.customer_name} | {o.total_bdt} টাকা")
                    results_notes.append("\n".join(lines))

            elif atype == "get_posts":
                async with session_factory() as session:
                    posts = (
                        await session.execute(
                            select(ScheduledPost).order_by(ScheduledPost.id.desc()).limit(5)
                        )
                    ).scalars().all()
                if not posts:
                    results_notes.append("এখনো কোনো পোস্ট তৈরি হয়নি।")
                else:
                    lines = ["সর্বশেষ পোস্টসমূহ:"]
                    for p in posts:
                        lines.append(f"• #{p.id} [{p.status}] ({p.category}): {p.caption[:55]}...")
                    results_notes.append("\n".join(lines))

        if results_notes:
            action_summary = "\n".join(results_notes)
            final_reply = (
                f"{llm_reply}\n\n{action_summary}".strip() if llm_reply else action_summary
            )
        elif llm_reply:
            final_reply = llm_reply
        else:
            final_reply = (
                "জি বন্ধু, বলো! তুমি এখন সরাসরি বাংলায় যেকোনো নির্দেশ দিতে পারো—যেমন: "
                "'পোস্ট এখন বন্ধ রাখো', 'প্রতিদিন তিনবেলা নতুন ছবি দিয়ে পোস্ট করো', "
                "'কমেন্টের রিপ্লাই ছোট/বড় করে দিবা' অথবা 'এখনই একটা পোস্ট দাও'।"
            )

        for img_path in created_media_paths:
            if hasattr(telegram_client, "send_photo"):
                await telegram_client.send_photo(photo_path=img_path, caption="তৈরিকৃত নতুন ছবি")

        await telegram_client.send_message(final_reply)
        self._history.append((text, final_reply))
        if len(self._history) > 8:
            self._history = self._history[-8:]
        return final_reply
