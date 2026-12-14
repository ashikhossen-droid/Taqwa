"""Scheduled Facebook auto-posting with owner approval, retries, and deduplication."""

import asyncio
import logging
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from google import genai
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import AuditLog, ScheduledPost
from app.services.image_service import ImageGeneratorAdapter
from app.services.meta_client import MetaClient
from app.services.notification_service import NotificationService

logger = logging.getLogger(__name__)
DHAKA_TZ = ZoneInfo("Asia/Dhaka")
AUTO_PUBLISH_FILE = (
    Path(__file__).resolve().parent.parent.parent / "data" / "auto_publish.txt"
)


def get_auto_publish_enabled(
    default: bool = True, *, state_file: Path | None = None
) -> bool:
    """Resolve whether daily morning posts auto-approve & auto-publish."""
    if state_file is not None and state_file.exists():
        val = state_file.read_text(encoding="utf-8").strip().lower()
        if val in {"on", "true", "1", "yes"}:
            return True
        if val in {"off", "false", "0", "no"}:
            return False
    return default


def set_auto_publish_enabled(enabled: bool, *, state_file: Path | None = None) -> bool:
    """Persist daily auto-publish toggle to disk without needing restart."""
    target = state_file or AUTO_PUBLISH_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("on\n" if enabled else "off\n", encoding="utf-8")
    return enabled

CONTENT_CATEGORIES = (
    "Traditional Ghani Production",
    "Mustard Oil Quality",
    "Spice Purity",
    "Product Information",
    "Customer Education",
    "Seasonal Offers",
    "Business Updates",
)

DEFAULT_CAPTIONS: dict[str, str] = {
    "Traditional Ghani Production": (
        "তাকওয়া মশলা বাজারের খাঁটি দেশি সরিষার তেল নিজস্ব তত্ত্বাবধানে কাঠের ঘানিতে প্রথম চাপে ভাঙানো। "
        "পরিবারের সুস্থতার জন্য বেছে নিন ভেজালমুক্ত খাঁটি তেল।\n"
        "#তাকওয়া_মশলা_বাজার #খাঁটি_সরিষার_তেল #ঈশ্বরদী #পাবনা"
    ),
    "Mustard Oil Quality": (
        "ভালো সরিষার তেল চেনার উপায় কী? ১০০% দেশি সরিষার দানা, প্রথম চাপের তেল এবং যথাযথ ফিল্টারিং। "
        "১, ২ ও ৫ লিটার প্যাকে অর্ডার করতে ইনবক্স করুন বা কল করুন: +880 1764-764129।"
    ),
    "Spice Purity": (
        "শতভাগ বিশুদ্ধ হলুদ ও মরিচের গুঁড়া—কোনো বাড়তি রং বা ভেজাল ছাড়াই সরাসরি আপনার রান্নাঘরে। "
        "সারা বাংলাদেশে ক্যাশ অন ডেলিভারি সুবিধা রয়েছে।"
    ),
    "Product Information": (
        "আমাদের নিয়মিত প্যাকসমূহ: দেশি খাঁটি ঘানির সরিষার তেল (১ লিটার, ২ লিটার, ৫ লিটার) এবং "
        "খাঁটি হলুদ-মরিচ গুঁড়া। পাইকারি (৩০–১৮০ লিটার) ও খুচরা অর্ডারের জন্য ইনবক্স করুন।"
    ),
    "Customer Education": (
        "সরিষার তেলের দাম নির্ভর করে কাঁচা দেশি সরিষার বাজারদর ও ঘানির মানের উপর। "
        "স্বচ্ছতা ও মানের প্রতিশ্রুতি নিয়েই কাজ করছে তাকওয়া মশলা বাজার।"
    ),
    "Seasonal Offers": (
        "নতুন ব্যাচের টাটকা ঘানির সরিষার তেল ও বিশুদ্ধ মশলা এখন অর্ডারের জন্য প্রস্তুত! "
        "অর্ডার করতে মেসেঞ্জারে বার্তা পাঠান।"
    ),
    "Business Updates": (
        "তাকওয়া মশলা বাজার—ঈশ্বরদী, পাবনা থেকে সারা বাংলাদেশে ক্যাশ অন ডেলিভারি সেবা। "
        "আপডেট পেতে পেজটি ফলো দিয়ে সাথেই থাকুন।"
    ),
}


