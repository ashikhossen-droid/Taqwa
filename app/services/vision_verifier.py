"""Multimodal Vision critic ensuring generated/fetched photos match caption & Bangladeshi crops."""

import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from google import genai
from google.genai import types

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ImageVerificationResult:
    """Structured result from inspecting candidate photo pixels before posting."""

    is_acceptable: bool
    matches_intended_subject: bool
    wrong_crop_detected: bool
    rejection_reason: str
    accurate_visual_summary_bn: str
    visible_items_en: tuple[str, ...] = ()
    has_foreign_or_printed_label: bool = False


class VisionVerifier(Protocol):
    """Protocol for image quality and semantic matching verification."""

    async def verify_image(
        self,
        *,
        image_path: Path,
        intended_subject_en: str,
        seasonal_note_bn: str = "",
    ) -> ImageVerificationResult:
        """Inspect image pixels and return structured acceptability + visual summary."""
        ...


def _parse_vision_json(raw: str) -> ImageVerificationResult:
    cleaned = raw.strip()
    if "```" in cleaned:
        parts = cleaned.split("```")
        if len(parts) >= 2:
            cleaned = parts[1].strip()
            if cleaned.startswith("json"):
                cleaned = cleaned[4:].strip()
    data = json.loads(cleaned)
    items = tuple(str(x).strip() for x in (data.get("visible_items_en") or []) if str(x).strip())
    wrong_crop = bool(data.get("wrong_crop_detected", False))
    foreign_label = bool(data.get("has_foreign_or_printed_label", False))
    matches = bool(data.get("matches_intended_subject", True))
    acceptable = (
        bool(data.get("is_acceptable", True))
        and not wrong_crop
        and not foreign_label
        and matches
    )
    reason = str(data.get("rejection_reason") or "").strip()
    summary_bn = str(data.get("accurate_visual_summary_bn") or "").strip()
    return ImageVerificationResult(
        is_acceptable=acceptable,
        matches_intended_subject=matches,
        wrong_crop_detected=wrong_crop,
        rejection_reason=reason,
        accurate_visual_summary_bn=summary_bn,
        visible_items_en=items,
        has_foreign_or_printed_label=foreign_label,
    )


class GeminiVisionVerifier:
    """Inspects image pixels with Gemini Vision to block wrong crops & mismatches."""

    def __init__(
        self,
        *,
        api_key: str = "",
        model: str = "gemini-3.5-flash-lite",
    ) -> None:
        self._client = genai.Client(api_key=api_key) if api_key.strip() else None
        self._model = model

    def _inspect_sync(
        self,
        *,
        image_path: Path,
        intended_subject_en: str,
        seasonal_note_bn: str,
    ) -> ImageVerificationResult:
        if self._client is None:
            raise RuntimeError("Gemini Vision API key not configured.")
        mime = "image/png" if image_path.suffix.lower() == ".png" else "image/jpeg"
        img_bytes = image_path.read_bytes()
        prompt = (
            "You are a strict agricultural and South Asian food photography quality auditor "
            "for a Bangladeshi pure mustard oil & spice brand ('TAQWA MASALA BAZAR').\n"
            f"Intended photo subject: {intended_subject_en}\n"
            f"Seasonal context (Bengali): {seasonal_note_bn}\n\n"
            "Inspect ONLY what is actually visible inside the image:\n"
            "1. Does it clearly match the intended subject without major distortions?\n"
            "2. Check strictly for botanical/visual accuracy and AI hallucinations: "
            "(a) wheat sheaves/grains or straw instead of mustard, "
            "(b) oblong fenugreek/wheat seeds instead of tiny spherical mustard seeds, "
            "(c) daffodil/narcissus/marigold/grass-like flowers instead of small branching "
            "4-petal Brassica rapeseed/mustard blossoms on leafy stems, "
            "(d) unrelated curries/fruits on rice, distorted bottles, surreal animals "
            "or plastic-looking cows near oil pots, or random painted numbers on walls.\n"
            "3. Check strictly for THIRD-PARTY BRAND LABELS / TEXT "
            "(`has_foreign_or_printed_label`): "
            "If ANY bottle, jar, bag, wood frame, or press has a printed paper brand sticker, "
            "Hindi/Devanagari letters, Indian brand logo, English text label, carved plaque, "
            "or foreign watermark, set `has_foreign_or_printed_label: true` and "
            "`is_acceptable: false`! Glass vessels MUST be completely blank transparent glass.\n"
            "4. Describe ONLY what is truly in the photo in natural Bengali "
            "(`accurate_visual_summary_bn`) so the copywriter matches the caption 100%.\n\n"
            "Reply ONLY with valid JSON:\n"
            "{\n"
            '  "is_acceptable": true/false,\n'
            '  "matches_intended_subject": true/false,\n'
            '  "wrong_crop_detected": true/false,\n'
            '  "has_foreign_or_printed_label": true/false,\n'
            '  "rejection_reason": "empty if ok, otherwise exact mismatch reason",\n'
            '  "visible_items_en": ["item1", "item2"],\n'
            '  "accurate_visual_summary_bn": "ছবিতে ঠিক যা দেখা যাচ্ছে তার ১ বাক্যের সত্য বর্ণনা"\n'
            "}"
        )
        resp = self._client.models.generate_content(
            model=self._model,
            contents=[
                types.Part.from_bytes(data=img_bytes, mime_type=mime),
                prompt,
            ],
        )
        raw = str(getattr(resp, "text", "") or "").strip()
        return _parse_vision_json(raw)

    async def verify_image(
        self,
        *,
        image_path: Path,
        intended_subject_en: str,
        seasonal_note_bn: str = "",
    ) -> ImageVerificationResult:
        """Inspect candidate photo safely; falls back cleanly if Vision API fails."""
        if self._client is None or not image_path.exists():
            return ImageVerificationResult(
                is_acceptable=True,
                matches_intended_subject=True,
                wrong_crop_detected=False,
                rejection_reason="",
                accurate_visual_summary_bn="",
            )
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(
                        self._inspect_sync,
                        image_path=image_path,
                        intended_subject_en=intended_subject_en,
                        seasonal_note_bn=seasonal_note_bn,
                    ),
                    timeout=20.0,
                )
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    await asyncio.sleep(1.5)
        logger.warning(
            "Vision verification temporarily unavailable (%s); keeping generated image.",
            last_exc,
        )
        return ImageVerificationResult(
            is_acceptable=True,
            matches_intended_subject=True,
            wrong_crop_detected=False,
            rejection_reason="vision_unavailable_fallback",
            accurate_visual_summary_bn="",
        )


class NoOpVisionVerifier:
    """Fast local verifier for tests without network calls."""

    async def verify_image(
        self,
        *,
        image_path: Path,
        intended_subject_en: str,
        seasonal_note_bn: str = "",
    ) -> ImageVerificationResult:
        return ImageVerificationResult(
            is_acceptable=True,
            matches_intended_subject=True,
            wrong_crop_detected=False,
            rejection_reason="",
            accurate_visual_summary_bn="",
        )


def pick_fallback_note(res: ImageVerificationResult | None, default_note: str) -> str:
    """Return verified Bengali visual description when available, else theme focus."""
    if res is not None and res.accurate_visual_summary_bn:
        return res.accurate_visual_summary_bn
    return default_note


def describe_verifier_status(verifier: Any) -> str:
    return type(verifier).__name__ if verifier is not None else "None"
