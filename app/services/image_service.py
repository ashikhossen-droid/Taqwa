"""Image generation adapter for promotional graphics using Gemini Nano Banana 2.1."""

import asyncio
import base64
import logging
from pathlib import Path
from typing import Any, Protocol

from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger(__name__)


def render_branded_promo_card(*, title: str, subtitle: str, output_path: Path) -> Path:
    """Render a clean 1080x1080 warm gold-and-deep-green promo card PNG via Pillow."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (1080, 1080), color=(24, 52, 34))
    draw = ImageDraw.Draw(img)

    # Outer warm mustard-gold border and inner cream panel
    draw.rectangle([36, 36, 1044, 1044], outline=(218, 165, 32), width=8)
    draw.rectangle([72, 72, 1008, 1008], fill=(252, 248, 236), outline=(184, 134, 11), width=4)
    draw.rectangle([72, 72, 1008, 250], fill=(24, 52, 34))

    font_lg = ImageFont.load_default(size=46)
    font_md = ImageFont.load_default(size=34)
    font_sm = ImageFont.load_default(size=26)

    draw.text((120, 125), "TAQWA MASALA BAZAR", fill=(245, 200, 66), font=font_lg)
    draw.text(
        (120, 185),
        "100% Pure Ghani Mustard Oil & Spices",
        fill=(252, 248, 236),
        font=font_sm,
    )

    draw.ellipse([390, 310, 690, 610], fill=(218, 165, 32), outline=(139, 90, 14), width=6)
    draw.text((445, 435), "PURE GHANI", fill=(24, 52, 34), font=font_md)

    draw.text((120, 675), title[:42], fill=(24, 52, 34), font=font_md)
    draw.text((120, 740), subtitle[:55], fill=(80, 60, 25), font=font_sm)
    draw.rectangle([120, 860, 960, 955], fill=(24, 52, 34))
    draw.text(
        (165, 892),
        "Ishwardi, Pabna | Pre-Launch | +880 1764-764129",
        fill=(245, 200, 66),
        font=font_sm,
    )
    img.save(output_path, format="PNG")
    return output_path


class ImageGeneratorAdapter(Protocol):
    """Protocol for generating promotional product images."""

    async def generate_promo_image(self, *, prompt: str, output_path: Path) -> Path:
        """Generate an image and save it to output_path."""
        ...


class GeminiImageService:
    """Production photorealistic image generator with optional OpenAI-compatible fallback."""

    def __init__(
        self,
        *,
        api_key: str = "",
        model: str = "gemini-3.1-flash-image",
        fallback_client: Any = None,
    ) -> None:
        if not api_key and fallback_client is None:
            raise ValueError(
                "Either api_key or fallback_client is required for GeminiImageService."
            )
        self._client = (
            genai.Client(api_key=api_key, http_options={"timeout": 20000}) if api_key else None
        )
        self._model = model
        self._fallback_client = fallback_client

    def _generate_sync(self, *, prompt: str, output_path: Path) -> Path:
        if self._client is None:
            raise RuntimeError("Primary Gemini image client is not configured.")
        resp = self._client.models.generate_content(
            model=self._model,
            contents=prompt,
            config=types.GenerateContentConfig(response_modalities=["IMAGE"]),
        )
        raw_bytes: bytes | None = None
        for part in getattr(resp, "parts", []) or []:
            inline = getattr(part, "inline_data", None)
            data = getattr(inline, "data", None) if inline is not None else None
            if data:
                raw_bytes = base64.b64decode(data) if isinstance(data, str) else bytes(data)
                break
        if not raw_bytes:
            raise RuntimeError("Gemini image generation returned no image data.")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(raw_bytes)
        return output_path

    async def generate_promo_image(self, *, prompt: str, output_path: Path) -> Path:
        """Generate a photorealistic image via Gemini API or fallback gateway."""
        if self._client is not None:
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(self._generate_sync, prompt=prompt, output_path=output_path),
                    timeout=25.0,
                )
            except Exception as exc:
                if self._fallback_client is None:
                    raise
                logger.warning("Primary Gemini image failed (%s); trying fallback gateway.", exc)

        raw_bytes = await self._fallback_client.generate_image(prompt=prompt)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(raw_bytes)
        return output_path


class MockImageService:
    """Zero-cost local image generator mock creating a minimal 1x1 PNG file."""

    # Valid 1x1 transparent PNG bytes
    _PNG_1X1 = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
    )

    async def generate_promo_image(self, *, prompt: str, output_path: Path) -> Path:
        """Write a deterministic placeholder PNG without calling external APIs."""
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(self._PNG_1X1)
        return output_path