PRELAUNCH_CAPTIONS: dict[str, str] = {
    "Traditional Ghani Production": (
        "আসছে তাকওয়া মশলা বাজার! কাঠের ঘানিতে প্রথম চাপে ভাঙানো ১০০% খাঁটি দেশি সরিষার তেল নিয়ে "
        "আমরা খুব শীঘ্রই যাত্রা শুরু করছি। আগেভাগে প্রি-অর্ডার বা আপডেট পেতে ইনবক্সে 'আগ্রহী' লিখুন।\n"
        "#তাকওয়া_মশলা_বাজার #আসন্ন_লঞ্চ #খাঁটি_সরিষার_তেল #ঈশ্বরদী"
    ),
    "Mustard Oil Quality": (
        "খাঁটি সরিষার তেল চেনার আসল উপায় হলো এর প্রাকৃতিক ঝাঁঝ ও প্রথম চাপের বিশুদ্ধতা। "
        "তাকওয়া মশলা বাজার আগামী কয়েক মাসের মধ্যে আসছে ঈশ্বরদী, পাবনা থেকে সারা বাংলাদেশে। "
        "লঞ্চের সাথে সাথে প্রি-অর্ডার করতে পেজে ফলো দিয়ে রাখুন।"
    ),
    "Spice Purity": (
        "কোনো বাড়তি রং বা ভেজাল ছাড়াই খাঁটি হলুদ ও মরিচের গুঁড়া পৌঁছে দিতে প্রস্তুত হচ্ছে "
        "তাকওয়া মশলা বাজার। খুব শীঘ্রই আমাদের নিয়মিত ডেলিভারি শুরু হবে ইনশাআল্লাহ।"
    ),
    "Product Information": (
        "আমাদের আসন্ন প্যাকসমূহ: দেশি ঘানির সরিষার তেল (১, ২ ও ৫ লিটার) এবং খাঁটি হলুদ-মরিচ গুঁড়া। "
        "ব্যবসা চালুর দিন থেকেই সবার আগে পণ্য পেতে মেসেঞ্জারে আপনার ঠিকানা দিয়ে প্রি-অর্ডার বুকিং রাখতে পারেন।"
    ),
    "Customer Education": (
        "ভালো সরিষার তেলের দাম নির্ভর করে খাঁটি দেশি সরিষার দানা ও ঘানির মানের উপর। "
        "স্বচ্ছতা ও শতভাগ বিশুদ্ধতার প্রতিশ্রুতি নিয়ে শীঘ্রই আসছে তাকওয়া মশলা বাজার।"
    ),
    "Seasonal Offers": (
        "প্রস্তুতি চলছে! তাকওয়া মশলা বাজারের প্রথম ব্যাচের ঘানির সরিষার তেল ও মশলার প্রি-বুকিং তালিকা "
        "তৈরি হচ্ছে। কোনো অগ্রিম ছাড়াই প্রি-বুকিং দিতে ইনবক্স করুন।"
    ),
    "Business Updates": (
        "তাকওয়া মশলা বাজার — খুব শীঘ্রই ঈশ্বরদী, পাবনা থেকে সারা বাংলাদেশে ক্যাশ অন ডেলিভারি সেবা "
        "নিয়ে আসছে। আমাদের নতুন আপডেট পেতে পেজটি ফলো করে সাথে থাকুন।"
    ),
}

