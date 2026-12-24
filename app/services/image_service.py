"""Image generation adapter for promotional graphics using Gemini Nano Banana 2.1."""

import asyncio
import base64
import logging
import re
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

import httpx
from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageFont

from app.services.vision_verifier import ImageVerificationResult, VisionVerifier

logger = logging.getLogger(__name__)

DEFAULT_NEGATIVE_PROMPT = (
    "wheat, wheat stalks, barley, oats, fenugreek seeds, rye, mango slices on rice, "
    "text, watermark, logo, signature, blurry, deformed bottles, cartoon, illustration"
)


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


class PexelsPhotoSearcher:
    """Free real-photography fetcher via Pexels API with local deduplication."""

    _KEYWORD_MAP: tuple[tuple[str, str], ...] = (
        ("turmeric", "turmeric spice powder bowl"),
        ("chili", "red chili spice powder"),
        ("hilsha", "fried fish mustard oil kitchen"),
        ("fish", "cooking oil spices kitchen"),
        ("ghani", "mustard oil seeds wooden"),
        ("mustard", "mustard oil yellow seeds"),
        ("harvest", "mustard field yellow flowers"),
        ("bottle", "cooking oil glass bottle"),
        ("bhorta", "rice spices traditional kitchen"),
    )

    def __init__(self, *, api_key: str) -> None:
        self._api_key = api_key.strip()

    @classmethod
    def derive_query(cls, prompt: str) -> str:
        lowered = prompt.lower()
        for needle, query in cls._KEYWORD_MAP:
            if needle in lowered:
                return query
        words = re.findall(r"[a-zA-Z]{4,}", lowered)
        return " ".join(words[:4]) if words else "mustard oil spices"

    async def search_and_download(
        self, *, prompt: str, output_path: Path, used_ids_file: Path | None = None
    ) -> Path:
        if not self._api_key:
            raise RuntimeError("Pexels API key is not configured.")
        query = self.derive_query(prompt)
        tracker = used_ids_file or (output_path.parent / "pexels_used_ids.txt")
        used_ids: set[str] = set()
        if tracker.exists():
            used_ids = {
                line.strip()
                for line in tracker.read_text(encoding="utf-8").splitlines()
                if line.strip()
            }

        headers = {"Authorization": self._api_key}
        chosen_photo: dict[str, Any] | None = None
        async with httpx.AsyncClient(timeout=20.0) as client:
            for page in (1, 2, 3):
                resp = await client.get(
                    "https://api.pexels.com/v1/search",
                    headers=headers,
                    params={"query": query, "per_page": 15, "page": page, "orientation": "square"},
                )
                resp.raise_for_status()
                photos = resp.json().get("photos") or []
                for photo in photos:
                    pid = str(photo.get("id", ""))
                    if pid and pid not in used_ids:
                        chosen_photo = photo
                        break
                if chosen_photo is not None or not photos:
                    break
            if chosen_photo is None:
                resp = await client.get(
                    "https://api.pexels.com/v1/search",
                    headers=headers,
                    params={"query": "spices cooking oil", "per_page": 10, "page": 1},
                )
                resp.raise_for_status()
                photos = resp.json().get("photos") or []
                if not photos:
                    raise RuntimeError(f"No Pexels photos found for query={query!r}.")
                chosen_photo = photos[0]

            src = chosen_photo.get("src") or {}
            img_url = str(src.get("large2x") or src.get("large") or src.get("original") or "")
            if not img_url:
                raise RuntimeError("Selected Pexels photo missing download URL.")
            img_resp = await client.get(img_url, follow_redirects=True)
            img_resp.raise_for_status()

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(img_resp.content)
        pid = str(chosen_photo.get("id", ""))
        if pid:
            tracker.parent.mkdir(parents=True, exist_ok=True)
            with tracker.open("a", encoding="utf-8") as fh:
                fh.write(f"{pid}\n")
        return output_path


