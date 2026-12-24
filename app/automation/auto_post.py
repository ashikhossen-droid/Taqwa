"""Scheduled Facebook auto-posting with owner approval, retries, and deduplication."""

import asyncio
import hashlib
import inspect
import json
import logging
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from google import genai
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import AuditLog, ScheduledPost
from app.services.image_service import ImageGeneratorAdapter, apply_corner_logo_badge
from app.services.meta_client import MetaClient
from app.services.notification_service import NotificationService
from app.services.owner_preferences import format_owner_instructions_block
from app.services.seasonal_calendar import (
    compute_prompt_variation,
    get_bangladesh_season_context,
    pick_seasonal_theme,
)

logger = logging.getLogger(__name__)
DHAKA_TZ = ZoneInfo("Asia/Dhaka")
AUTO_PUBLISH_FILE = (
    Path(__file__).resolve().parent.parent.parent / "data" / "auto_publish.txt"
)
POSTED_IMAGE_HASHES_FILE = (
    Path(__file__).resolve().parent.parent.parent / "data" / "posted_image_hashes.json"
)


def compute_image_signature(image_path: Path) -> tuple[str, str]:
    """Compute (sha256_hex, 64-bit grayscale dhash_hex) for duplicate image detection."""
    raw = image_path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    bits = 0
    with Image.open(image_path) as src:
        gray = src.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
        raw_pixels = (
            gray.get_flattened_data() if hasattr(gray, "get_flattened_data") else gray.getdata()
        )
        px = list(raw_pixels)
        for row in range(8):
            row_start = row * 9
            for col in range(8):
                bits = (bits << 1) | int(px[row_start + col] > px[row_start + col + 1])
    return sha, f"{bits:016x}"


def _dhash_distance(hex_a: str, hex_b: str) -> int:
    return (int(hex_a, 16) ^ int(hex_b, 16)).bit_count()


def _is_signature_duplicate(
    cand_sha: str,
    cand_dhash: str,
    history: list[dict[str, str]],
) -> bool:
    is_flat = cand_dhash == "0" * 16
    for entry in history:
        if entry.get("sha256") == cand_sha:
            return True
        prev_dhash = str(entry.get("dhash") or "")
        if not is_flat and len(prev_dhash) == 16 and prev_dhash != "0" * 16:
            if _dhash_distance(cand_dhash, prev_dhash) <= 6:
                return True
    return False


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
        "কাঠের ঘানিতে প্রথম চাপে ভাঙানো খাঁটি দেশি সরিষার তেলের ঝাঁঝ আর স্বাদই আলাদা। "
        "খুব শীঘ্রই ঈশ্বরদী থেকে আসছে তাকওয়া মশলা বাজার! খাঁটি তেল নিয়ে আপনার কী মতামত? "
        "পেজটি ফলো করে সাথে থাকলে খুব খুশি হব।\n"
        "#তাকওয়া_মশলা_বাজার #খাঁটি_সরিষার_তেল"
    ),
    "Mustard Oil Quality": (
        "আচ্ছা বলুন তো, রান্নাঘরে আসল সরিষার তেল চেনার সবচেয়ে সহজ উপায় কোনটা? "
        "খুব শীঘ্রই আসছে তাকওয়া মশলা বাজার—আপনাদের মতামত ও অভিজ্ঞতা কমেন্টে জানান, আর পেজটি ফলো করে পাশে থাকুন।\n"
        "#তাকওয়া_মশলা_বাজার #খাঁটি_খাবার"
    ),
    "Spice Purity": (
        "কোনো বাড়তি রং বা ভেজাল ছাড়াই খাঁটি হলুদ ও মরিচের গুঁড়ার আসল ঘ্রাণ কেমন হওয়া উচিত, তা নিয়ে আমরা কাজ করছি। "
        "আমরা খুব শীঘ্রই আসছি! পরিবারের সুস্থতার কথা ভেবে লেখাটি শেয়ার ও পেজ ফলো করে রাখুন।\n"
        "#তাকওয়া_মশলা_বাজার #খাঁটি_মশলা"
    ),
    "Product Information": (
        "দেশি কাঠের ঘানির সরিষার তেল আর খাঁটি হলুদ-মরিচ গুঁড়া—আপনার পরিবারের জন্য "
        "কোন সাইজের প্যাক সবচেয়ে সুবিধাজনক হবে বলে মনে করেন? "
        "কমেন্টে আপনার মূল্যবান মতামত জানান, খুব শীঘ্রই আসছি আমরা!\n"
        "#তাকওয়া_মশলা_বাজার #ঈশ্বরদী"
    ),
    "Customer Education": (
        "বাজারের ভিড়ে খাঁটি মশলা ও ঘানির তেল চিনে নেওয়া সত্যিই কঠিন। আপনি কেনার সময় কোন বিষয়টা আগে দেখেন? "
        "আপনাদের মতামত আমাদের পথচলায় অনেক গুরুত্বপূর্ণ। নতুন আপডেট পেতে পেজটি ফলো করে রাখুন।\n"
        "#তাকওয়া_মশলা_বাজার #সচেতনতা"
    ),
    "Seasonal Offers": (
        "আসন্ন মৌসুমকে সামনে রেখে গ্রামীণ কাঠের ঘানির কাজ ও খাঁটি মশলা তৈরির প্রস্তুতি চলছে জোরেশোরে। "
        "মৌসুম এলেই নতুন দানা ও খাঁটি স্বাদ নিয়ে তাকওয়া মশলা বাজার আসছে আপনাদের রান্নাঘরে! "
        "কমেন্টে জানান কেমন আশা করেন।\n"
        "#তাকওয়া_মশলা_বাজার #দেশি_ঐতিহ্য"
    ),
    "Business Updates": (
        "তাকওয়া মশলা বাজার — খাঁটি ও ভেজালমুক্ত পণ্যের প্রতিশ্রুতি নিয়ে খুব শীঘ্রই আসছে। "
        "আমাদের মানোন্নয়নে আপনার যেকোনো পরামর্শ বা মতামত আমাদের কাছে অনেক গুরুত্বপূর্ণ। পেজটি ফলো দিয়ে সাথেই থাকুন।\n"
        "#তাকওয়া_মশলা_বাজার #খাঁটি_ঘানির_তেল"
    ),
}