DEFAULT_REEL_SCRIPTS: tuple[str, ...] = (
    (
        "🎬 বিকালের রিলস স্ক্রিপ্ট (১৫ সেকেন্ড):\n"
        "• দৃশ্য ১ (০-৪ সেকেন্ড): কাঠের ঘানি ঘুরছে ও সোনালি খাঁটি সরিষার তেল গড়িয়ে পড়ছে (ক্লোজআপ)।\n"
        "• দৃশ্য ২ (৪-১০ সেকেন্ড): ভয়েসওভার — 'বাজারের ভেজাল তেল নয়, পরিবারের সুস্থতার জন্য খুব শীঘ্রই "
        "আসছে তাকওয়া মশলা বাজারের খাঁটি ঘানির সরিষার তেল!'\n"
        "• দৃশ্য ৩ (১০-১৫ সেকেন্ড): প্যাকিং ও টেক্সট কার্ড — 'আসন্ন লঞ্চ | প্রি-অর্ডারের জন্য ইনবক্স করুন'।\n"
        "📝 ক্যাপশন: খুব শীঘ্রই আসছে ১০০% খাঁটি কাঠের ঘানির সরিষার তেল! "
        "প্রি-বুকিং করতে ইনবক্স করুন। #Reels #TaqwaMasalaBazar"
    ),
    (
        "🎬 বিকালের রিলস স্ক্রিপ্ট (১৫ সেকেন্ড):\n"
        "• দৃশ্য ১ (০-৫ সেকেন্ড): শুকনো লাল মরিচ ও কাঁচা হলুদ রোদে শুকানো ও গুঁড়া করার দৃশ্য।\n"
        "• দৃশ্য ২ (৫-১১ সেকেন্ড): ভয়েসওভার — 'কোনো বাড়তি রং বা কেমিক্যাল ছাড়াই শতভাগ বিশুদ্ধ মশলা নিয়ে "
        "ঈশ্বরদী থেকে আসছে তাকওয়া মশলা বাজার।'\n"
        "• দৃশ্য ৩ (১১-১৫ সেকেন্ড): পেজ লোগো + '+880 1764-764129'। টেক্সট: 'শীঘ্রই আসছে'। \n"
        "📝 ক্যাপশন: ভেজালমুক্ত খাঁটি হলুদ-মরিচের প্রতিশ্রুতি নিয়ে আসছে তাকওয়া মশলা বাজার। "
        "পেজ ফলো করে রাখুন! #খাঁটি_মশলা #ঈশ্বরদী"
    ),
)


PHOTO_THEMES: dict[str, tuple[str, str]] = {
    "01_mustard_oil": (
        "Mustard Oil Quality",
        "সোনালি খাঁটি সরিষার তেলের বোতল ও সরিষার দানা নিয়ে ঘরোয়া গল্প বা স্বাদ-মানের কথা",
    ),
    "02_spices_bowls": (
        "Spice Purity",
        "বাড়তি রং ছাড়া বিশুদ্ধ হলুদ ও মরিচ গুঁড়ার আসল ঘ্রাণ এবং রান্নার গল্প",
    ),
    "03_ghani_craft": (
        "Traditional Ghani Production",
        "কাঠের ঘানিতে ধীরে ধীরে ঠান্ডা চাপে তেল ভাঙানোর গ্রামীণ ঐতিহ্য ও পরিশ্রমের গল্প",
    ),
}

