"""Persistent natural-language owner preferences for replies, rules, and post schedule."""

import json
import re
from pathlib import Path
from typing import Any

OWNER_PREFS_FILE = Path(__file__).resolve().parent.parent.parent / "data" / "owner_preferences.json"
DEFAULT_POST_TIMES: list[str] = ["07:00", "19:00"]
VALID_REPLY_LENGTHS = {"short", "normal", "detailed"}
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def _normalize_post_times(times: list[str] | None) -> list[str]:
    if not times:
        return list(DEFAULT_POST_TIMES)
    normalized: list[str] = []
    for raw in times:
        m = _TIME_RE.match(str(raw).strip())
        if not m:
            continue
        hour, minute = int(m.group(1)), int(m.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            hhmm = f"{hour:02d}:{minute:02d}"
            if hhmm not in normalized:
                normalized.append(hhmm)
    if not normalized:
        return list(DEFAULT_POST_TIMES)
    normalized.sort()
    return normalized


def get_owner_preferences(*, state_file: Path | None = None) -> dict[str, Any]:
    """Read live owner preferences (reply length, custom rules, post schedule times)."""
    target = state_file or OWNER_PREFS_FILE
    prefs: dict[str, Any] = {
        "reply_length": "normal",
        "post_times": list(DEFAULT_POST_TIMES),
        "custom_rules": [],
    }
    if target.exists():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                rl = str(loaded.get("reply_length", "normal")).strip().lower()
                if rl in VALID_REPLY_LENGTHS:
                    prefs["reply_length"] = rl
                raw_times = loaded.get("post_times")
                if isinstance(raw_times, list):
                    prefs["post_times"] = _normalize_post_times([str(x) for x in raw_times])
                raw_rules = loaded.get("custom_rules")
                if isinstance(raw_rules, list):
                    prefs["custom_rules"] = [
                        str(r).strip() for r in raw_rules if str(r).strip()
                    ][:12]
        except Exception:
            pass
    return prefs


def update_owner_preferences(
    *,
    reply_length: str | None = None,
    post_times: list[str] | None = None,
    add_rule: str | None = None,
    clear_rules: bool = False,
    state_file: Path | None = None,
) -> dict[str, Any]:
    """Persist updated owner preferences cleanly to disk."""
    target = state_file or OWNER_PREFS_FILE
    prefs = get_owner_preferences(state_file=target)

    if reply_length is not None:
        rl = reply_length.strip().lower()
        if rl not in VALID_REPLY_LENGTHS:
            raise ValueError("reply_length must be 'short', 'normal', or 'detailed'.")
        prefs["reply_length"] = rl

    if post_times is not None:
        prefs["post_times"] = _normalize_post_times(post_times)

    if clear_rules:
        prefs["custom_rules"] = []

    if add_rule is not None:
        rule = add_rule.strip()
        if rule:
            existing = [r for r in prefs["custom_rules"] if r != rule]
            existing.append(rule)
            prefs["custom_rules"] = existing[-12:]

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(prefs, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return prefs


def format_owner_instructions_block(*, state_file: Path | None = None) -> str:
    """Format owner's runtime natural-language preferences for AI prompts."""
    prefs = get_owner_preferences(state_file=state_file)
    lines: list[str] = []
    rl = prefs.get("reply_length", "normal")
    if rl == "short":
        lines.append(
            "• মালিকের কড়া নির্দেশ (সংক্ষিপ্ত রিপ্লাই): প্রতিটি কমেন্ট ও মেসেজের উত্তর "
            "অত্যন্ত সংক্ষিপ্ত (১ ছোট লাইন, সর্বোচ্চ ১২–১৮ শব্দ) ও সরাসরি দেবে।"
        )
    elif rl == "detailed":
        lines.append(
            "• মালিকের কড়া নির্দেশ (বিস্তারিত রিপ্লাই): প্রতিটি কমেন্ট ও মেসেজের উত্তর "
            "সুন্দরভাবে বিস্তারিত ও তথ্যসমৃদ্ধ করে (৩–৫ পূর্ণ লাইন) দেবে।"
        )

    custom_rules = prefs.get("custom_rules") or []
    if custom_rules:
        lines.append("• মালিকের টেলিগ্রাম থেকে দেওয়া বিশেষ নির্দেশনাসমূহ (অবশ্যই মানবে):")
        for rule in custom_rules:
            lines.append(f"  - {rule}")

    return "\n".join(lines)