DEFAULT_REEL_SCRIPTS: tuple[str, ...] = (
    (
        "🎬 বিকালের রিলস স্ক্রিপ্ট (১৫ সেকেন্ড):\n"
        "• দৃশ্য ১ (০-৪ সেকেন্ড): কাঠের ঘানি ঘুরছে ও সোনালি খাঁটি সরিষার তেল গড়িয়ে পড়ছে (ক্লোজআপ)।\n"
        "• দৃশ্য ২ (৪-১০ সেকেন্ড): ভয়েসওভার — 'পরিবারের সুস্থতার কথা ভেবে খাঁটি ঘানির সরিষার তেল নিয়ে "
        "খুব শীঘ্রই আসছে তাকওয়া মশলা বাজার!'\n"
        "• দৃশ্য ৩ (১০-১৫ সেকেন্ড): প্যাকিং ও টেক্সট কার্ড — 'খুব শীঘ্রই আসছি | আপনার মতামত কমেন্টে জানান'।\n"
        "📝 ক্যাপশন: খুব শীঘ্রই আসছে ১০০% খাঁটি কাঠের ঘানির সরিষার তেল! "
        "আপনার মতামত কমেন্টে জানান ও পেজটি ফলো করে রাখুন। #Reels #TaqwaMasalaBazar"
    ),
    (
        "🎬 বিকালের রিলস স্ক্রিপ্ট (১৫ সেকেন্ড):\n"
        "• দৃশ্য ১ (০-৫ সেকেন্ড): শুকনো লাল মরিচ ও কাঁচা হলুদ রোদে শুকানো ও গুঁড়া করার দৃশ্য।\n"
        "• দৃশ্য ২ (৫-১১ সেকেন্ড): ভয়েসওভার — 'কোনো বাড়তি রং বা ভেজাল ছাড়াই খাঁটি মশলা নিয়ে "
        "খুব শীঘ্রই আসছে তাকওয়া মশলা বাজার।'\n"
        "• দৃশ্য ৩ (১১-১৫ সেকেন্ড): পেজ লোগো। টেক্সট: 'আপনার মতামতই আমাদের অনুপ্রেরণা — পেজ ফলো করুন'। \n"
        "📝 ক্যাপশন: ভেজালমুক্ত খাঁটি হলুদ-মরিচ নিয়ে খুব শীঘ্রই আসছি। "
        "আপনি কেমন মশলা চান কমেন্টে জানান ও পেজটি ফলো করে রাখুন! #খাঁটি_মশলা #তাকওয়া_মশলা_বাজার"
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
    "04_turmeric_chili": (
        "Spice Purity",
        "মাটির বাটিতে রাখা খাঁটি হলুদ ও শুকনা লাল মরিচ গুঁড়ার রং ও ভেজালমুক্ত মানের গল্প",
    ),
    "05_glass_bottles_oil": (
        "Product Information",
        "কাঁচের বোতলে সংরক্ষিত খাঁটি ঘানির সরিষার তেল ও বাছাই করা সরিষার দানার পরিচিতি",
    ),
    "06_rural_kitchen_cooking": (
        "Customer Education",
        "বাঙালি রান্নাঘরে খাঁটি সরিষার তেলের ঝাঁঝ, স্বাদ ও স্বাস্থ্যকর রান্নার ঘরোয়া অভিজ্ঞতা",
    ),
    "07_mustard_harvest": (
        "Seasonal Offers",
        "সরিষা ক্ষেত ও বাঁশের কুলায় বাছাই করা সোনালি সরিষার দানা থেকে তেল তৈরির প্রস্তুতির গল্প",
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
        page_insights_summary: str | None = None,
        topic_hint: str | None = None,
        visual_grounding: str | None = None,
        seasonal_context: str | None = None,
    ) -> str:
        status_note = (
            "ব্যবসা এখনো পুরোপুরি বিক্রি/ডেলিভারি শুরু করেনি। কঠোর নিয়ম: কখনোই বলবে না কয় মাস পর শুরু হবে "
            "(৫-৬ মাস বা কয়েক মাস উল্লেখ করবে না), এবং কখনোই এখন কোনো অর্ডার বা প্রি-অর্ডার নেওয়ার কথা বলবে না। "
            "শুধু বলবে আমরা খুব শীঘ্রই আসছি, ক্রেতাদের সাথে ঘরোয়াভাবে আলোচনা করবে আর জানাবে তাদের মতামত ও "
            "পরামর্শ আমাদের কাছে অনেক গুরুত্বপূর্ণ।"
            if launch_mode == "prelaunch"
            else "পণ্য এখন নিয়মিত স্টকে আছে ও সারা দেশে ক্যাশ অন ডেলিভারি দেওয়া হচ্ছে।"
        )
        time_context = (
            "সকালবেলার আন্তরিক লেখা"
            if slot == "morning"
            else ("দুপুর/বিকালের ঘরোয়া লেখা" if slot.startswith("at_1") else "সন্ধ্যার ঘরোয়া লেখা")
        )
        focus_note = photo_focus or category
        avoid_block = ""
        if recent_captions:
            snippets = "\n".join(f"- {c[:120]}" for c in recent_captions[:5])
            avoid_block = (
                "\nআগের এই পোস্টগুলোর সাথে কোনো শুরুর লাইন, কথা বা ধাঁচ মেলাবে না "
                "(সম্পূর্ণ নতুন বিষয় ও ভিন্ন শুরু হতে হবে):\n"
                f"{snippets}\n"
            )
        insights_block = ""
        if page_insights_summary:
            insights_block = (
                "\nফেসবুক পেজের সাম্প্রতিক এনগেজমেন্ট বিশ্লেষণ "
                "(যে পোস্টগুলোতে মানুষ বেশি লাইক, কমেন্ট ও শেয়ার করেছে):\n"
                f"{page_insights_summary}\n"
                "এই বিশ্লেষণ থেকে বোঝো পাঠকরা কী পছন্দ করছে, আর সে অনুযায়ী রিচ, "
                "কমেন্ট ও শেয়ার বাড়ানোর উপযোগী বিষয় বাছো।\n"
            )
        owner_notes = format_owner_instructions_block()
        owner_section = f"\n{owner_notes}\n" if owner_notes else ""
        topic_section = (
            f"\nমালিকের বিশেষ অনুরোধ/পোস্টের বিষয়: {topic_hint}\n" if topic_hint else ""
        )
        season_section = (
            f"\nবাংলাদেশ মৌসুম ও ফসল-সচেতনতা (অবশ্যই মানবে):\n{seasonal_context}\n"
            if seasonal_context
            else ""
        )
        visual_section = (
            "\nছবির বাস্তব দৃশ্য (Vision AI যাচাইকৃত — লেখায় অবশ্যই ছবির এই আসল দৃশ্যের সাথে "
            "১০০% মিল রাখবে; ছবিতে নেই এমন কোনো দানা, ভাত-ভর্তা বা ফসল কাটার দৃশ্য কল্পনা করে লিখবে না):\n"
            f"👉 {visual_grounding}\n"
            if visual_grounding
            else ""
        )
        prompt = (
            "তুমি 'তাকওয়া মশলা বাজার' (ঈশ্বরদী, পাবনা)-এর প্রতিষ্ঠাতা হিসেবে নিজেই ফেসবুকে লিখছ।\n"
            f"সময় ও ধরন: {time_context} | বিষয়: {focus_note}\n"
            f"বাস্তব অবস্থা: {status_note}\n"
            f"{season_section}"
            f"{visual_section}"
            f"{topic_section}"
            f"{owner_section}"
            f"{insights_block}"
            f"{avoid_block}\n"
            "কঠোর লেখার নিয়ম (AI ভাব একদম বাদ দাও):\n"
            "১. সাধারণ মানুষ ফেসবুকে যেভাবে নিজের ঘানির তেল ও মশলার কথা মনের মতো সহজ বাংলায় লেখে, "
            "ঠিক সেভাবে ২ থেকে ৪ ছোট লাইনে লেখো—যাতে পড়লে মানুষের নিজের লেখা মনে হয়।\n"
            "২. কোনো Markdown (**বোল্ড**, ###), 'অবশ্যই!', 'এক নতুন যাত্রা', রোবটিক বিজ্ঞাপনী শব্দ বা "
            "গাদাখানেক ইমোজি দেবে না (সর্বোচ্চ ০ বা ১টি সাধারণ ইমোজি)।\n"
            "৩. মূল লক্ষ্য হলো পেজের রিচ, পরিচিতি ও ফলোয়ার বাড়ানো: তাই শেষে পাঠকদের মতামত জানতে চেয়ে "
            "স্বাভাবিক ও মন ছুঁয়ে যাওয়া ছোট্ট একটি প্রশ্ন রাখো (যাতে মানুষ কমেন্ট করে ও আলোচনায় জড়ায়), "
            "এবং প্রিয়জনদের মাঝে পেজটি শেয়ার ও ফলো দিয়ে পাশে থাকতে অনুরোধ করো। শেষে ১–২টি হ্যাশট্যাগ দাও।"
        )
        try:
            text = await self._generate_text(prompt)
            return text.replace("**", "").strip()
        except Exception as exc:
            logger.warning("Gemini caption fallback for %s: %s", category, exc)
            return generate_factual_caption(category, launch_mode=launch_mode)

    async def generate_afternoon_reel(
        self,
        *,
        topic_seed: int,
        launch_mode: str,
        page_insights_summary: str | None = None,
    ) -> str:
        status_note = (
            "প্রি-লঞ্চ অবস্থা: ব্যবসা খুব শীঘ্রই আসছে—কয় মাস পর তা বলবেন না এবং এখন কোনো অর্ডার বা প্রি-অর্ডার "
            "নেওয়ার কথা লিখবেন না; শুধু দর্শকদের মতামত চাইবেন এবং পেজ ফলো ও শেয়ার করতে বলবেন।"
            if launch_mode == "prelaunch"
            else "লাইভ অবস্থা: এখন অর্ডার নেওয়া হচ্ছে।"
        )
        insights_note = (
            f"\nপেজের শীর্ষ এনগেজড পোস্টের ধরন:\n{page_insights_summary}\n"
            if page_insights_summary
            else ""
        )
        prompt = (
            f"তুমি 'তাকওয়া মশলা বাজার' (ঈশ্বরদী, পাবনা)-এর শর্ট ফেসবুক রিলস (১৫ সেকেন্ড) স্ক্রিপ্ট লেখক।\n"
            f"অবস্থা: {status_note}{insights_note}\n"
            "বিকালের জন্য রিচ ও শেয়ার বাড়ানোর উপযোগী একটি ১৫ সেকেন্ডের ছোট রিলস ভিডিও প্ল্যান তৈরি করো:\n"
            "১. ৩টি ছোট দৃশ্য (০-৫, ৫-১০, ১০-১৫ সেকেন্ড)\n"
            "২. স্বাভাবিক মানবিক বাংলা ভয়েসওভার\n"
            "৩. কমেন্ট ও ফলোয়ার বাড়ানোর উপযোগী রেডি বাংলা ক্যাপশন ও ১-২টি হ্যাশট্যাগ।"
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
        hash_store_file: Path | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._meta = meta_client
        self._notifier = notification_service
        self._content_gen = content_generator
        self._image_service = image_service
        self._media_dir = media_dir or Path("media/generated")
        self._library_dir = media_library_dir
        self._prefer_ai_images = prefer_ai_images
        self._hash_store_file = hash_store_file or (
            (media_dir / "posted_image_hashes.json")
            if media_dir is not None
            else POSTED_IMAGE_HASHES_FILE
        )

    def _load_hash_history(self) -> list[dict[str, str]]:
        if not self._hash_store_file.exists():
            return []
        try:
            data = json.loads(self._hash_store_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [x for x in data if isinstance(x, dict)]
        except Exception:
            pass
        return []

    def _record_posted_image(
        self,
        image_path: Path,
        *,
        theme_key: str,
        post_key: str,
        base_image_path: Path | None = None,
    ) -> None:
        if not image_path.exists():
            return
        try:
            sha, dhash = compute_image_signature(image_path)
            base_sha, base_dhash = (
                compute_image_signature(base_image_path)
                if base_image_path is not None and base_image_path.exists()
                else (sha, dhash)
            )
        except Exception:
            return
        history = self._load_hash_history()
        history.append(
            {
                "sha256": sha,
                "dhash": dhash,
                "base_sha256": base_sha,
                "base_dhash": base_dhash,
                "theme_key": theme_key,
                "post_key": post_key,
                "file": image_path.name,
            }
        )
        history = history[-30:]
        self._hash_store_file.parent.mkdir(parents=True, exist_ok=True)
        self._hash_store_file.write_text(
            json.dumps(history, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def _is_image_duplicate(self, image_path: Path) -> bool:
        if not image_path.exists():
            return False
        history = self._load_hash_history()
        if not history:
            return False
        try:
            cand_sha, cand_dhash = compute_image_signature(image_path)
        except Exception:
            return False
        return _is_signature_duplicate(cand_sha, cand_dhash, history)

    def _is_library_candidate_used(self, image_path: Path) -> bool:
        history = self._load_hash_history()
        if not history:
            return False
        if any(entry.get("theme_key") == image_path.stem for entry in history):
            return True
        if self._is_image_duplicate(image_path):
            return True
        try:
            cand_sha, cand_dhash = compute_image_signature(image_path)
        except Exception:
            return False
        return any(entry.get("base_sha256") == cand_sha for entry in history) or (
            cand_dhash != "0" * 16
            and any(
                len(str(entry.get("base_dhash") or "")) == 16
                and str(entry.get("base_dhash")) != "0" * 16
                and _dhash_distance(cand_dhash, str(entry.get("base_dhash"))) <= 6
                for entry in history
            )
        )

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
        topic_hint: str | None = None,
    ) -> list[ScheduledPost]:
        """Generate scheduled/manual photo+text post (+ optional Reel) for target_date."""
        dhaka_today = target_date or datetime.now(DHAKA_TZ).date()
        date_str = dhaka_today.isoformat()
        created_posts: list[ScheduledPost] = []

        if slot == "morning":
            slot_hour, slot_minute, slot_offset = 7, 0, 0
        elif slot == "evening":
            slot_hour, slot_minute, slot_offset = 19, 0, 1
        elif slot.startswith("at_") and len(slot) == 7 and slot[3:].isdigit():
            slot_hour = int(slot[3:5]) % 24
            slot_minute = int(slot[5:7]) % 60
            slot_offset = slot_hour
        else:
            now_dhaka = datetime.now(DHAKA_TZ)
            slot_hour, slot_minute = now_dhaka.hour, now_dhaka.minute
            slot_offset = sum(ord(c) for c in slot) % 7

        category = CONTENT_CATEGORIES[
            (dhaka_today.toordinal() + slot_offset) % len(CONTENT_CATEGORIES)
        ]
        morning_key = f"daily:{date_str}:{slot}"
        morning_publish_at = datetime.combine(
            dhaka_today, time(slot_hour, slot_minute), tzinfo=DHAKA_TZ
        ).astimezone(UTC)
        async with self._session_factory() as session:
            existing_morning = (
                await session.execute(
                    select(ScheduledPost).where(ScheduledPost.idempotency_key == morning_key)
                )
            ).scalar_one_or_none()

        if existing_morning is None:
            slot_index = dhaka_today.toordinal() * 3 + slot_offset
            async with self._session_factory() as session:
                recent_meta_rows = (
                    await session.execute(
                        select(ScheduledPost.category, ScheduledPost.media_path)
                        .order_by(ScheduledPost.id.desc())
                        .limit(8)
                    )
                ).all()
            recent_categories = [str(row[0]) for row in recent_meta_rows if row[0]]
            hash_history = self._load_hash_history()
            avoid_theme_keys = [
                str(entry.get("theme_key") or "")
                for entry in reversed(hash_history[-5:])
                if entry.get("theme_key")
            ]

            season_info = get_bangladesh_season_context(dhaka_today, slot=slot)
            seasonal_theme = pick_seasonal_theme(
                season_info,
                slot=slot,
                topic_hint=topic_hint,
                recent_categories=recent_categories,
                avoid_theme_keys=avoid_theme_keys,
            )
            category = seasonal_theme.category
            photo_focus: str | None = (
                f"{seasonal_theme.story_focus_bn} ({topic_hint})"
                if topic_hint
                else seasonal_theme.story_focus_bn
            )
            varied_prompt, prompt_seed = compute_prompt_variation(
                seasonal_theme.image_prompt,
                target_date=dhaka_today,
                slot=slot,
            )
            theme_img_prompt = (
                f"{varied_prompt}, highlighting {topic_hint[:120]}"
                if topic_hint
                else varied_prompt
            )
            media_path_str: str | None = None
            base_media_path: Path | None = None
            verified_visual_summary_bn: str | None = None
            used_theme_key = seasonal_theme.theme_id or seasonal_theme.library_fallback_key

            if self._prefer_ai_images and self._image_service is not None:
                img_target = self._media_dir / f"{slot}_{date_str}.jpg"
                try:
                    verified_fn = getattr(
                        self._image_service, "generate_verified_promo_image", None
                    )
                    if callable(verified_fn):
                        ver_sig = inspect.signature(verified_fn).parameters
                        ver_kwargs: dict[str, Any] = {
                            "prompt": theme_img_prompt,
                            "output_path": img_target,
                            "intended_subject_en": seasonal_theme.expected_subject_en,
                            "seasonal_note_bn": seasonal_theme.crop_readiness_note_bn,
                        }
                        if "seed" in ver_sig:
                            ver_kwargs["seed"] = prompt_seed
                        if "is_duplicate_fn" in ver_sig:
                            ver_kwargs["is_duplicate_fn"] = self._is_image_duplicate
                        saved_img, ver_res = await verified_fn(**ver_kwargs)
                        if ver_res is not None and ver_res.accurate_visual_summary_bn:
                            verified_visual_summary_bn = ver_res.accurate_visual_summary_bn
                    else:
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
                    # Strictly prefer an unused library photo so fallback never repeats back-to-back
                    fresh_lib = [p for p in candidates if not self._is_library_candidate_used(p)]
                    pool_lib = fresh_lib or candidates
                    chosen = next(
                        (
                            p
                            for p in pool_lib
                            if p.stem.startswith(seasonal_theme.library_fallback_key)
                        ),
                        pool_lib[slot_index % len(pool_lib)],
                    )
                    used_theme_key = chosen.stem
                    base_media_path = chosen
                    brand_logo = (
                        self._library_dir.parent / "brand" / "taqwa_logo.jpg"
                        if self._library_dir is not None
                        else None
                    )
                    if brand_logo is not None and brand_logo.exists():
                        branded_out = self._media_dir / f"{slot}_{date_str}_branded.jpg"
                        media_path_str = str(
                            apply_corner_logo_badge(
                                image_path=chosen,
                                logo_path=brand_logo,
                                output_path=branded_out,
                            )
                        )
                    else:
                        media_path_str = str(chosen)
                    verifier = getattr(self._image_service, "_vision_verifier", None)
                    if verifier is not None:
                        try:
                            lib_ver = await verifier.verify_image(
                                image_path=Path(media_path_str),
                                intended_subject_en=seasonal_theme.expected_subject_en,
                                seasonal_note_bn=seasonal_theme.crop_readiness_note_bn,
                            )
                            if lib_ver.accurate_visual_summary_bn:
                                verified_visual_summary_bn = lib_ver.accurate_visual_summary_bn
                        except Exception:
                            pass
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

            # 2. Fetch recent captions + live Page engagement insights for organic reach growth
            async with self._session_factory() as session:
                recent_rows = (
                    await session.execute(
                        select(ScheduledPost.caption)
                        .order_by(ScheduledPost.id.desc())
                        .limit(5)
                    )
                ).scalars().all()
            recent_captions = [str(c) for c in recent_rows if c]

            page_insights_summary: str | None = None
            insights_fn = getattr(self._meta, "fetch_page_engagement_insights", None)
            if callable(insights_fn):
                try:
                    insights_data = await insights_fn(post_limit=10)
                    page_insights_summary = (
                        str(insights_data.get("summary_text") or "").strip() or None
                    )
                except Exception as exc:
                    logger.warning("Page engagement insights check skipped: %s", exc)

            if self._content_gen is not None:
                kwargs: dict[str, Any] = {
                    "category": category,
                    "launch_mode": launch_mode,
                    "slot": slot,
                    "recent_captions": recent_captions,
                    "photo_focus": photo_focus,
                }
                sig_params = inspect.signature(
                    self._content_gen.generate_morning_caption
                ).parameters
                if "page_insights_summary" in sig_params:
                    kwargs["page_insights_summary"] = page_insights_summary
                if topic_hint and "topic_hint" in sig_params:
                    kwargs["topic_hint"] = topic_hint
                if "visual_grounding" in sig_params:
                    kwargs["visual_grounding"] = verified_visual_summary_bn
                if "seasonal_context" in sig_params:
                    kwargs["seasonal_context"] = season_info.to_prompt_block(
                        include_crop_field_story=(seasonal_theme.category == "Seasonal Offers")
                    )
                morning_caption = await self._content_gen.generate_morning_caption(**kwargs)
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
            if media_path_str:
                self._record_posted_image(
                    Path(media_path_str),
                    theme_key=used_theme_key,
                    post_key=morning_key,
                    base_image_path=base_media_path,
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
                    reel_kwargs: dict[str, Any] = {
                        "topic_seed": dhaka_today.toordinal(),
                        "launch_mode": launch_mode,
                    }
                    if "page_insights_summary" in inspect.signature(
                        self._content_gen.generate_afternoon_reel
                    ).parameters:
                        reel_insights_summary = None
                        insights_fn = getattr(self._meta, "fetch_page_engagement_insights", None)
                        if callable(insights_fn):
                            try:
                                idata = await insights_fn(post_limit=10)
                                reel_insights_summary = (
                                    str(idata.get("summary_text") or "").strip() or None
                                )
                            except Exception:
                                reel_insights_summary = None
                        reel_kwargs["page_insights_summary"] = reel_insights_summary
                    reel_caption = await self._content_gen.generate_afternoon_reel(**reel_kwargs)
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
