"""Bangladesh agricultural & seasonal calendar for authentic, varied Taqwa posts."""

import hashlib
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

DHAKA_TZ = ZoneInfo("Asia/Dhaka")

_COMPOSITION_VARIATIONS: tuple[str, ...] = (
    "natural 45-degree rustic tabletop angle, soft directional sunlight",
    "close-up shallow depth of field framing with warm bokeh background",
    "crisp overhead editorial composition on hand-woven rural textures",
    "eye-level authentic village courtyard lighting with subtle warm highlights",
    "balanced three-quarter studio-natural framing against aged timber grain",
)


@dataclass(frozen=True)
class SeasonalTheme:
    """One season-accurate visual & copywriting theme."""

    category: str
    slot_group: str  # "morning", "midday", "evening", "any"
    story_focus_bn: str
    image_prompt: str
    expected_subject_en: str
    library_fallback_key: str
    crop_readiness_note_bn: str
    theme_id: str = ""


@dataclass(frozen=True)
class BangladeshSeasonInfo:
    """Resolved Bengali month, season, crop readiness, and slot label."""

    gregorian_date: date
    bengali_month: str
    season_name_bn: str
    time_of_day_bn: str
    slot_group: str
    mustard_stage_bn: str
    spice_stage_bn: str
    forbidden_claims_bn: str

    def to_prompt_block(self, *, include_crop_field_story: bool = True) -> str:
        lines = [
            f"• তারিখ ও সময়: {self.gregorian_date.isoformat()} | বাংলা মাস: {self.bengali_month} "
            f"({self.season_name_bn}) | পোস্টের বেলা: {self.time_of_day_bn}",
        ]
        if include_crop_field_story:
            lines.append(f"• সরিষা ফসলের বাস্তব অবস্থা: {self.mustard_stage_bn}")
            lines.append(f"• হলুদ-মরিচের বাস্তব অবস্থা: {self.spice_stage_bn}")
        else:
            lines.append(
                "• কঠোর দৃশ্য-মিল নিয়ম: কেবল ছবির ভেতরে যা দেখা যাচ্ছে তাই নিয়ে লিখবে; "
                "ছবিতে মাঠ বা সরিষা ফুল না থাকলে অকারণে মাঠের ফসল বা ফুলের বর্ণনা দেবে না।"
            )
        lines.append(f"• কঠোরভাবে নিষিদ্ধ (ভুল তথ্য লিখবে না): {self.forbidden_claims_bn}")
        return "\n".join(lines)


def resolve_bengali_month_and_season(target_date: date) -> tuple[str, str]:
    """Approximate Bengali calendar month & season accurately from Gregorian date."""
    m, d = target_date.month, target_date.day
    if (m == 4 and d >= 14) or (m == 5 and d <= 14):
        return "বৈশাখ", "গ্রীষ্মকাল"
    if (m == 5 and d >= 15) or (m == 6 and d <= 14):
        return "জ্যৈষ্ঠ", "গ্রীষ্মকাল"
    if (m == 6 and d >= 15) or (m == 7 and d <= 15):
        return "আষাঢ়", "বর্ষাকাল"
    if (m == 7 and d >= 16) or (m == 8 and d <= 15):
        return "শ্রাবণ", "বর্ষাকাল"
    if (m == 8 and d >= 16) or (m == 9 and d <= 15):
        return "ভাদ্র", "শরৎকাল"
    if (m == 9 and d >= 16) or (m == 10 and d <= 15):
        return "আশ্বিন", "শরৎকাল"
    if (m == 10 and d >= 16) or (m == 11 and d <= 14):
        return "কার্তিক", "হেমন্তকাল"
    if (m == 11 and d >= 15) or (m == 12 and d <= 14):
        return "অগ্রহায়ণ", "হেমন্তকাল"
    if (m == 12 and d >= 15) or (m == 1 and d <= 14):
        return "পৌষ", "শীতকাল"
    if (m == 1 and d >= 15) or (m == 2 and d <= 13):
        return "মাঘ", "শীতকাল"
    if (m == 2 and d >= 14) or (m == 3 and d <= 14):
        return "ফাল্গুন", "বসন্তকাল"
    return "চৈত্র", "বসন্তকাল"