DAILY_STORY_THEMES: tuple[tuple[str, str, str], ...] = (
    (
        "Traditional Ghani Production",
        "কাঠের ঘানিতে ঠান্ডা চাপে ধীরে ধীরে প্রথম চাপের তেল বের করার ঐতিহ্য ও পুষ্টিগুণ",
        (
            "Photorealistic warm morning sunlight photography of a traditional Bengali wooden "
            "mustard oil ghani press with golden mustard oil flowing into a brass bowl, "
            "rustic village workshop, no text"
        ),
    ),
    (
        "Mustard Oil Quality",
        "সকালের গরম ভাত, আলু ভর্তা বা শুঁটকি ভুনায় খাঁটি ঘানির সরিষার তেলের ঝাঁঝালো স্বাদ",
        (
            "Photorealistic overhead Bangladeshi breakfast table with steaming rice, mashed "
            "potato bhorta drizzled with golden mustard oil, red chili and green chili beside "
            "a clear glass bottle of mustard oil, natural daylight, no text"
        ),
    ),
    (
        "Spice Purity",
        "কাঁচা হলুদ রোদে শুকিয়ে খাঁটি হলুদ গুঁড়া তৈরির গল্প এবং ভেজাল রং ছাড়া রান্নার তৃপ্তি",
        (
            "Photorealistic warm daylight studio shot of bright golden dried turmeric roots "
            "beside a ceramic bowl of pure vibrant turmeric powder on a woven mat, "
            "natural shadows, no text"
        ),
    ),
    (
        "Customer Education",
        "ঘরে বসেই খাঁটি সরিষার তেল চেনার সহজ উপায় (ঝাঁঝ, প্রাকৃতিক রং ও ঠান্ডা চাপের পরীক্ষা)",
        (
            "Photorealistic close-up of pure amber-gold mustard oil poured into a small glass "
            "spoon next to fresh yellow and brown mustard seeds on a dark wooden table, "
            "clean studio daylight, no text"
        ),
    ),
    (
        "Spice Purity",
        "রোদে শুকানো লাল মরিচ বাছাই ও ঝাঁঝালো মরিচ গুঁড়ার আসল ঘ্রাণ নিয়ে ঘরোয়া রান্নার গল্প",
        (
            "Photorealistic rustic wooden bowl filled with sun-dried whole red chilies beside "
            "finely ground crimson chili powder in natural sunlight, clean food photography, "
            "no text"
        ),
    ),
    (
        "Business Updates",
        "ঈশ্বরদী, পাবনা থেকে সারা বাংলাদেশে খাঁটি পণ্য পৌঁছে দেওয়ার প্রস্তুতি ও ক্রেতাদের ভালোবাসা",
        (
            "Photorealistic flatlay of neat glass bottles of golden mustard oil and small spice "
            "jars packed carefully with jute twine and mustard flowers on a wooden counter, "
            "warm natural light, no text"
        ),
    ),
    (
        "Seasonal Offers",
        "সরিষার ক্ষেত থেকে সরাসরি বাছাই করা দানা—নতুন ব্যাচের ঘানির তেল ও মশলার প্রস্তুতি",
        (
            "Photorealistic golden mustard flower field at sunrise in rural Bangladesh with a "
            "small wooden bowl of harvested mustard seeds in foreground, crisp natural "
            "photography, no text"
        ),
    ),
    (
        "Mustard Oil Quality",
        "মাছ ভাজা বা ইলিশ ভাপায় এক চামচ খাঁটি দেশি সরিষার তেলের জাদু ও ঘরোয়া রেসিপির আড্ডা",
        (
            "Photorealistic Bengali kitchen scene with marinated hilsha fish pieces and golden "
            "mustard oil in a ceramic bowl alongside fresh green chilies and turmeric, "
            "soft warm lighting, no text"
        ),
    ),
)


class ContentGenerator(Protocol):
    """Protocol for generating daily AI social posts and Reels scripts."""

    async def generate_morning_caption(
        self,
        *,
        category: str,
        launch_mode: str,
        slot: str = "morning",
        recent_captions: list[str] | None = None,
        photo_focus: str | None = None,
    ) -> str:
        """Generate a human-sounding daily post caption tailored to photo and slot."""
        ...

    async def generate_afternoon_reel(self, *, topic_seed: int, launch_mode: str) -> str:
        """Generate a 15-second afternoon Reel script & caption."""
        ...