def apply_corner_logo_badge(
    *,
    image_path: Path,
    logo_path: Path,
    output_path: Path | None = None,
    size_ratio: float = 0.17,
    margin_ratio: float = 0.03,
    position: str = "top-left",
) -> Path:
    """Overlay a circular brand logo badge cleanly in the requested corner (default top-left)."""
    if not logo_path.exists():
        return image_path
    target = output_path or image_path
    target.parent.mkdir(parents=True, exist_ok=True)

    with Image.open(image_path) as base_src, Image.open(logo_path) as logo_src:
        base = base_src.convert("RGBA")
        logo = logo_src.convert("RGBA")
        width, height = base.size
        badge_px = max(96, int(min(width, height) * size_ratio))
        ring_px = max(3, badge_px // 28)
        total_px = badge_px + ring_px * 2

        # 4x supersampled circular alpha mask for crisp smooth edges
        scale = 4
        mask_hi = Image.new("L", (badge_px * scale, badge_px * scale), 0)
        ImageDraw.Draw(mask_hi).ellipse(
            [0, 0, badge_px * scale - 1, badge_px * scale - 1],
            fill=255,
        )
        mask = mask_hi.resize((badge_px, badge_px), Image.Resampling.LANCZOS)
        logo_resized = logo.resize((badge_px, badge_px), Image.Resampling.LANCZOS)

        badge_canvas = Image.new("RGBA", (total_px, total_px), (0, 0, 0, 0))
        ring_hi = Image.new("RGBA", (total_px * scale, total_px * scale), (0, 0, 0, 0))
        ImageDraw.Draw(ring_hi).ellipse(
            [0, 0, total_px * scale - 1, total_px * scale - 1],
            fill=(255, 255, 255, 235),
        )
        ring_layer = ring_hi.resize((total_px, total_px), Image.Resampling.LANCZOS)
        badge_canvas.paste(ring_layer, (0, 0), ring_layer)
        badge_canvas.paste(logo_resized, (ring_px, ring_px), mask)

        margin = max(18, int(min(width, height) * margin_ratio))
        if position == "bottom-right":
            pos = (max(0, width - total_px - margin), max(0, height - total_px - margin))
        else:
            pos = (margin, margin)
        base.alpha_composite(badge_canvas, dest=pos)
        base.convert("RGB").save(target, format="JPEG", quality=93)

    return target


class CloudflareWorkersAIImageClient:
    """Free-tier Cloudflare Workers AI image generator (Worker endpoint or direct REST API)."""

    def __init__(
        self,
        *,
        account_id: str = "",
        api_token: str = "",
        worker_url: str = "",
        worker_key: str = "",
        model: str = "@cf/black-forest-labs/flux-1-schnell",
    ) -> None:
        self._account_id = account_id.strip()
        self._api_token = api_token.strip()
        self._worker_url = worker_url.strip().rstrip("/")
        self._worker_key = worker_key.strip()
        self._model = model.strip()

    async def generate_image(
        self,
        *,
        prompt: str,
        output_path: Path,
        seed: int | None = None,
    ) -> Path:
        use_worker = bool(self._worker_url and self._worker_key)
        if not use_worker and (not self._account_id or not self._api_token):
            raise RuntimeError("Cloudflare Worker URL/key or Account ID/API token required.")
        url = (
            self._worker_url
            if use_worker
            else (
                f"https://api.cloudflare.com/client/v4/accounts/{self._account_id}"
                f"/ai/run/{self._model}"
            )
        )
        token = self._worker_key if use_worker else self._api_token
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "TaqwaMasalaBot/1.0",
        }
        payload: dict[str, Any] = {"prompt": prompt}
        if use_worker:
            payload["model"] = self._model
        if "flux" in self._model.lower():
            payload["num_steps"] = 6
            payload["steps"] = 6
        if seed is not None:
            payload["seed"] = int(seed)
        async with httpx.AsyncClient(timeout=45.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            ctype = (resp.headers.get("content-type") or "").lower()
            if "image/" in ctype:
                raw_bytes = resp.content
            else:
                data = resp.json()
                b64_img = (data.get("result") or {}).get("image")
                if not b64_img:
                    raise RuntimeError("Cloudflare Workers AI returned no image data.")
                raw_bytes = base64.b64decode(b64_img)

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(raw_bytes)
        return output_path


class HuggingFaceDiffusersClient:
    """Open-source HuggingFace Diffusers Inference API client (e.g. FLUX.1-dev / SDXL)."""

    def __init__(
        self,
        *,
        api_token: str,
        model: str = "black-forest-labs/FLUX.1-dev",
    ) -> None:
        self._token = api_token.strip()
        self._model = model.strip() or "black-forest-labs/FLUX.1-dev"

    async def generate_image(self, *, prompt: str, output_path: Path) -> Path:
        if not self._token:
            raise RuntimeError("HUGGINGFACE_API_TOKEN is required.")
        url = f"https://router.huggingface.co/hf-inference/models/{self._model}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "image/jpeg",
        }
        payload = {"inputs": prompt, "parameters": {"width": 1024, "height": 1024}}
        async with httpx.AsyncClient(timeout=45.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            if "image/" not in (resp.headers.get("content-type") or "").lower():
                raise RuntimeError("HuggingFace Diffusers API returned non-image payload.")
            raw_bytes = resp.content
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(raw_bytes)
        return output_path


class OpenSourceWebUIImageClient:
    """Client for AUTOMATIC1111/stable-diffusion-webui `/sdapi/v1/txt2img` REST API."""

    def __init__(self, *, base_url: str) -> None:
        self._base_url = base_url.strip().rstrip("/")

    async def generate_image(
        self,
        *,
        prompt: str,
        output_path: Path,
        negative_prompt: str = DEFAULT_NEGATIVE_PROMPT,
    ) -> Path:
        if not self._base_url:
            raise RuntimeError("OPENSOURCE_IMAGE_WEBUI_URL is required.")
        payload = {
            "prompt": prompt,
            "negative_prompt": negative_prompt,
            "steps": 24,
            "cfg_scale": 7.0,
            "width": 1024,
            "height": 1024,
        }
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(f"{self._base_url}/sdapi/v1/txt2img", json=payload)
            resp.raise_for_status()
            images = resp.json().get("images") or []
            if not images:
                raise RuntimeError("Open-source WebUI returned no images.")
            raw_b64 = str(images[0]).split(",", 1)[-1]
            raw_bytes = base64.b64decode(raw_b64)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(raw_bytes)
        return output_path


class PollinationsImageClient:
    """Open-source Pollinations.ai Flux endpoint (`pollinations/pollinations`)."""

    def __init__(self, *, model: str = "flux") -> None:
        self._model = model.strip() or "flux"

    async def generate_image(self, *, prompt: str, output_path: Path) -> Path:
        encoded = quote(prompt[:420], safe="")
        url = (
            f"https://image.pollinations.ai/prompt/{encoded}"
            f"?width=1024&height=1024&nologo=true&model={self._model}"
        )
        async with httpx.AsyncClient(timeout=35.0) as client:
            resp = await client.get(
                url,
                headers={"User-Agent": "TaqwaMasalaBot/1.0"},
                follow_redirects=True,
            )
            resp.raise_for_status()
            if "image/" not in (resp.headers.get("content-type") or "").lower():
                raise RuntimeError("Pollinations returned non-image response.")
            raw_bytes = resp.content
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(raw_bytes)
        return output_path


class WikimediaCommonsPhotoSearcher:
    """Real Creative Commons / Public Domain photo search via Wikimedia Commons API."""

    _QUERY_MAP: tuple[tuple[str, str], ...] = (
        ("mustard flower", "Mustard field Bangladesh"),
        ("mustard field", "Mustard field Bangladesh"),
        ("turmeric", "Curcuma longa turmeric powder"),
        ("chili", "Dried red chili peppers India Bangladesh"),
        ("ghani", "Mustard field Bangladesh"),
        ("mustard oil", "Mustard field Bangladesh"),
    )

    @classmethod
    def derive_query(cls, prompt: str) -> str:
        low = prompt.lower()
        for needle, q in cls._QUERY_MAP:
            if needle in low:
                return q
        return "Mustard field Bangladesh"

    async def search_and_download(self, *, prompt: str, output_path: Path) -> Path:
        query = self.derive_query(prompt)
        params = {
            "action": "query",
            "generator": "search",
            "gsrsearch": f"filetype:bitmap {query}",
            "gsrnamespace": "6",
            "gsrlimit": "4",
            "prop": "imageinfo",
            "iiprop": "url|size|mime",
            "iiurlwidth": "1024",
            "format": "json",
        }
        headers = {
            "User-Agent": "TaqwaMasalaBot/1.0 (https://github.com/ashikhossen-droid/Taqwa)"
        }
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(
                "https://commons.wikimedia.org/w/api.php",
                params=params,
                headers=headers,
            )
            resp.raise_for_status()
            pages = list((resp.json().get("query") or {}).get("pages", {}).values())
            for page in pages:
                info = (page.get("imageinfo") or [{}])[0]
                mime = str(info.get("mime") or "").lower()
                if mime not in {"image/jpeg", "image/png", "image/webp"}:
                    continue
                img_url = str(info.get("thumburl") or info.get("url") or "")
                if not img_url:
                    continue
                img_resp = await client.get(img_url, headers=headers, follow_redirects=True)
                img_resp.raise_for_status()
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(img_resp.content)
                return output_path
        raise RuntimeError(f"No Wikimedia Commons bitmap photos found for query={query!r}.")


class GeminiImageService:
    """Photorealistic image generator using open-source engines, stock CC, and Vision check."""

    def __init__(
        self,
        *,
        api_key: str = "",
        model: str = "gemini-3.1-flash-image",
        fallback_client: Any = None,
        pexels_api_key: str = "",
        cloudflare_account_id: str = "",
        cloudflare_api_token: str = "",
        cloudflare_image_worker_url: str = "",
        cloudflare_image_worker_key: str = "",
        cloudflare_image_model: str = "@cf/black-forest-labs/flux-1-schnell",
        huggingface_api_token: str = "",
        huggingface_image_model: str = "black-forest-labs/FLUX.1-dev",
        opensource_image_webui_url: str = "",
        pollinations_enabled: bool = False,
        wikimedia_commons_enabled: bool = True,
        vision_verifier: VisionVerifier | None = None,
        brand_logo_path: Path | None = None,
    ) -> None:
        has_cf_worker = bool(
            cloudflare_image_worker_url.strip() and cloudflare_image_worker_key.strip()
        )
        has_cf_rest = bool(cloudflare_account_id.strip() and cloudflare_api_token.strip())
        has_cf = has_cf_worker or has_cf_rest
        has_hf = bool(huggingface_api_token.strip())
        has_webui = bool(opensource_image_webui_url.strip())
        if (
            not api_key
            and fallback_client is None
            and not pexels_api_key
            and not has_cf
            and not has_hf
            and not has_webui
            and not pollinations_enabled
            and not wikimedia_commons_enabled
        ):
            raise ValueError(
                "At least one image provider (Gemini, Cloudflare FLUX, HuggingFace, "
                "WebUI, Pollinations, Wikimedia, fallback, or Pexels) is required."
            )
        self._client = (
            genai.Client(api_key=api_key, http_options={"timeout": 20000}) if api_key else None
        )
        self._model = model
        self._cloudflare = (
            CloudflareWorkersAIImageClient(
                account_id=cloudflare_account_id,
                api_token=cloudflare_api_token,
                worker_url=cloudflare_image_worker_url,
                worker_key=cloudflare_image_worker_key,
                model=cloudflare_image_model,
            )
            if has_cf
            else None
        )
        self._hf_client = (
            HuggingFaceDiffusersClient(
                api_token=huggingface_api_token,
                model=huggingface_image_model,
            )
            if has_hf
            else None
        )
        self._webui_client = (
            OpenSourceWebUIImageClient(base_url=opensource_image_webui_url)
            if has_webui
            else None
        )
        self._pollinations = PollinationsImageClient() if pollinations_enabled else None
        self._wikimedia = WikimediaCommonsPhotoSearcher() if wikimedia_commons_enabled else None
        self._fallback_client = fallback_client
        self._pexels = PexelsPhotoSearcher(api_key=pexels_api_key) if pexels_api_key else None
        self._vision_verifier = vision_verifier
        self._brand_logo_path = brand_logo_path

    def _finalize_with_logo(self, saved_path: Path) -> Path:
        if self._brand_logo_path is not None and self._brand_logo_path.exists():
            return apply_corner_logo_badge(
                image_path=saved_path,
                logo_path=self._brand_logo_path,
                output_path=saved_path,
            )
        return saved_path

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

    async def _verify_candidate(
        self,
        *,
        candidate_path: Path,
        intended_subject_en: str,
        seasonal_note_bn: str,
    ) -> ImageVerificationResult | None:
        if self._vision_verifier is None or not intended_subject_en:
            return None
        return await self._vision_verifier.verify_image(
            image_path=candidate_path,
            intended_subject_en=intended_subject_en,
            seasonal_note_bn=seasonal_note_bn,
        )

    async def generate_verified_promo_image(
        self,
        *,
        prompt: str,
        output_path: Path,
        intended_subject_en: str = "",
        seasonal_note_bn: str = "",
        seed: int | None = None,
        is_duplicate_fn: Any = None,
    ) -> tuple[Path, ImageVerificationResult | None]:
        """Try open-source/AI/real providers, verify uniqueness & Vision, then add top-left logo."""
        candidates: list[tuple[str, Any]] = []
        if self._client is not None:
            candidates.append(
                (
                    "gemini",
                    lambda p, out: asyncio.wait_for(
                        asyncio.to_thread(self._generate_sync, prompt=p, output_path=out),
                        timeout=25.0,
                    ),
                )
            )
        if self._hf_client is not None:
            candidates.append(("huggingface_diffusers", self._hf_client.generate_image))
        if self._webui_client is not None:
            candidates.append(("opensource_webui", self._webui_client.generate_image))
        if self._cloudflare is not None:
            cf_client = self._cloudflare
            base_seed = seed if seed is not None else 4200

            async def _cf_try_1(p: str, out: Path) -> Path:
                return await cf_client.generate_image(prompt=p, output_path=out, seed=base_seed)

            async def _cf_try_2(p: str, out: Path) -> Path:
                return await cf_client.generate_image(
                    prompt=f"{p}, candid rustic scene, clean framing",
                    output_path=out,
                    seed=base_seed + 137,
                )

            candidates.append(("cloudflare_flux", _cf_try_1))
            candidates.append(("cloudflare_flux_retry", _cf_try_2))
        if self._pollinations is not None:
            candidates.append(("pollinations", self._pollinations.generate_image))
        if self._fallback_client is not None:
            async def _gen_fallback(p: str, out: Path) -> Path:
                raw_bytes = await self._fallback_client.generate_image(prompt=p)
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(raw_bytes)
                return out

            candidates.append(("fallback_gateway", _gen_fallback))
        if self._wikimedia is not None:
            candidates.append(("wikimedia_commons", self._wikimedia.search_and_download))
        if self._pexels is not None:
            candidates.append(("pexels", self._pexels.search_and_download))

        rejection_reasons: list[str] = []
        for provider_name, fn in candidates:
            try:
                if provider_name in {
                    "gemini",
                    "fallback_gateway",
                    "cloudflare_flux",
                    "cloudflare_flux_retry",
                }:
                    saved = await fn(prompt, output_path)
                else:
                    saved = await fn(prompt=prompt, output_path=output_path)
            except Exception as exc:
                logger.warning(
                    "Image provider %s unavailable (%s); trying next.", provider_name, exc
                )
                continue

            if callable(is_duplicate_fn) and is_duplicate_fn(saved):
                rejection_reasons.append(f"{provider_name}: duplicate of prior post image")
                logger.warning("Rejected %s image (duplicate of previous post).", provider_name)
                continue

            ver = await self._verify_candidate(
                candidate_path=saved,
                intended_subject_en=intended_subject_en,
                seasonal_note_bn=seasonal_note_bn,
            )
            if ver is not None and not ver.is_acceptable:
                reason = ver.rejection_reason or "visual mismatch / wrong crop"
                rejection_reasons.append(f"{provider_name}: {reason}")
                logger.warning(
                    "Rejected %s image (%s); checking next source.", provider_name, reason
                )
                continue
            return self._finalize_with_logo(saved), ver

        raise RuntimeError(
            "No image provider produced an acceptable verified image "
            f"({'; '.join(rejection_reasons) or 'all providers unavailable'})."
        )

    async def generate_promo_image(self, *, prompt: str, output_path: Path) -> Path:
        """Generate a product-focused photo via Gemini, open-source FLUX/Diffusers, or stock CC."""
        saved, _ = await self.generate_verified_promo_image(
            prompt=prompt,
            output_path=output_path,
        )
        return saved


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