def _resolve_slot_time_label(slot: str) -> tuple[str, str]:
    s = slot.strip().lower()
    if s == "morning":
        return "morning", "সকালবেলা (ভোর/সকাল)"
    if s == "evening":
        return "evening", "সন্ধ্যাবেলা"
    if s.startswith("at_") and len(s) == 7 and s[3:].isdigit():
        hr = int(s[3:5])
        if hr < 12:
            return "morning", "সকালবেলা"
        if hr < 17:
            return "midday", "দুপুর / বিকালবেলা"
        return "evening", "সন্ধ্যাবেলা"
    return "midday", "দিনের বেলা"


def get_bangladesh_season_context(
    target_date: date | None = None,
    *,
    slot: str = "morning",
) -> BangladeshSeasonInfo:
    """Return real-time Bangladesh agricultural crop context for a date & posting slot."""
    d = target_date or datetime.now(DHAKA_TZ).date()
    bn_month, bn_season = resolve_bengali_month_and_season(d)
    slot_group, time_of_day_bn = _resolve_slot_time_label(slot)

    if d.month in {11} or (d.month == 12 and d.day <= 14):
        mustard_stage = (
            "মাঠে এখন আমন ধানের পর সদ্য সরিষা বোনা ও চারা গজানোর সময়। ফসল উঠতে এখনো প্রায় ২.৫–৩ মাস বাকি; "
            "তাই এখন মাঠে গিয়ে ফসল প্রস্তুতি দেখা ও আসন্ন মৌসুমের জন্য ঘানি সাজানোর সময়।"
        )
        spice_stage = "মরিচ ও হলুদের ক্ষেত বাড়ছে; পুরোনো সংরক্ষিত মশলার মান যাচাইয়ের কাজ চলছে।"
        forbidden = (
            "কখনোই বলবে না 'আজ পাকা সরিষা কাটলাম বা মাঠ থেকে নতুন সরিষা তুলে এনেছি' "
            "এবং 'সকালের/সন্ধ্যার' সময় উল্টাপাল্টা লিখবে না।"
        )
    elif d.month == 12 or d.month == 1 or (d.month == 2 and d.day <= 12):
        mustard_stage = (
            "শীতের পৌষ–মাঘ মাসে ঈশ্বরদীর মাঠে এখন হলুদ সরিষা ফুল ফুটেছে—দেখতে অসাধারণ। "
            "তবে সরিষা এখনো কাঁচা, মাঠে ওঠেনি; নতুন সরিষা উঠতে আরও প্রায় ১.৫ থেকে ২ মাস "
            "(ফাল্গুন মাস) সময় লাগবে। তাই লিখতে হবে ফুলের সৌন্দর্য, আগাম প্রস্তুতি ও "
            "আসন্ন মৌসুমে ভালো দানা সংগ্রহের পরিকল্পনার কথা।"
        )
        spice_stage = (
            "কাঁচা হলুদ ও মরিচের মান যাচাই, ঘানি মেরামত এবং বাছাই করা সংরক্ষিত দানা পরীক্ষার প্রস্তুতি চলছে।"
        )
        forbidden = (
            "কখনোই লিখবে না 'মাঠ থেকে পাকা সরিষা তুলে আনলাম / নতুন সরিষা শুকাতে দিলাম / ফসল কাটা শেষ'—"
            "বরং বলো 'আর কিছুদিনের মধ্যেই বা মৌসুম এলেই নতুন সরিষা উঠবে'!"
        )
    elif (d.month == 2 and d.day >= 13) or d.month == 3:
        mustard_stage = (
            "ফাল্গুন–চৈত্র (বসন্তকাল): ঈশ্বরদীর মাঠে নতুন সরিষা পেকেছে ও ঘরে তোলার আসল মৌসুম! "
            "রোদে সরিষা শুকানো এবং বাছাই করার আসল সময়।"
        )
        spice_stage = (
            "কাঁচা হলুদ তোলা ও রোদে শুকানো শুরু হচ্ছে; রবি মৌসুমের মরিচ পাকতে শুরু করেছে।"
        )
        forbidden = (
            "সময় অনুযায়ী সকাল-দুপুর-সন্ধ্যার মিল রাখবে ও প্রি-লঞ্চ থাকলে অর্ডার নেওয়ার কথা বলবে না।"
        )
    else:
        mustard_stage = (
            "সংরক্ষিত বাছাই করা দেশি সরিষার দানা থেকে কাঠের ঘানিতে ধীরে ধীরে ঠান্ডা চাপে তেল ভাঙানো "
            "ও মান পরীক্ষার সময় (এখন মাঠের নতুন সরিষা কাটার মৌসুম নয়)।"
        )
        spice_stage = (
            "রোদে শুকনো হলুদ ও ঝাঁঝালো লাল মরিচ গুঁড়া তৈরির মান যাচাই ও সংরক্ষণের প্রস্তুতি চলছে।"
        )
        forbidden = "কখনোই বলবে না এই মুহূর্তে সরিষা ক্ষেত থেকে ফসল কাটা হচ্ছে।"

    if slot_group == "evening":
        forbidden += " এটি সন্ধ্যাবেলার পোস্ট—কখনোই 'সকালের রোদ' বা 'সকালের নাশতা' লিখবে না।"
    elif slot_group == "morning":
        forbidden += " এটি সকালের পোস্ট—'সন্ধ্যার আলো' লিখবে না।"

    return BangladeshSeasonInfo(
        gregorian_date=d,
        bengali_month=bn_month,
        season_name_bn=bn_season,
        time_of_day_bn=time_of_day_bn,
        slot_group=slot_group,
        mustard_stage_bn=mustard_stage,
        spice_stage_bn=spice_stage,
        forbidden_claims_bn=forbidden,
    )