class GeminiContentGenerator:
    """Gemini-powered natural human-toned Bengali content writer (with optional fallback)."""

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

    def _ask_sync(self, prompt: str) -> str:
        if self._client is None:
            raise RuntimeError("Primary Gemini client is not configured.")
        interaction = self._client.interactions.create(model=self._model, input=prompt)
        text = getattr(interaction, "output_text", None)
        if not text:
            raise RuntimeError("Gemini returned empty caption text.")
        return str(text).strip()

    async def _generate_text(self, prompt: str) -> str:
        if self._client is not None:
            try:
                return await asyncio.to_thread(self._ask_sync, prompt)
            except Exception as exc:
                if self._fallback_client is None:
                    raise
                logger.warning("Primary Gemini content failed (%s); trying fallback gateway.", exc)
        return await self._fallback_client.complete_text(prompt, temperature=0.5)

    async def generate_morning_caption(
        self,
        *,
        category: str,
        launch_mode: str,
        slot: str = "morning",
        recent_captions: list[str] | None = None,
        photo_focus: str | None = None,
    ) -> str:
        status_note = (
            "ব্যবসা এখনো পুরোপুরি চালু হয়নি—আগামী কয়েক মাসের মধ্যে শুরু হবে। তাই কখনোই বলবে না "
            "'এখনই স্টকে আছে'; বরং সহজভাবে জানাবে প্রস্তুতি চলছে, আর কেউ চাইলে আগে থেকে প্রি-অর্ডার বা "
            "নক দিয়ে রাখতে পারে।"
            if launch_mode == "prelaunch"
            else "পণ্য এখন নিয়মিত স্টকে আছে ও সারা দেশে ক্যাশ অন ডেলিভারি দেওয়া হচ্ছে।"
        )
        time_context = "সকালবেলার আন্তরিক লেখা" if slot == "morning" else "সন্ধ্যার ঘরোয়া লেখা"
        focus_note = photo_focus or category
        avoid_block = ""
        if recent_captions:
            snippets = "\n".join(f"- {c[:120]}" for c in recent_captions[:5])
            avoid_block = (
                "\nআগের এই পোস্টগুলোর সাথে কোনো শুরুর লাইন, কথা বা ধাঁচ মেলাবে না "
                "(সম্পূর্ণ নতুন বিষয় ও ভিন্ন শুরু হতে হবে):\n"
                f"{snippets}\n"
            )
        prompt = (
            "তুমি 'তাকওয়া মশলা বাজার' (ঈশ্বরদী, পাবনা)-এর প্রতিষ্ঠাতা হিসেবে নিজেই ফেসবুকে লিখছ।\n"
            f"সময় ও ধরন: {time_context} | ছবির বিষয়: {focus_note}\n"
            f"বাস্তব অবস্থা: {status_note}\n"
            f"{avoid_block}\n"
            "কঠোর লেখার নিয়ম (AI ভাব একদম বাদ দাও):\n"
            "১. সাধারণ মানুষ ফেসবুকে যেভাবে নিজের ছোট ব্যবসা বা ঘানির কথা মনের মতো সহজ বাংলায় লেখে, "
            "ঠিক সেভাবে ২ থেকে ৪ ছোট লাইনে লেখো।\n"
            "২. কোনো Markdown (**বোল্ড**, ###), 'অবশ্যই!', 'এক নতুন যাত্রা', রোবটিক বিজ্ঞাপনী শব্দ বা "
            "গাদাখানেক ইমোজি দেবে না (সর্বোচ্চ ০ বা ১টি সাধারণ ইমোজি)।\n"
            "৩. পাঠককে এনগেজ রাখতে ও পেজের ফলোয়ার বাড়াতে শেষে একদম স্বাভাবিক ও ভদ্রভাবে ছোট্ট একটি "
            "প্রশ্ন রাখো (যাতে মানুষ কমেন্ট করে), আর চাইলে প্রিয়জনের সাথে শেয়ার বা নিয়মিত আপডেটের জন্য "
            "পেজটি ফলো করে রাখার কথা সহজভাবে উল্লেখ করো। শেষে মাত্র ১–২টি সহজ হ্যাশট্যাগ দাও।"
        )
        try:
            text = await self._generate_text(prompt)
            return text.replace("**", "").strip()
        except Exception as exc:
            logger.warning("Gemini caption fallback for %s: %s", category, exc)
            return generate_factual_caption(category, launch_mode=launch_mode)

    async def generate_afternoon_reel(self, *, topic_seed: int, launch_mode: str) -> str:
        status_note = (
            "প্রি-লঞ্চ অবস্থা: ব্যবসা সামনে আসছে, ক্রেতা চাইলে প্রি-অর্ডার/ফলো রাখতে পারবে।"
            if launch_mode == "prelaunch"
            else "লাইভ অবস্থা: এখন অর্ডার নেওয়া হচ্ছে।"
        )
        prompt = (
            f"তুমি 'তাকওয়া মশলা বাজার' (ঈশ্বরদী, পাবনা)-এর শর্ট ফেসবুক রিলস (১৫ সেকেন্ড) স্ক্রিপ্ট লেখক।\n"
            f"অবস্থা: {status_note}\n"
            "বিকালের জন্য একটি ১৫ সেকেন্ডের ছোট রিলস ভিডিও প্ল্যান তৈরি করো:\n"
            "১. ৩টি ছোট দৃশ্য (০-৫, ৫-১০, ১০-১৫ সেকেন্ড)\n"
            "২. সংক্ষিপ্ত বাংলা ভয়েসওভার\n"
            "৩. রেডি বাংলা ক্যাপশন ও হ্যাশট্যাগ।"
        )
        try:
            return await self._generate_text(prompt)
        except Exception as exc:
            logger.warning("Gemini reel script fallback: %s", exc)
            return DEFAULT_REEL_SCRIPTS[topic_seed % len(DEFAULT_REEL_SCRIPTS)]