def get_seasonal_story_themes(
    info: BangladeshSeasonInfo,
) -> list[SeasonalTheme]:
    """Return 10 botanically clear, surreal-free visual themes tailored to Bangladesh."""
    d = info.gregorian_date
    is_harvest_window = (d.month == 2 and d.day >= 13) or d.month == 3

    themes: list[SeasonalTheme] = [
        SeasonalTheme(
            theme_id="ghani_spout",
            category="Traditional Ghani Production",
            slot_group="any",
            story_focus_bn=(
                "কাঠের ঘানিতে ঠান্ডা চাপে ধীরে ধীরে প্রথম চাপের খাঁটি সরিষার তেল তৈরির ঐতিহ্য ও প্রস্তুতি"
            ),
            image_prompt=(
                "Photorealistic documentary close-up of pure golden mustard oil pouring cleanly "
                "from a hand-carved wooden oil press spout into a hammered copper pot in a quiet "
                "rural Bangladeshi workshop, warm sunlight, plain bamboo wall behind, no animals"
            ),
            expected_subject_en="wooden mustard oil press spout pouring golden oil into brass pot",
            library_fallback_key="03_ghani_craft",
            crop_readiness_note_bn="কাঠের ঘানি ও খাঁটি তেল প্রস্তুতি বিষয়ক গল্প।",
        ),
        SeasonalTheme(
            theme_id="turmeric_chili_mat",
            category="Spice Purity",
            slot_group="any",
            story_focus_bn=(
                "কোনো বাড়তি রং বা ভেজাল ছাড়া খাঁটি হলুদ ও শুকনা লাল মরিচের গুঁড়ার আসল ঘ্রাণ এবং প্রস্তুতি"
            ),
            image_prompt=(
                "Photorealistic close-up overhead food photo of dried golden turmeric "
                "roots and pure yellow turmeric powder in an earthen clay bowl beside whole dried "
                "red chilies on a woven bamboo mat, authentic Bangladeshi rustic kitchen"
            ),
            expected_subject_en="dried turmeric roots, yellow turmeric powder, and red chilies",
            library_fallback_key="04_turmeric_chili",
            crop_readiness_note_bn="হলুদ ও মরিচের গুঁড়ার বিশুদ্ধতা ও মান যাচাইয়ের কথা।",
        ),
        SeasonalTheme(
            theme_id="carafe_table",
            category="Product Information",
            slot_group="evening",
            story_focus_bn=(
                "সন্ধ্যায় রান্নাঘরে বা ডাইনিংয়ে কাঁচের বোতলে সংরক্ষিত সোনালি খাঁটি সরিষার তেলের "
                "সুবাস ও ভেজালমুক্ত থাকার গুরুত্ব"
            ),
            image_prompt=(
                "Photorealistic warm evening wooden table shot of a clean corked transparent "
                "glass carafe filled with glowing amber-gold oil beside fresh green leaves "
                "on dark weathered teak wood, unbranded blank glass surface"
            ),
            expected_subject_en="clear glass bottle of golden mustard oil on wooden table",
            library_fallback_key="05_glass_bottles_oil",
            crop_readiness_note_bn="কাঁচের বোতলে খাঁটি তেলের পরিচিতি।",
        ),
        SeasonalTheme(
            theme_id="chili_bowl_sun",
            category="Spice Purity",
            slot_group="any",
            story_focus_bn=(
                "রোদে শুকানো বাছাই করা আস্ত লাল মরিচ এবং খাঁটি মরিচ গুঁড়ার ঘ্রাণ নিয়ে ঘরোয়া আলাপ"
            ),
            image_prompt=(
                "Photorealistic sunlit studio shot of a rustic wooden bowl filled with glossy "
                "sun-dried red chili peppers beside finely ground deep crimson chili powder "
                "on a weathered wooden board, clean uncluttered rustic background"
            ),
            expected_subject_en="sun-dried red chilies in wooden bowl and crimson chili powder",
            library_fallback_key="02_spices_bowls",
            crop_readiness_note_bn="লাল মরিচ বাছাই ও নির্ভেজাল গুঁড়া তৈরির প্রস্তুতি।",
        ),
        SeasonalTheme(
            theme_id="village_kitchen_shelf",
            category="Customer Education",
            slot_group="evening",
            story_focus_bn=(
                "বাংলাদেশি ঘরোয়া রান্নায় খাঁটি সরিষার তেল আর মাটির পাত্রের মশলার ভূমিকা—সন্ধ্যার আড্ডা"
            ),
            image_prompt=(
                "Photorealistic warm evening Bangladeshi village kitchen shelf with two earthen "
                "clay bowls of yellow turmeric powder and crimson chili powder beside an "
                "unbranded blank clear glass oil carafe, lantern-warm indoor glow"
            ),
            expected_subject_en="earthen bowls of turmeric and chili with blank glass oil bottle",
            library_fallback_key="06_rural_kitchen_cooking",
            crop_readiness_note_bn="সন্ধ্যার রান্নাঘরের গল্প।",
        ),
        SeasonalTheme(
            theme_id="brass_spoon_pour",
            category="Mustard Oil Quality",
            slot_group="morning",
            story_focus_bn=(
                "খাঁটি সরিষার তেলের আসল রং, স্বচ্ছতা ও প্রাকৃতিক ঝাঁঝ চেনার ঘরোয়া পরীক্ষা"
            ),
            image_prompt=(
                "Photorealistic morning light macro photography of translucent golden-amber oil "
                "pouring slowly from a polished brass spoon into a small ceramic bowl on "
                "aged dark timber, gleaming golden droplets, clean label-free background"
            ),
            expected_subject_en="golden oil pouring from brass spoon into small bowl",
            library_fallback_key="01_mustard_oil",
            crop_readiness_note_bn="খাঁটি তেলের রং ও মান চেনার গল্প।",
        ),
        SeasonalTheme(
            theme_id="turmeric_kula_drying",
            category="Spice Purity",
            slot_group="midday",
            story_focus_bn=(
                "বাঁশের কুলায় পরিষ্কার করে শুকানো খাঁটি দেশি হলুদের গাঁট ও নির্ভেজাল মশলা তৈরির যত্ন"
            ),
            image_prompt=(
                "Photorealistic sunlit village courtyard view of a hand-woven bamboo kula "
                "winnowing tray holding whole golden-orange dried turmeric rhizomes and sliced "
                "turmeric pieces spread out to dry on a woven mat, natural sunlight"
            ),
            expected_subject_en="bamboo winnowing tray with whole dried turmeric roots",
            library_fallback_key="04_turmeric_chili",
            crop_readiness_note_bn="দেশি হলুদ বাছাই ও রোদে শুকানোর প্রস্তুতি।",
        ),
        SeasonalTheme(
            theme_id="chili_kula_courtyard",
            category="Spice Purity",
            slot_group="morning",
            story_focus_bn=(
                "শীতের রোদে বাঁশের চাটাইয়ে আস্ত লাল মরিচ বাছাই—ভেজালমুক্ত ঝাল মরিচ গুঁড়ার গোপন কথা"
            ),
            image_prompt=(
                "Photorealistic crisp morning photography of vibrant sun-dried whole deep-red "
                "chili peppers neatly spread on a traditional Bangladeshi woven bamboo tray "
                "in a sunny earthen courtyard with soft natural shadows"
            ),
            expected_subject_en="dried whole red chili peppers on woven bamboo tray",
            library_fallback_key="02_spices_bowls",
            crop_readiness_note_bn="বাছাই করা লাল মরিচ শুকানোর ও মান পরীক্ষার দৃশ্য।",
        ),
        SeasonalTheme(
            theme_id="spice_jars_flatlay",
            category="Business Updates",
            slot_group="evening",
            story_focus_bn=(
                "স্বচ্ছ কাঁচের বয়ামে যত্ন করে সংরক্ষিত খাঁটি হলুদ-মরিচ গুঁড়া ও ঘরোয়া মশলার মান নিয়ন্ত্রণ"
            ),
            image_prompt=(
                "Photorealistic evening tabletop flatlay of three completely blank clear corked "
                "glass spice jars containing bright yellow turmeric powder, red chili powder, "
                "and whole dried chilies tied with jute twine on coarse burlap cloth"
            ),
            expected_subject_en="three plain clear glass jars of turmeric and red chili",
            library_fallback_key="05_glass_bottles_oil",
            crop_readiness_note_bn="খাঁটি মশলার নিরাপদ ও পরিচ্ছন্ন সংরক্ষণ।",
        ),
    ]

    if is_harvest_window:
        themes.append(
            SeasonalTheme(
                theme_id="mustard_harvest_kula",
                category="Seasonal Offers",
                slot_group="morning",
                story_focus_bn=(
                    "নতুন মৌসুমে ঈশ্বরদীর মাঠ থেকে সরিষা তোলা ও বাছাই শুরু হওয়ার আনন্দঘন সকাল"
                ),
                image_prompt=(
                    "Photorealistic morning light photo of rural Bangladesh mustard harvest with "
                    "a bamboo kula tray holding tiny round dark-brown Brassica mustard seeds and "
                    "a sprig of yellow rapeseed flower in sunlit green field"
                ),
                expected_subject_en="bamboo kula with dark mustard seeds in mustard field",
                library_fallback_key="07_mustard_harvest",
                crop_readiness_note_bn="ফাল্গুন–চৈত্র মাসে সরিষা কাটার প্রকৃত মৌসুম।",
            )
        )
    else:
        themes.append(
            SeasonalTheme(
                theme_id="mustard_bloom_field",
                category="Seasonal Offers",
                slot_group="morning",
                story_focus_bn=(
                    "শীতের সকালে সবুজ ক্ষেতে ফোটা হলুদ সরিষা ফুলের অপরূপ দৃশ্য এবং আগামী ১–২ মাস পর "
                    "নতুন সরিষা উঠলেই খাঁটি তেল ভাঙানোর আগাম প্রস্তুতির গল্প"
                ),
                image_prompt=(
                    "Photorealistic crisp morning photograph of blooming yellow rapeseed "
                    "mustard plants (Brassica juncea) in rural Bangladeshi agricultural plains, "
                    "clusters of tiny four-petal yellow blossoms on branching green stems under "
                    "soft winter sunlight, vast countryside horizon"
                ),
                expected_subject_en="lush blooming yellow mustard flower field in rural Bangladesh",
                library_fallback_key="01_mustard_oil",
                crop_readiness_note_bn=(
                    "সরিষা এখনো ওঠেনি—মাঠে কেবল হলুদ ফুল ফুটেছে, নতুন ফসল উঠতে আরও ১–২ মাস বাকি!"
                ),
            )
        )

    return themes