def generate_factual_caption(
    category: str,
    custom_note: str | None = None,
    *,
    launch_mode: str = "live",
) -> str:
    """Generate a factual Bengali post caption matching current launch mode."""
    if category not in CONTENT_CATEGORIES:
        raise ValueError(f"Unsupported content category: {category}")
    source = PRELAUNCH_CAPTIONS if launch_mode == "prelaunch" else DEFAULT_CAPTIONS
    base = source[category]
    if custom_note:
        return f"{base}\n\n{custom_note.strip()}"
    return base


class AutoPostAutomation:
    """Manages content calendar drafts, owner approval, and idempotent Meta publishing."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        meta_client: MetaClient,
        notification_service: NotificationService | None = None,
        content_generator: ContentGenerator | None = None,
        image_service: ImageGeneratorAdapter | None = None,
        media_dir: Path | None = None,
        media_library_dir: Path | None = None,
        prefer_ai_images: bool = False,
    ) -> None:
        self._session_factory = session_factory
        self._meta = meta_client
        self._notifier = notification_service
        self._content_gen = content_generator
        self._image_service = image_service
        self._media_dir = media_dir or Path("media/generated")
        self._library_dir = media_library_dir
        self._prefer_ai_images = prefer_ai_images

    async def schedule_post(
        self,
        *,
        idempotency_key: str,
        category: str,
        publish_at: datetime,
        caption: str | None = None,
        media_path: str | None = None,
        owner_approved: bool = False,
    ) -> ScheduledPost:
        """Create a scheduled post draft (idempotent by idempotency_key)."""
        if category not in CONTENT_CATEGORIES:
            raise ValueError(f"Unsupported content category: {category}")
        resolved_caption = caption or generate_factual_caption(category)

        async with self._session_factory() as session:
            existing = (
                await session.execute(
                    select(ScheduledPost).where(ScheduledPost.idempotency_key == idempotency_key)
                )
            ).scalar_one_or_none()
            if existing is not None:
                return existing

            post = ScheduledPost(
                idempotency_key=idempotency_key,
                category=category,
                caption=resolved_caption,
                media_path=media_path,
                owner_approved=owner_approved,
                publish_at=publish_at,
                status="APPROVED" if owner_approved else "DRAFT",
            )
            session.add(post)
            await session.commit()
            await session.refresh(post)
            return post

    async def approve_post(self, *, post_id: int) -> ScheduledPost:
        """Mark a drafted or failed post as owner-approved for publishing."""
        async with self._session_factory() as session:
            post = (
                await session.execute(select(ScheduledPost).where(ScheduledPost.id == post_id))
            ).scalar_one()
            if post.status == "PUBLISHED":
                return post
            post.owner_approved = True
            post.status = "APPROVED"
            await session.commit()
            await session.refresh(post)
            return post

    async def publish_due_posts(self, *, now: datetime | None = None) -> dict[str, int]:
        """Publish approved due posts once; report failures without duplicating."""
        current_time = now or datetime.now(UTC)
        summary = {"published": 0, "failed": 0}

        async with self._session_factory() as session:
            due_posts = (
                await session.execute(
                    select(ScheduledPost).where(
                        ScheduledPost.owner_approved.is_(True),
                        ScheduledPost.status == "APPROVED",
                        ScheduledPost.publish_at <= current_time,
                    )
                )
            ).scalars().all()
            post_ids = [p.id for p in due_posts]

        for post_id in post_ids:
            async with self._session_factory() as session:
                post = (
                    await session.execute(select(ScheduledPost).where(ScheduledPost.id == post_id))
                ).scalar_one()
                if post.status != "APPROVED" or not post.owner_approved:
                    continue
                try:
                    resp = await self._meta.publish_page_post(
                        caption=post.caption,
                        media_path=post.media_path,
                    )
                    post.status = "PUBLISHED"
                    post.fb_post_id = str(resp.get("id", ""))
                    session.add(
                        AuditLog(
                            actor="auto_post",
                            action="post_published",
                            entity_type="scheduled_post",
                            entity_id=str(post.id),
                            details_json=post.fb_post_id,
                        )
                    )
                    await session.commit()
                    summary["published"] += 1
                except Exception as exc:
                    post.status = "FAILED"
                    session.add(
                        AuditLog(
                            actor="auto_post",
                            action="post_publish_failed",
                            entity_type="scheduled_post",
                            entity_id=str(post.id),
                            details_json=str(exc)[:300],
                        )
                    )
                    await session.commit()
                    summary["failed"] += 1
                    if self._notifier is not None:
                        await self._notifier.notify_owner(
                            event_type="system_failure",
                            title="Facebook অটো-পোস্ট ব্যর্থ হয়েছে",
                            details=f"Post ID {post.id}: {exc}",
                        )

        return summary

    async def generate_daily_posts(
        self,
        *,
        target_date: date | None = None,
        launch_mode: str = "prelaunch",
        include_reel: bool = True,
        owner_auto_approve: bool = False,
        notify_owner: bool = True,
        slot: str = "morning",
    ) -> list[ScheduledPost]:
        """Generate morning/evening photo+text post (+ optional Reel script) for target_date."""
        dhaka_today = target_date or datetime.now(DHAKA_TZ).date()
        date_str = dhaka_today.isoformat()
        cat_offset = 0 if slot == "morning" else 3
        category = CONTENT_CATEGORIES[
            (dhaka_today.toordinal() + cat_offset) % len(CONTENT_CATEGORIES)
        ]
        created_posts: list[ScheduledPost] = []

        slot_hour = 7 if slot == "morning" else 19
        morning_key = f"daily:{date_str}:{slot}"
        morning_publish_at = datetime.combine(
            dhaka_today, time(slot_hour, 0), tzinfo=DHAKA_TZ
        ).astimezone(UTC)
        async with self._session_factory() as session:
            existing_morning = (
                await session.execute(
                    select(ScheduledPost).where(ScheduledPost.idempotency_key == morning_key)
                )
            ).scalar_one_or_none()

        if existing_morning is None:
            slot_index = dhaka_today.toordinal() * 2 + (0 if slot == "morning" else 1)
            theme_cat, theme_focus, theme_img_prompt = DAILY_STORY_THEMES[
                slot_index % len(DAILY_STORY_THEMES)
            ]
            category = theme_cat
            photo_focus: str | None = theme_focus
            media_path_str: str | None = None

            if self._prefer_ai_images and self._image_service is not None:
                img_target = self._media_dir / f"{slot}_{date_str}.jpg"
                try:
                    saved_img = await self._image_service.generate_promo_image(
                        prompt=theme_img_prompt,
                        output_path=img_target,
                    )
                    media_path_str = str(saved_img)
                except Exception as exc:
                    logger.warning("Daily AI image unavailable (%s); checking library.", exc)

            if (
                media_path_str is None
                and self._library_dir is not None
                and self._library_dir.exists()
            ):
                candidates = sorted(
                    p
                    for p in self._library_dir.iterdir()
                    if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
                )
                if candidates:
                    chosen = candidates[slot_index % len(candidates)]
                    media_path_str = str(chosen)
                    for key_prefix, (mapped_cat, mapped_focus) in PHOTO_THEMES.items():
                        if chosen.stem.startswith(key_prefix):
                            category = mapped_cat
                            photo_focus = mapped_focus
                            break

            if (
                media_path_str is None
                and self._image_service is not None
                and not self._prefer_ai_images
            ):
                img_target = self._media_dir / f"{slot}_{date_str}.png"
                try:
                    saved_img = await self._image_service.generate_promo_image(
                        prompt=theme_img_prompt,
                        output_path=img_target,
                    )
                    media_path_str = str(saved_img)
                except Exception as exc:
                    logger.warning("Daily AI image unavailable (%s); posting text-only.", exc)

            # 2. Fetch recent captions to guarantee zero repetition
            async with self._session_factory() as session:
                recent_rows = (
                    await session.execute(
                        select(ScheduledPost.caption)
                        .order_by(ScheduledPost.id.desc())
                        .limit(5)
                    )
                ).scalars().all()
            recent_captions = [str(c) for c in recent_rows if c]

            if self._content_gen is not None:
                morning_caption = await self._content_gen.generate_morning_caption(
                    category=category,
                    launch_mode=launch_mode,
                    slot=slot,
                    recent_captions=recent_captions,
                    photo_focus=photo_focus,
                )
            else:
                morning_caption = generate_factual_caption(category, launch_mode=launch_mode)

            morning_post = await self.schedule_post(
                idempotency_key=morning_key,
                category=category,
                publish_at=morning_publish_at,
                caption=morning_caption,
                media_path=media_path_str,
                owner_approved=owner_auto_approve,
            )
            created_posts.append(morning_post)

        if include_reel:
            afternoon_key = f"daily:{date_str}:afternoon_reel"
            afternoon_publish_at = datetime.combine(
                dhaka_today, time(17, 0), tzinfo=DHAKA_TZ
            ).astimezone(UTC)
            async with self._session_factory() as session:
                existing_reel = (
                    await session.execute(
                        select(ScheduledPost).where(
                            ScheduledPost.idempotency_key == afternoon_key
                        )
                    )
                ).scalar_one_or_none()

            if existing_reel is None:
                if self._content_gen is not None:
                    reel_caption = await self._content_gen.generate_afternoon_reel(
                        topic_seed=dhaka_today.toordinal(),
                        launch_mode=launch_mode,
                    )
                else:
                    reel_caption = DEFAULT_REEL_SCRIPTS[
                        dhaka_today.toordinal() % len(DEFAULT_REEL_SCRIPTS)
                    ]
                reel_post = await self.schedule_post(
                    idempotency_key=afternoon_key,
                    category="Business Updates",
                    publish_at=afternoon_publish_at,
                    caption=reel_caption,
                    media_path=None,
                    owner_approved=False,  # Reel scripts wait for owner video + /approve
                )
                created_posts.append(reel_post)

        if notify_owner and created_posts and self._notifier is not None:
            summary_lines = [f"তারিখ: {date_str} ({launch_mode} মোড)"]
            for p in created_posts:
                slot_label = (
                    "সকালের পোস্ট"
                    if "morning" in p.idempotency_key
                    else "বিকালের রিলস স্ক্রিপ্ট"
                )
                img_note = f" [ছবি: {p.media_path}]" if p.media_path else ""
                summary_lines.append(
                    f"\n--- পোস্ট ID #{p.id} ({slot_label}{img_note}) ---\n{p.caption[:350]}"
                )
            summary_lines.append(
                "\nস্বয়ংক্রিয়ভাবে অনুমোদিত ও শিডিউলড!"
                if owner_auto_approve
                else "\nঅনুমোদন করতে লিখুন: /approve <Post ID>"
            )
            await self._notifier.notify_owner(
                event_type="daily_post_drafts",
                title="আজকের এআই দৈনিক পোস্ট ড্রাফট তৈরি হয়েছে",
                details="\n".join(summary_lines),
            )

        return created_posts