def compute_prompt_variation(theme_prompt: str, *, target_date: date, slot: str) -> tuple[str, int]:
    """Attach daily composition/lighting variety and a deterministic unique seed."""
    seed_bytes = hashlib.sha256(f"{target_date.isoformat()}:{slot}".encode()).digest()
    seed = int.from_bytes(seed_bytes[:4], "big") % 2_000_000_000
    angle = _COMPOSITION_VARIATIONS[seed % len(_COMPOSITION_VARIATIONS)]
    return f"{theme_prompt}, {angle}", seed


def pick_seasonal_theme(
    info: BangladeshSeasonInfo,
    *,
    slot: str = "morning",
    topic_hint: str | None = None,
    recent_categories: list[str] | None = None,
    avoid_theme_keys: list[str] | None = None,
) -> SeasonalTheme:
    """Select a diverse theme avoiding consecutive repeats across slots and days."""
    themes = get_seasonal_story_themes(info)
    slot_group, _ = _resolve_slot_time_label(slot)

    if topic_hint:
        low = topic_hint.lower()
        for t in themes:
            if any(k in low for k in ("হলুদ", "turmeric")) and "turmeric" in t.theme_id:
                return t
            if any(k in low for k in ("মরিচ", "chili")) and "chili" in t.theme_id:
                return t
            if any(k in low for k in ("ক্ষেত", "ফুল", "মৌসুম", "harvest", "field")) and (
                t.category == "Seasonal Offers"
            ):
                return t
            if any(k in low for k in ("ঘানি", "ghani")) and (
                t.category == "Traditional Ghani Production"
            ):
                return t

    eligible = [t for t in themes if t.slot_group in {slot_group, "any"}] or themes
    avoid_set = set(avoid_theme_keys or ())
    recent_cats = list(recent_categories or ())

    # Prefer themes whose library key / theme_id wasn't used in recent posts
    fresh_pool = [
        t
        for t in eligible
        if t.theme_id not in avoid_set and t.library_fallback_key not in avoid_set
    ]
    pool = fresh_pool or eligible

    # Also avoid immediate back-to-back identical category when alternatives exist
    if recent_cats:
        last_cat = recent_cats[0]
        diff_cat = [t for t in pool if t.category != last_cat]
        if diff_cat:
            pool = diff_cat

    slot_num = 0 if slot_group == "morning" else (1 if slot_group == "midday" else 2)
    # Coprime rotation across all days & slots (never collapses like *3 % 3)
    idx = (info.gregorian_date.toordinal() * 5 + slot_num * 3) % len(pool)
    return pool[idx]
