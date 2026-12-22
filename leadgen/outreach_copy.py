#!/usr/bin/env python3
"""Canonical SoftUGC outreach copy engine (multi-profile deterministic + LLM-guided sequences)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
import re
import ssl
from typing import Any, Callable, Literal, Mapping
from urllib.parse import urlparse

SOFTUGC_PITCH_TEXT = (
    "We run SoftUGC. It's organic distribution using AI short-form video and a network "
    "of accounts we own. Works as a growth arm that runs itself: 183.5M views in 90 days, "
    "no shoots, traffic costs 13 to 40x less than standard clippers."
)
# DEPRECATED — kept exported only for backwards-compatible imports and stripping legacy drafts.
# Active sequence builders MUST use START_OFFER_TEXT / WHALE_OFFER_TEXT (never revshare-only).
REVSHARE_OFFER_TEXT = (
    "We work on revshare or CPA and you only cover the production costs. "
    "Want to see 3 example reels for your brand, to check how it could work for you?"
)
START_OFFER_TEXT = (
    "We start with a $2,000 2-month Start (500K-2M+ organic views target, zero shoots) "
    "before scaling to our Mo 3+ fixed + sales-share tier. "
    "Open to seeing 2-3 niche example reels and live dashboard numbers for your brand?"
)
WHALE_PITCH_TEXT = (
    "We run SoftUGC: full-scale AI short-form mass production on our owned account network, "
    "delivering 183.5M views in 90 days and 1 500+ reels/mo with zero shoots, "
    "13-40x cheaper than standard clippers."
)
WHALE_CTA_TEMPLATE = "Want to see 3 demo reels for {brand}?"
WHALE_OFFER_TEXT = (
    f"{WHALE_PITCH_TEXT} Want to see 3 demo reels for your brand?"
)
WHALE_WHATSAPP_STEP3_TEXT = (
    "Hey, bumping this once in case it got buried. "
    "Happy to send 3 quick demo reels for {brand} whenever you want to take a look."
)
VLAD_STEP2_TEMPLATE = (
    "Hey, regarding last message, we could bring you 500K-2M reach to your targeted audience "
    "(which equals highly qualified {audience})\n\n"
    "So if you’re down just lmk if you wanna see the demo reels and I’ll send them to you, "
    "so we could break the ice here"
)
VLAD_STEP3_TEXT = "You’re doing me dirty mate... :((("
VLAD_STEP3_IMAGE_URL = "/media/outreach/4fa85f083f9e2911.jpg"
DEFAULT_VACANCY_SHOWCASE_URL = "https://tmxfy.github.io/"
EGOBREAK_STEP3_TEXT = "If scaling short-form isn't a focus right now I'll leave it."

ANTI_NEEDY_BANNED_PATTERNS: tuple[str, ...] = (
    "just checking in",
    "would love to hop on",
    "would love to",
    "no worries if not",
    "is there any chance",
    "doing me dirty",
    "sorry to bother",
    "hate to bother",
    "circling back",
    "touching base",
    "if you have a quick moment",
    "pick your brain",
)

_ANTI_NEEDY_COMPILED: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (
        phrase,
        re.compile(r"\b" + r"\s+".join(re.escape(tok) for tok in phrase.split()) + r"\b", re.I),
    )
    for phrase in sorted(ANTI_NEEDY_BANNED_PATTERNS, key=len, reverse=True)
)


def has_needy_language(text: str) -> list[str]:
    """Detect banned needy/low-status outreach phrases for Tier-1 Whale Variant B & Co-Pilot."""
    raw = str(text or "")
    if not raw.strip():
        return []
    normalized = raw.replace("\u2019", "'").replace("\u2018", "'")
    accepted_spans: list[tuple[int, int, str]] = []
    for phrase, pat in _ANTI_NEEDY_COMPILED:
        for m in pat.finditer(normalized):
            start, end = m.span()
            if any(a_start <= start and end <= a_end for a_start, a_end, _ in accepted_spans):
                continue
            accepted_spans.append((start, end, phrase))
    accepted_spans.sort(key=lambda item: item[0])
    seen: set[str] = set()
    hits: list[str] = []
    for _, _, phrase in accepted_spans:
        if phrase not in seen:
            seen.add(phrase)
            hits.append(phrase)
    return hits


VALID_AUDIENCES = frozenset({"buyers", "students", "users", "players", "listeners"})
SUPPORTED_COPY_PROFILES = frozenset(
    {
        "softugc_v3",
        "softugc_v3_ru",
        "whale_mass",
        "whale_mass_ru",
        "whale_egobreak",
        "agency_whitelabel_ru",
        "agency_whitelabel_en",
        "vacancy_ru",
        "vacancy_en",
        "ru_expert",
        "social_manual_bridge",
        "ofm",
        "b2b_legacy",
        "gcc_mena_ar",
        "gcc_mena_en",
    }
)
PROFILE_METADATA: dict[str, dict[str, Any]] = {
    "softugc_v3": {
        "language": "en",
        "delays": (0, 72, 96),
        "allows_step3_image": False,
        "variant_key": "",
        "prewarm_story": False,
        "voice_followup": False,
    },
    "softugc_v3_ru": {
        "language": "ru",
        "delays": (0, 72, 96),
        "allows_step3_image": False,
        "variant_key": "",
        "prewarm_story": False,
        "voice_followup": False,
    },
    "whale_mass": {
        "language": "en",
        "delays": (0, 48, 96),
        "allows_step3_image": True,
        "variant_key": "A",
        "prewarm_story": True,
        "voice_followup": False,
    },
    "whale_mass_ru": {
        "language": "ru",
        "delays": (0, 48, 96),
        "allows_step3_image": False,
        "variant_key": "A",
        "prewarm_story": True,
        "voice_followup": False,
    },
    "whale_egobreak": {
        "language": "en",
        "delays": (0, 48, 72),
        "allows_step3_image": False,
        "variant_key": "B",
        "prewarm_story": True,
        "voice_followup": False,
    },
    "agency_whitelabel_ru": {
        "language": "ru",
        "delays": (0, 48, 96),
        "allows_step3_image": False,
        "prewarm_story": False,
        "voice_followup": False,
    },
    "agency_whitelabel_en": {
        "language": "en",
        "delays": (0, 48, 96),
        "allows_step3_image": False,
        "prewarm_story": False,
        "voice_followup": False,
    },
    "vacancy_ru": {"language": "ru", "delays": (0, 24, 72), "allows_step3_image": False},
    "vacancy_en": {"language": "en", "delays": (0, 24, 72), "allows_step3_image": False},
    "ru_expert": {"language": "ru", "delays": (0, 48), "allows_step3_image": False},
    "social_manual_bridge": {"language": None, "delays": (0,), "allows_step3_image": False},
    "ofm": {"language": "en", "delays": (0, 24, 24), "allows_step3_image": True},
    "b2b_legacy": {"language": "en", "delays": (0, 24, 24), "allows_step3_image": True},
    "gcc_mena_ar": {"language": "ar", "delays": (0, 48, 96), "allows_step3_image": False},
    "gcc_mena_en": {"language": "en", "delays": (0, 48, 96), "allows_step3_image": False},
}

_LEGACY_BRAND_RE = re.compile(r"\bCreator\s*OS\b", re.I)
_REVSHARE_CPA_RE = re.compile(r"\b(?:rev[- ]?share|revenue[- ]?share|cpa)\b", re.I)
_URL_STRIP_RE = re.compile(r"https?://\S+|t\.me/\S+|www\.\S+|@[A-Za-z0-9_]+|\{[A-Za-z0-9_]+\}", re.I)
_METRIC_STRIP_RE = re.compile(r"\b\d+(?:[.,]\d+)?[kKmMкКмМ%xх]*\b")
_NEUTRAL_TECH_TOKENS_RE = re.compile(
    r"\b(?:SoftUGC|AI|UGC|WhatsApp|Telegram|CPM|CTR|KPI|ROI|CPA|Revshare|B2B|D2C|SaaS|IG|TikTok|Snapchat|Shorts|Reels|Instagram|YouTube|Whop|Content\s+Rewards|Tim\s+RbM|RbM|faceless|GCC|MENA|KSA|UAE)\b",
    re.I,
)


@dataclass(frozen=True)
class OutreachStepSpec:
    """Single step definition in an outreach cadence."""

    step_order: int
    delay_hours: int
    template_text: str
    image_url: str | None = None
    send_as_voice: bool = False
    send_as_video_note: bool = False
    voice_script_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_order": self.step_order,
            "delay_hours": self.delay_hours,
            "template_text": self.template_text,
            "image_url": self.image_url,
            "send_as_voice": self.send_as_voice,
            "send_as_video_note": self.send_as_video_note,
            "voice_script_hint": self.voice_script_hint,
        }


@dataclass(frozen=True)
class OutreachSequence:
    """Complete resolved outreach sequence across Step 1..3 for a lead/campaign."""

    copy_profile: str
    language: str
    provider: str
    step1_text: str
    step2_text: str
    step3_text: str
    step3_image_url: str | None
    audience: str
    steps: tuple[OutreachStepSpec, ...]
    used_llm: bool = False
    variant_key: str = ""
    prewarm_story: bool = False
    voice_followup: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "copy_profile": self.copy_profile,
            "language": self.language,
            "provider": self.provider,
            "first_touch": self.step1_text,
            "step1_text": self.step1_text,
            "hook": self.step1_text,
            "followup_1": self.step2_text,
            "step2_text": self.step2_text,
            "followup_2": self.step3_text,
            "step3_text": self.step3_text,
            "step3_image_url": self.step3_image_url,
            "audience": self.audience,
            "used_llm": self.used_llm,
            "variant_key": self.variant_key,
            "prewarm_story": self.prewarm_story,
            "voice_followup": self.voice_followup,
            "send_as_video_note": False,
            "steps": [s.to_dict() for s in self.steps],
        }

_NON_PERSON_RE = re.compile(
    r"\b(?:"
    r"labs|studio|group|capital|network|exchange|pay|wallet|chain|protocol|finance|"
    r"marketing|partnership|community|media|tech|coin|token|dao|ai|io|xyz|app|bot|soft|crm|"
    r"founder|ceo|cto|cmo|bd|head|lead|dev|growth|kol|web3|crypto|defi|nft|tg|ws|official|support|"
    r"team|agency|global|ventures|digital|club|hub|game|games|gaming|sports|play|store|shop|cloud|data|"
    r"hi|hey|hello|there|admin|user|owner|manager|sales|info|contact|product|company"
    r")\b",
    re.I,
)
_PLACEHOLDER_RE = re.compile(
    r"(?:\[[^\]]*\]|\{[^}]*\}|u\+[0-9a-f]{4}|\b(?:hi|hey|hello)\s+there\b)",
    re.I,
)
_HN_PREFIX_RE = re.compile(r"^(?:show|ask|launch|tell)\s+hn\s*:\s*", re.I)
_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")
_ARABIC_RE = re.compile(r"[\u0600-\u06FF]")
_GENERIC_SITE_BASES = frozenset(
    {
        "t",
        "x",
        "twitter",
        "linkedin",
        "itunes",
        "apps",
        "play",
        "github",
        "gitlab",
        "npmjs",
        "pypi",
        "medium",
        "substack",
        "youtube",
        "youtu",
        "instagram",
        "facebook",
        "tiktok",
        "discord",
        "notion",
        "linktr",
        "linktree",
        "beacons",
        "carrd",
        "docs",
        "drive",
        "chromewebstore",
        "lu",
        "luma",
        "news",
        "huggingface",
        "calendly",
        "ycombinator",
    }
)
_COMMON_FIRST_NAMES = frozenset(
    {
        "alex", "alexander", "alexey", "andrew", "andrey", "anna", "anton", "artem",
        "ben", "bob", "brian", "chris", "dan", "daniel", "david", "denis", "dima",
        "dmitry", "elena", "emma", "eric", "evgeny", "george", "igor", "ilya", "ivan",
        "jack", "jake", "james", "jane", "jason", "jeff", "jeremy", "john", "josh",
        "julia", "kate", "katya", "kevin", "kirill", "leo", "liam", "luke", "maksim",
        "maria", "mark", "matt", "matthew", "max", "maxim", "michael", "mike", "misha",
        "natalia", "nick", "nikita", "noah", "oleg", "olga", "olya", "pasha", "paul",
        "pavel", "peter", "roman", "ryan", "sam", "sarah", "sasha", "sergey", "simon",
        "sophia", "stanislav", "steve", "tim", "tom", "valeria", "victor", "vlad",
        "vladimir", "will", "william", "yuri",
    }
)


def _extract_personal_first_name(raw_name: str, raw_company: str = "") -> str:
    """Return a clean Latin personal first name, or '' if raw_name is a brand/handle/placeholder."""
    text = (raw_name or "").strip()
    if not text or _PLACEHOLDER_RE.search(text):
        return ""
    if text.startswith("@") or "://" in text or "t.me/" in text.lower():
        return ""
    if re.search(r"\d", text) or "." in text or "_" in text:
        return ""
    comp_clean = re.sub(r"[^a-z0-9]+", "", (raw_company or "").lower())
    name_clean = re.sub(r"[^a-z0-9]+", "", text.lower())
    if comp_clean and name_clean and (name_clean == comp_clean or name_clean in comp_clean):
        return ""
    if _NON_PERSON_RE.search(text):
        return ""
    ascii_text = re.sub(r"[^\x00-\x7F]+", " ", text).strip()
    tokens = [t for t in re.split(r"[\s|/,&\-]+", ascii_text) if t]
    if not tokens or len(tokens) > 3:
        return ""
    first = tokens[0]
    if not re.fullmatch(r"[A-Z][a-z]{1,13}", first):
        return ""
    if _NON_PERSON_RE.search(first):
        return ""
    return first


def _looks_like_person_only(text: str) -> bool:
    """Detect strings that are just a human name ('Anna Bozina', 'Olya M', 'Валерия') rather than a brand."""
    s = (text or "").strip()
    if not s:
        return True
    if _CYRILLIC_RE.search(s):
        return True
    if _NON_PERSON_RE.search(s):
        return False
    tokens = [t for t in re.split(r"\s+", s) if t]
    if len(tokens) == 3 and re.fullmatch(r"[A-Z][a-z]{1,14}", tokens[0]) and re.fullmatch(r"[A-Z]\.?", tokens[1]) and re.fullmatch(r"[A-Z][a-z]{1,16}", tokens[2]):
        return True
    if len(tokens) == 2 and re.fullmatch(r"[A-Z][a-z]{1,14}", tokens[0]) and re.fullmatch(r"[A-Z]\.?|[A-Z][a-z]{1,16}", tokens[1]):
        if tokens[0].lower() in _COMMON_FIRST_NAMES or len(tokens[1].rstrip(".")) == 1:
            return True
    if len(tokens) == 1 and tokens[0].lower() in _COMMON_FIRST_NAMES:
        return True
    return False


def _humanize_slug(slug: str, their_angle: str = "") -> str:
    """Convert lowercase slugs ('dontgetrekt', 'django-hurricane', '311wrapped') into clean titles."""
    raw = (slug or "").strip()
    if not raw:
        return ""
    norm = re.sub(r"[^a-z0-9]", "", raw.lower())
    if their_angle and norm:
        for m in re.finditer(r"\b([A-Z0-9][A-Za-z0-9\.\-]+(?:\s+[A-Z0-9][A-Za-z0-9\.\-]+)?)\b", their_angle[:140]):
            cand = m.group(1).strip()
            if re.sub(r"[^a-z0-9]", "", cand.lower()) == norm:
                return cand
    if "-" in raw or "_" in raw:
        parts = [p for p in re.split(r"[\-_]+", raw) if p]
        return " ".join(p.upper() if p.lower() in {"ai", "io", "ui", "ux", "db", "os", "sdk", "api"} else p[:1].upper() + p[1:] for p in parts)
    m_num = re.fullmatch(r"(\d+)([a-z]{3,})", raw)
    if m_num:
        return f"{m_num.group(1)} {m_num.group(2).capitalize()}"
    known_compounds = {
        "dontgetrekt": "DontGetRekt",
        "looptranscribe": "LoopTranscribe",
        "infinitychat": "InfinityChat",
        "screenstudio": "ScreenStudio",
        "cryptocanal": "CryptoCanal",
    }
    if raw.lower() in known_compounds:
        return known_compounds[raw.lower()]
    if raw == raw.lower() and len(raw) <= 22:
        return raw[:1].upper() + raw[1:]
    return raw


def _brand_from_site(site: str, their_angle: str = "", *, allow_ru_tlds: bool = False) -> str:
    s = (site or "").strip()
    if not s:
        return ""
    host = (urlparse(s if "://" in s else f"https://{s}").hostname or "").lower().removeprefix("www.")
    if not host or (not allow_ru_tlds and host.endswith((".ru", ".su", ".рф", ".xn--p1ai"))):
        return ""
    try:
        from leadgen.softugc_v3_copy import _SKIP_BRAND_HOSTS
    except ImportError:
        from softugc_v3_copy import _SKIP_BRAND_HOSTS  # type: ignore[no-redef]
    if host in _SKIP_BRAND_HOSTS or any(host.endswith("." + h) for h in _SKIP_BRAND_HOSTS):
        return ""
    parts = [p for p in host.split(".") if p]
    if not parts:
        return ""
    base = parts[-2] if len(parts) >= 3 and parts[0] in {"app", "get", "try", "use", "go", "my", "hey", "docs", "join"} else parts[0]
    if not base or base in _GENERIC_SITE_BASES or len(base) < 2:
        return ""
    return _humanize_slug(base, their_angle=their_angle)


_RU_NON_PERSON_FIRST_RE = re.compile(
    r"^(?:школа|агентство|студия|канал|блог|проект|вакансия|ищем|нужен|нужна|нужны|требуется|"
    r"работа|команда|отдел|сервис|клиника|бренд|магазин|онлайн|курс|клуб|академия|сообщество|"
    r"подработка|продюсер|маркетинг|реклама|видео|рилс|контент|smm|hr|ceo|founder)$",
    re.I,
)


def _extract_personal_first_name_ru(raw_name: str, raw_company: str = "") -> str:
    """Extract a clean personal first name (Cyrillic or Latin) for Russian DMs, or ''."""
    text = (raw_name or "").strip()
    if not text or _PLACEHOLDER_RE.search(text):
        return ""
    if text.startswith("@") or "://" in text or "t.me/" in text.lower():
        return ""
    if re.search(r"\d", text) or "." in text or "_" in text:
        return ""
    if _NON_PERSON_RE.search(text):
        return ""
    comp_clean = re.sub(r"[^a-zа-яё0-9]+", "", (raw_company or "").lower())
    name_clean = re.sub(r"[^a-zа-яё0-9]+", "", text.lower())
    if comp_clean and name_clean and (name_clean == comp_clean or name_clean in comp_clean):
        return ""
    tokens = [t for t in re.split(r"[\s|/,&\-]+", text) if t]
    if not tokens or len(tokens) > 3:
        return ""
    first = tokens[0]
    if _RU_NON_PERSON_FIRST_RE.match(first):
        return ""
    if re.fullmatch(r"[А-ЯЁ][а-яё]{1,14}", first) or re.fullmatch(r"[A-Z][a-z]{1,13}", first):
        return first
    return ""


def _looks_like_ru_person_only(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return True
    if _NON_PERSON_RE.search(s):
        return False
    tokens = [t for t in re.split(r"\s+", s) if t]
    if not tokens or len(tokens) > 3:
        return False
    if any(_RU_NON_PERSON_FIRST_RE.match(t) for t in tokens):
        return False
    if len(tokens) == 1 and re.fullmatch(r"[А-ЯЁ][а-яё]{1,14}", tokens[0]):
        return True
    if len(tokens) in (2, 3) and all(re.fullmatch(r"[А-ЯЁ][а-яё]{1,16}\.?", t) for t in tokens):
        return True
    return _looks_like_person_only(s) if not _CYRILLIC_RE.search(s) else False


def clean_brand_name(
    raw_name: str,
    site: str = "",
    their_angle: str = "",
    *,
    allow_cyrillic: bool = False,
    allow_arabic: bool = False,
    lead_name: str = "",
) -> str:
    """Extract a clean product/brand name (Latin only by default, or Cyrillic/Arabic when enabled)."""
    raw = (raw_name or "").strip()
    raw = _PLACEHOLDER_RE.sub("", raw).strip()
    raw = _HN_PREFIX_RE.sub("", raw).strip()
    raw = re.sub(r"^\d+[\.\)]\s*", "", raw).strip()
    raw = re.sub(r"https?://\S+", "", raw, flags=re.I).strip().strip("/")

    person_checker = _looks_like_ru_person_only if allow_cyrillic else _looks_like_person_only

    # Handle "Jeremy | OpenEden" -> "OpenEden", vs "OpenEden | RWA" -> "OpenEden"
    if "|" in raw:
        pieces = [p.strip() for p in raw.split("|") if p.strip()]
        if len(pieces) >= 2 and person_checker(pieces[0]) and not person_checker(pieces[1]):
            raw = pieces[1]
        elif pieces:
            raw = pieces[0]

    # Strip trailing parenthetical ("ScreenStudio (YC W26)" -> "ScreenStudio")
    raw = re.sub(r"\s*\([^)]*\)\s*$", "", raw).strip()
    # Strip " — subtitle" or " - subtitle" if brand precedes description
    raw = re.split(r"\s+[—–:]\s+|\s+-\s+", raw, maxsplit=1)[0].strip()

    try:
        from leadgen.softugc_v3_copy import is_person_name_not_brand as _is_person_name_not_brand
    except ImportError:
        from softugc_v3_copy import is_person_name_not_brand as _is_person_name_not_brand  # type: ignore[no-redef]

    if (
        raw.startswith("@")
        or "_" in raw
        or len(raw) > 36
        or person_checker(raw)
        or _is_person_name_not_brand(raw, lead_name=lead_name)
    ):
        raw = ""

    if raw and not _ARABIC_RE.search(raw) and raw == raw.lower() and " " not in raw:
        raw = _humanize_slug(raw, their_angle=their_angle)

    if not raw:
        raw = _brand_from_site(site, their_angle=their_angle, allow_ru_tlds=allow_cyrillic)

    if not raw and their_angle and not _CYRILLIC_RE.search(their_angle[:60]):
        m = re.search(
            r"\b(?:founder|co-founder|ceo|cmo|creator|head|growth|building)\s+(?:at|of|@)\s+([A-Z][A-Za-z0-9\.\-]{1,22}(?:\s+[A-Z][A-Za-z0-9\.\-]{1,18})?)",
            their_angle,
            flags=re.I,
        )
        if m:
            cand = m.group(1).strip().lstrip("@")
            if not _looks_like_person_only(cand):
                raw = _humanize_slug(cand, their_angle=their_angle)

    if not allow_cyrillic and _CYRILLIC_RE.search(raw):
        return ""
    if not allow_arabic and _ARABIC_RE.search(raw):
        return ""
    return raw.strip(" .,;:-/!?")


def _clean_company_for_ping(company: str, site: str = "", name: str = "") -> str:
    """Extract a concise, human-looking company/product name without URLs or placeholders."""
    brand = clean_brand_name(company, site=site)
    if not brand and name and not _extract_personal_first_name(name, ""):
        brand = clean_brand_name(name, site=site)
    if not brand or len(brand) < 2:
        return "your product"
    if len(brand) > 24:
        brand = brand[:24].rstrip()
    return brand


def micro_ping_first_touch(
    name: str,
    company: str,
    category: str = "",
    site: str = "",
    angle: str = "",
) -> str:
    """Short 1-line question (<=120 chars, no links, no case dump) to break Telegram banner blindness."""
    del category, angle
    comp = _clean_company_for_ping(company, site=site, name=name)
    first_name = _extract_personal_first_name(name, comp)
    if first_name:
        msg = (
            f"Hey {first_name}, saw {comp}, are you already running organic "
            f"IG/TikTok reels for it, or mostly focusing on product?"
        )
        if len(msg) > 120:
            msg = f"Hey {first_name}, saw {comp}, running organic IG/TikTok reels yet, or focused on product?"
    else:
        msg = (
            f"Hey, saw {comp}, are you already running organic "
            f"IG/TikTok reels for it, or mostly focusing on product?"
        )
        if len(msg) > 120:
            msg = f"Hey, saw {comp}, running organic IG/TikTok reels yet, or mostly focused on product?"
    return msg[:120].strip()


_ML_TRAINING_NOISE_RE = re.compile(
    r"(?:\b(?:model\s+training|ai\s+training|ml\s+training|llm\s+training|pre-?training|"
    r"robot\w*\s+training|training\s+robot\w*|training\s+data\w*|"
    r"fine-?tuning\s+courses?|voice\s+ai|audio\s+transcription|speech-to-text)\b|"
    r"обучен\w*\s+(?:модел\w*|нейросет\w*|llm|ии|агент\w*|робот\w*)|машинн\w*\s+обучен\w*|дообучен\w*)",
    re.I,
)
_AUD_EDTECH_RE = re.compile(
    r"\b(?:edtech|online\s+course\w*|cohort\w*|bootcamp\w*|tutoring|language\s+learning|"
    r"exam\s+prep|flashcard\w*|study\s+app|learning\s+platform|academy|обучен\w*|курс\w*|школ\w*)\b",
    re.I,
)
_AUD_GAMING_CAT_RE = re.compile(r"\b(?:gaming|gamefi|igaming|gamedev)\b", re.I)
_AUD_GAMING_DESC_RE = re.compile(
    r"\b(?:roblox|fivem|minecraft|fortnite|steam\s+game|mobile\s+game|browser\s+game|"
    r"multiplayer\s+game|puzzle|arcade|shooter|rpg\b|mmorpg|roguelike|survivors\b|"
    r"play-to-earn|p2e\b|esports|game\s+studio)\b",
    re.I,
)
_AUD_AUDIO_RE = re.compile(
    r"\b(?:podcast\w*|music\s+artist\w*|record\s+label|spotify|soundcloud|radio\s+show|"
    r"audiobook\w*|streaming\s+music|подкаст\w*|лейбл)\b",
    re.I,
)
_AUD_ECOM_CAT_RE = re.compile(
    r"(?:\be-?com(?:merce)?\b|\bd2c\b|\bdtc\b|\bretail\b|\bmerch\b|агентств|agency|agencies|сервис\s*/\s*агентств)",
    re.I,
)
_AUD_ECOM_DESC_RE = re.compile(
    r"\b(?:shopify\s+brand|shopify\s+store|d2c\s+brand|dtc\s+brand|skincare|cosmetics|"
    r"supplement\w*|apparel|clothing\s+brand|jewelry|physical\s+product\w*|merch\s+store)\b",
    re.I,
)
_SOFTWARE_CAT_RE = re.compile(
    r"(?:\bsaas\b|\bdefi\b|\bdex\b|\bcex\b|\bfintech\b|\binfra\b|\bdev\b|проп|платёж|токен)",
    re.I,
)


def infer_lead_audience(
    category: str = "",
    company: str = "",
    their_angle: str = "",
    site: str = "",
) -> str:
    """Infer Vlad's Step 2 {audience} noun: buyers | students | users | players | listeners."""
    cat = (category or "").strip()
    cat_low = cat.lower()
    is_software = bool(_SOFTWARE_CAT_RE.search(cat_low))
    desc = f"{company or ''} {their_angle or ''} {site or ''}".strip()
    clean_all = _ML_TRAINING_NOISE_RE.sub(" ", f"{cat} {desc}")
    clean_desc = _ML_TRAINING_NOISE_RE.sub(" ", desc)

    if _AUD_EDTECH_RE.search(clean_all):
        return "students"
    if _AUD_GAMING_CAT_RE.search(cat_low) and not re.search(r"\bai\b", cat_low):
        return "players"
    if _AUD_GAMING_DESC_RE.search(clean_desc):
        return "players"
    if cat_low in {"podcast", "music", "audio", "подкаст", "музыка", "аудио"}:
        return "listeners"
    if not is_software and _AUD_AUDIO_RE.search(clean_all):
        return "listeners"
    if _AUD_ECOM_CAT_RE.search(cat_low):
        return "buyers"
    if not is_software and _AUD_ECOM_DESC_RE.search(clean_desc):
        return "buyers"
    return "users"


def _d2c_pain(opener: str) -> str:
    return (
        f"{opener} You're probably running into the same thing most consumer brands hit: "
        "ad CPMs keep climbing, and product seeding delays from shipping physical samples to creators "
        "take weeks just to find one winning reel, while zero-shoot daily AI UGC output lets you test fresh angles every day."
    )


def _infer_subniche_pain(
    brand: str,
    category: str = "",
    their_angle: str = "",
    source: str = "",
) -> str:
    """Build Vlad's individualized Paragraph 1 ('Saw {Brand}. You're probably running into...')."""
    src = (source or "").strip().lower()
    cat_low = (category or "").strip().lower()
    blob = f"{cat_low} {(their_angle or '').lower()}"
    clean_b = brand.rstrip(".!?") if brand else ""
    opener = f"Saw {clean_b}." if clean_b else "Came across what you're building."

    if src == "linkedin_jobs" or "hiring" in src:
        subject = brand or "your team"
        return (
            f"Saw {subject} is hiring on the content side. Relying on a single in-house creator "
            "makes it tough to test enough hook variations and scale daily volume without burning budget."
        )
    if src == "meta_ads" or "active meta video ads" in blob:
        subject = brand or "your team"
        return (
            f"Saw {subject} is running video ads right now. Paid social works until creative fatigue "
            "kicks in and CAC creeps up faster than your team can ship fresh variations."
        )
    if (
        src in ("tma_apps", "tma", "telegram_mini_apps", "mini_apps")
        or src.startswith("tma_")
        or re.search(
            r"(?:\btma_apps\b|\btma\b|\btelegram\s+mini[\s-]?apps?\b|\btg\s+mini[\s-]?apps?\b|"
            r"\bmini[\s-]?apps?\b|\btelegram\s+stars\b|\btapps\.center\b|\bfindmini\b)",
            blob,
        )
    ):
        return (
            f"{opener} You're probably running into the same thing most Telegram Mini App teams hit: "
            "Telegram Ads and catalog traffic burn out fast as CPMs keep rising, leaving growth stuck inside the same bubble. "
            "External AI short-form distribution sends fresh organic users directly into the Mini App every day."
        )
    if (
        src in ("tg_ad_spy", "tg_adspy", "telegram_ads", "tg_ads")
        or src.startswith("tg_ad_spy")
        or re.search(r"(?:\btg_ad_spy\b|\btelegram\s+ads?\b|\btg\s+ads?\b|\bpaid\s+channel\s+seeding\b)", blob)
    ):
        return (
            f"{opener} Paid channel seeding and Telegram Ads usually give you a one-day spike while CPM keeps rising, "
            "so acquisition drops back down as soon as you pause spend. "
            "External AI reels compound daily user acquisition without paying per post every week."
        )
    if (
        src in ("app_stores", "app_store", "mobile_ua", "ios_app", "android_app", "play_store")
        or src.startswith(("app_store", "mobile_ua"))
        or re.search(
            r"(?:\bapp_stores?\b|\bmobile_ua\b|\bmobile\s+ua\b|\bmobile\s+app\w*\b|"
            r"\b(?:ios|android)(?:\s*(?:/|&|and)\s*(?:ios|android))?\s+app\w*\b|"
            r"\bapp\s+store\b|\bgoogle\s+play\b|\bsubscription\s+app\w*\b)",
            blob,
        )
    ):
        return (
            f"{opener} You're probably running into the same thing most mobile apps hit: "
            "mobile UA creative fatigue sets in every 5-7 days and drives up CPI and CAC faster than teams can test new hooks. "
            "Mass AI UGC variations keep creatives fresh daily and drop install costs."
        )
    if src in ("d2c", "tiktok_shop", "d2c_whatsapp", "ecom", "e-com", "shopify") or src.startswith(("d2c", "tiktok_shop")):
        return _d2c_pain(opener)
    if re.search(r"(?:агентств|agency|agencies|\bbd\b|advisory|consulting|venture\s+studio|kol\s+marketing|pr\s+agency|marketing\s+partner)", blob):
        return (
            f"{opener} You're probably running into the same thing most agencies hit: "
            "every new client means more manual BD, and outreach just scales 1:1 with your hours. "
            "Makes it tough to get consistent deal flow when you're always starting from scratch."
        )
    if _AUD_GAMING_DESC_RE.search(blob) or (cat_low == "gaming" or "gamefi" in blob or "igaming" in blob):
        return (
            f"{opener} You're probably running into the same thing most game studios hit: "
            "paid UA eats margin fast, and posting from one brand page rarely brings enough steady organic players to compound."
        )
    if re.search(r"(?:проп|prop\s*trad|prop\s*firm|\bcex\b|бирж|exchange|trading\s+platform|funded\s+trader|broker)", blob):
        return (
            f"{opener} You're probably running into the same thing most trading platforms hit: "
            "KOL promos spike signups for a day and die off, while paid ads get restricted or priced out fast."
        )
    if re.search(r"(?:\bdefi\b|\bdex\b|\btvl\b|staking|liquidity|yield|perp|lending|web3|protocol|wallet|on-?chain|\brwa\b|token)", blob):
        return (
            f"{opener} You're probably running into the same thing most Web3 teams hit: "
            "X posts and AMAs mostly recycle the same crypto-native crowd, while bringing in fresh users outside that bubble costs a fortune."
        )
    if re.search(r"(?:платёж|финтех|fintech|payment|neobank|remittance|card\b|checkout|invoic|payroll|banking)", blob):
        return (
            f"{opener} You're probably running into the same thing most fintech teams hit: "
            "paid acquisition gets expensive fast, and trust-building video content takes too much manual work to ship daily."
        )
    if _AUD_EDTECH_RE.search(blob):
        return (
            f"{opener} You're probably running into the same thing most education brands hit: "
            "ad and webinar CPLs keep climbing, while organic short-form takes too much founder time to produce at volume."
        )
    if _AUD_ECOM_DESC_RE.search(blob) or re.search(
        r"(?:\be-?com(?:merce)?\b|\bd2c\b|\bdtc\b|shopify|tiktok[\s_-]?shop|d2c_whatsapp|physical\s+product\w*)",
        blob,
    ):
        return _d2c_pain(opener)
    if re.search(r"(?:медиа|\bmedia\b|podcast|newsletter|youtube|community|conference|event|hackathon|show\b)", blob):
        return (
            f"{opener} You're probably running into the same thing most media brands hit: "
            "you already have strong long-form content, but turning it into daily short-form reach across multiple pages takes a full editing crew."
        )
    if re.search(r"(?:инфраструктур|\bdev\b|developer|open-?source|\bsdk\b|\bapi\b|\bcli\b|self-?hosted|postgres|docker|kubernetes|github)", blob):
        return (
            f"{opener} You're probably running into the same thing most dev-tool teams hit: "
            "launch posts on HN or Product Hunt give a short two-day spike, and after that organic discovery flattens out."
        )
    return (
        f"{opener} You're probably running into the same thing most AI and SaaS teams hit: "
        "launch spikes fade fast, paid CAC creeps up, and posting from a single brand page rarely compounds into steady user signups."
    )


_RU_BODY = (
    "Мы запустили SoftUGC: это органическая дистрибуция через короткие AI-ролики "
    "и собственную сетку аккаунтов. 183.5M просмотров за 90 дней без съёмок, "
    "трафик выходит в 13-40 раз дешевле обычных клипперов."
)
_RU_PAIN = (
    "Стабильно доставать целевую аудиторию становится дорого, когда продакшн "
    "и дистрибуция коротких роликов завязаны на ручную работу."
)
_RU_OFFER = (
    "Стартуем с 2-месячного пакета Start за $2,000 (ориентир 500K-2M+ органических просмотров, без съёмок), "
    "дальше переходим на Scale с фиксом и долей от продаж. "
    "Показать 2-3 примера роликов из вашей ниши и живые цифры дашборда?"
)


def _product(product: str, russian: bool) -> str:
    clean = (product or "").strip()
    if clean:
        return clean
    return "твой продукт" if russian else "your product"


def dm_allowed(user) -> bool:
    """True only for a Telegram user. Channels and groups are not DMs."""
    return type(user).__name__ == "User"


_TG_HANDLE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{2,31}$")


def normalize_tg_handle(raw: Any, *, strict: bool = False) -> str:
    """Normalize a Telegram @handle or t.me/<handle> link; raise ValueError on bad chars when strict=True."""
    if raw is None:
        return ""
    if isinstance(raw, (bool, dict, list)):
        if strict:
            raise ValueError("b2b.reverse_bridge_tg_handle должен быть строкой")
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    if re.match(r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/", text, flags=re.I):
        text = re.sub(r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/", "", text, flags=re.I)
        text = text.split("?", 1)[0].split("#", 1)[0].strip().strip("/")
    text = text.lstrip("@").strip()
    if not text:
        return ""
    if not _TG_HANDLE_RE.fullmatch(text):
        if strict:
            raise ValueError(
                "b2b.reverse_bridge_tg_handle должен содержать корректный Telegram-username (3-32 символа: латиница, цифры, _)"
            )
        return ""
    return text


_DASH_REPL_RE = re.compile(r"\s*(?:—|--+)\s*|\s+–\s+")


def humanize_outreach_copy(text: str) -> str:
    """Humanizer pass: eliminate all em-dashes, en-dashes, and double hyphens while preserving natural punctuation."""
    s = str(text or "").replace("\u2028", "\n").replace("\r\n", "\n")
    s = _DASH_REPL_RE.sub(", ", s)
    s = re.sub(r"[ \t]+([,.;?!])", r"\1", s)
    s = re.sub(r"([,;:])\s*,+", r"\1", s)
    s = re.sub(r"([.!?])\s*,", r"\1", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return "\n".join(line.strip() for line in s.split("\n")).strip()


def sanitize_copy_text(text: str) -> str:
    """Normalize line endings, humanize punctuation (zero em/en/double dashes), and scrub legacy brand."""
    s = _LEGACY_BRAND_RE.sub("SoftUGC", str(text or ""))
    return humanize_outreach_copy(s)


def normalize_provider(provider: str | None = None) -> Literal["telegram", "whatsapp"]:
    """Normalize messaging provider to 'telegram' or 'whatsapp'."""
    raw = (provider or "telegram").strip().lower()
    if raw in ("", "telegram", "tg"):
        return "telegram"
    if raw in ("whatsapp", "wa"):
        return "whatsapp"
    raise ValueError(f"Unsupported provider {provider!r}; expected 'telegram' or 'whatsapp'")


def parse_pool_usd_value(raw_pool: int | float | str | None) -> int | None:
    """Parse integer USD pool size from numeric or formatted currency strings."""
    if raw_pool is None or isinstance(raw_pool, bool):
        return None
    if isinstance(raw_pool, (int, float)):
        val = int(raw_pool)
        return val if val >= 0 else None
    text = str(raw_pool).strip().replace(",", "").replace(" ", "")
    if not text:
        return None
    m = re.search(r"\$?\s*(\d+(?:\.\d+)?)\s*([kKmM])?", text)
    if not m:
        return None
    num = float(m.group(1))
    suffix = (m.group(2) or "").lower()
    if suffix == "k":
        num *= 1000
    elif suffix == "m":
        num *= 1_000_000
    return int(num)


def whop_content_rewards_hook(brand: str = "", pool_usd: int | float | str | None = None) -> str:
    """Build personalized Paragraph 2 hook for Whop Content Rewards campaigns with pool_usd >= 5000."""
    pool_int = parse_pool_usd_value(pool_usd)
    if pool_int is None or pool_int < 5000:
        return ""
    pool_str = f"${pool_int:,}"
    clean_b = brand.strip().rstrip(".!?") if brand else ""
    subject = f"{clean_b}'s {pool_str} Content Rewards campaign" if clean_b else f"your {pool_str} Content Rewards campaign"
    return (
        f"Saw {subject}. We can run your next cycle or a parallel test through our own owned account network "
        "at a fraction of standard clipper CPM without junk clips."
    )


def render_whale_offer(brand: str = "") -> str:
    """Render Whale mass-production offer & demo-reel CTA without revshare or CPA."""
    target = (brand or "").strip().rstrip(".!?") or "your brand"
    return f"{WHALE_PITCH_TEXT} {WHALE_CTA_TEMPLATE.format(brand=target)}"


def render_whale_whatsapp_step3(brand: str = "") -> str:
    """Render clean WhatsApp Step 3 text follow-up without any meme caption or image."""
    target = (brand or "").strip().rstrip(".!?") or "your brand"
    return WHALE_WHATSAPP_STEP3_TEXT.format(brand=target)


def resolve_copy_profile(
    copy_profile: str | None = None,
    *,
    segment: str | None = None,
    language: str | None = None,
    source: str | None = None,
    default_profile: str = "b2b_legacy",
) -> str:
    """Resolve canonical copy_profile from explicit profile, segment, and language."""
    del source
    cp = (copy_profile or "").strip().lower()
    seg = (segment or "").strip().lower()
    lang_raw = (language or "").strip().lower()
    lang = "ar" if (lang_raw in ("ar", "ara", "arabic") or lang_raw.startswith(("ar-", "ar_"))) else lang_raw

    aliases = {
        "softugc_v3": "softugc_v3",
        "softugc_v3_en": "softugc_v3",
        "softugc_v3_ru": "softugc_v3_ru",
        "v3": "softugc_v3",
        "v3_ru": "softugc_v3_ru",
        "whale": "whale_mass",
        "whales": "whale_mass",
        "whale_mass": "whale_mass",
        "whale_mass_ru": "whale_mass_ru",
        "whales_ru": "whale_mass_ru",
        "whale_ru": "whale_mass_ru",
        "whale_egobreak": "whale_egobreak",
        "egobreak": "whale_egobreak",
        "dre_ghost": "whale_egobreak",
        "whale_b": "whale_egobreak",
        "variant_b": "whale_egobreak",
        "agency_whitelabel_ru": "agency_whitelabel_ru",
        "agency_ru": "agency_whitelabel_ru",
        "agency_whitelabel_en": "agency_whitelabel_en",
        "agency_en": "agency_whitelabel_en",
        "vacancy_ru": "vacancy_ru",
        "client_reels_ru": "vacancy_ru",
        "vacancy_en": "vacancy_en",
        "client_reels_en": "vacancy_en",
        "ru_expert": "ru_expert",
        "ru_experts": "ru_expert",
        "social_manual_bridge": "social_manual_bridge",
        "social_manual": "social_manual_bridge",
        "manual_social": "social_manual_bridge",
        "ofm": "ofm",
        "b2b_legacy": "b2b_legacy",
        "legacy": "b2b_legacy",
        "revshare": "b2b_legacy",
        "gcc_mena_ar": "gcc_mena_ar",
        "gcc_mena_en": "gcc_mena_en",
    }
    if cp in aliases:
        return aliases[cp]
    if cp == "agency_whitelabel":
        return "agency_whitelabel_ru" if lang == "ru" else "agency_whitelabel_en"
    if cp == "gcc_mena":
        return "gcc_mena_ar" if lang == "ar" else "gcc_mena_en"
    if cp in ("vacancy", "client_reels", "vacancy_assisted"):
        return "vacancy_ru" if lang == "ru" else "vacancy_en"
    if cp not in ("", "default", "auto"):
        raise ValueError(f"Unknown copy_profile: {copy_profile!r}")

    if seg in ("whale", "whales"):
        return "whale_mass_ru" if lang == "ru" else "whale_mass"
    if seg == "agency":
        return "agency_whitelabel_ru" if lang == "ru" else "agency_whitelabel_en"
    if seg in ("ru_expert", "ru_experts"):
        return "ru_expert"
    if seg in ("social_manual", "manual_social", "social_manual_bridge"):
        return "social_manual_bridge"
    if seg in ("vacancy", "client_reels", "vacancy_assisted"):
        return "vacancy_ru" if lang == "ru" else "vacancy_en"
    if seg == "ofm":
        return "ofm"
    if seg == "gcc_mena":
        return "gcc_mena_ar" if lang == "ar" else "gcc_mena_en"
    if lang == "ar":
        return "gcc_mena_ar"
    if lang == "ru":
        return "whale_mass_ru"
    return default_profile


def _infer_lead_lang_hint(lead: Mapping[str, Any] | None) -> Literal["ru", "en", "ar"]:
    if not lead:
        return "en"
    for key in ("language", "language_hint"):
        explicit = str(lead.get(key) or "").strip().lower()
        if explicit in ("ru", "en", "ar"):
            return explicit  # type: ignore[return-value]
        if explicit in ("ara", "arabic") or explicit.startswith(("ar-", "ar_")):
            return "ar"
    src = str(lead.get("source") or lead.get("lead_source") or "").strip().lower()
    if src in {"hh_ru", "profi_ru", "kwork", "ru_experts", "tg_jobs_ru", "vacancies_ru", "tg_jobs"}:
        return "ru"
    site = str(lead.get("website") or lead.get("project_url") or lead.get("site") or lead.get("url") or "").lower()
    if re.search(r"\.(?:ru|su|рф|by|kz)(?:/|$|:)", site):
        return "ru"
    probe = " ".join(
        str(lead.get(k) or "")
        for k in ("name", "company", "project", "title", "role", "their_angle", "what_they_do", "note", "bio")
    )
    if _CYRILLIC_RE.search(probe):
        return "ru"
    if _ARABIC_RE.search(probe):
        return "ar"
    return "en"


def resolve_profile_language(
    copy_profile: str,
    language: str | None = None,
    *,
    lead: Mapping[str, Any] | None = None,
    russian: bool = False,
) -> Literal["en", "ru", "ar"]:
    """Resolve and strictly enforce copy language compatibility with copy_profile."""
    meta = PROFILE_METADATA.get(copy_profile)
    if meta is None:
        raise ValueError(f"Unknown copy_profile: {copy_profile!r}")
    fixed_lang: str | None = meta["language"]
    raw_lang = (language or "").strip().lower()
    if raw_lang in ("ara", "arabic") or raw_lang.startswith(("ar-", "ar_")):
        raw_lang = "ar"
    if raw_lang:
        if raw_lang not in ("en", "ru", "ar"):
            raise ValueError(f"Unsupported language {language!r}; expected 'en', 'ru', or 'ar'")
        if fixed_lang is not None and raw_lang != fixed_lang:
            raise ValueError(
                f"Language mismatch: copy_profile={copy_profile!r} requires language={fixed_lang!r}, got {raw_lang!r}"
            )
        return raw_lang  # type: ignore[return-value]
    if russian:
        if fixed_lang in ("en", "ar"):
            raise ValueError(
                f"Language mismatch: copy_profile={copy_profile!r} requires language={fixed_lang!r}, got russian=True"
            )
        return "ru"
    if fixed_lang in ("en", "ru", "ar"):
        return fixed_lang  # type: ignore[return-value]
    if copy_profile == "social_manual_bridge":
        return _infer_lead_lang_hint(lead)
    return "en"


def check_copy_language(text: str, expected_language: Literal["en", "ru", "ar"]) -> tuple[bool, str]:
    """Verify generated or customized outreach copy matches expected_language ('en', 'ru', or 'ar')."""
    s = str(text or "").strip()
    if not s:
        return True, ""
    if expected_language == "en":
        if _CYRILLIC_RE.search(s):
            return False, "Russian Cyrillic text is not allowed in an English ('en') campaign"
        stripped = _URL_STRIP_RE.sub(" ", s)
        if not re.search(r"[A-Za-z]", stripped):
            return False, "English copy must contain Latin text"
        return True, ""
    if expected_language == "ru":
        cleaned = _URL_STRIP_RE.sub(" ", s)
        cleaned = _NEUTRAL_TECH_TOKENS_RE.sub(" ", cleaned)
        cyr_cnt = len(re.findall(r"[А-Яа-яЁё]", cleaned))
        lat_cnt = len(re.findall(r"[A-Za-z]", cleaned))
        if cyr_cnt < 4 or cyr_cnt < lat_cnt:
            return False, "English/non-Cyrillic text is not allowed in a Russian ('ru') campaign"
        return True, ""
    if expected_language == "ar":
        if _CYRILLIC_RE.search(s):
            return False, "Russian Cyrillic text is not allowed in an Arabic ('ar') campaign"
        cleaned = _URL_STRIP_RE.sub(" ", s)
        cleaned = _METRIC_STRIP_RE.sub(" ", cleaned)
        cleaned = _NEUTRAL_TECH_TOKENS_RE.sub(" ", cleaned)
        ar_cnt = len(_ARABIC_RE.findall(cleaned))
        lat_cnt = len(re.findall(r"[A-Za-z]", cleaned))
        if ar_cnt < 4 or (ar_cnt + lat_cnt > 0 and (ar_cnt / (ar_cnt + lat_cnt)) < 0.35):
            return False, "Non-Arabic text is not allowed in an Arabic ('ar') campaign"
        return True, ""
    return False, f"Unsupported expected_language: {expected_language!r}"


def step3_image_for_profile(
    copy_profile: str,
    *,
    provider: str = "telegram",
    custom_step_templates: dict[str, Any] | str | None = None,
) -> str | None:
    """Return Step 3 image URL for profile+provider; NEVER attaches meme on WhatsApp."""
    prov = normalize_provider(provider)
    if prov == "whatsapp":
        return None
    meta = PROFILE_METADATA.get(copy_profile)
    if not meta or not meta.get("allows_step3_image"):
        return None
    parsed = _parse_custom_step_templates(custom_step_templates)
    if "step3_image_url" in parsed or "image_url" in parsed:
        raw_img = parsed.get("step3_image_url") if "step3_image_url" in parsed else parsed.get("image_url")
        cleaned = str(raw_img or "").strip()
        return cleaned or None
    return VLAD_STEP3_IMAGE_URL


def _parse_custom_step_templates(raw: dict[str, Any] | str | None) -> dict[str, Any]:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, str):
        loaded = json.loads(raw)
        if not isinstance(loaded, dict):
            raise ValueError("custom_step_templates_json must decode to a JSON object")
        return dict(loaded)
    if isinstance(raw, Mapping):
        return dict(raw)
    raise ValueError(f"Unsupported custom_step_templates type: {type(raw).__name__}")


def _safe_format_template(template: str, ctx: Mapping[str, Any]) -> str:
    """Replace known {token} placeholders without raising KeyError on unknown braces."""
    def _sub(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in ctx:
            return str(ctx[key])
        low = key.lower()
        if low in ctx:
            return str(ctx[low])
        return match.group(0)

    return re.sub(r"\{([A-Za-z0-9_]+)\}", _sub, str(template or ""))


def _extract_step_override(
    custom: Mapping[str, Any],
    step_order: int,
) -> tuple[str | None, int | None, str | None]:
    """Return (template_text_or_None, delay_hours_or_None, image_url_or_None) from custom_step_templates."""
    key_map = {
        1: ("step1", "step1_text", "step1_template", "first_touch", "1"),
        2: ("step2", "step2_text", "step2_template", "followup_1", "2"),
        3: ("step3", "step3_text", "step3_template", "followup_2", "3"),
    }
    text_override: str | None = None
    delay_override: int | None = None
    image_override: str | None = None

    for k in key_map.get(step_order, ()):
        if k in custom and custom[k] is not None:
            val = custom[k]
            if isinstance(val, Mapping):
                if "template_text" in val or "text" in val:
                    text_override = str(val.get("template_text") if "template_text" in val else val.get("text") or "")
                if val.get("delay_hours") is not None:
                    delay_override = max(0, int(val["delay_hours"]))
                if "image_url" in val:
                    image_override = str(val.get("image_url") or "").strip() or None
            else:
                text_override = str(val)
            break

    delay_key = f"step{step_order}_delay_hours"
    if delay_override is None and custom.get(delay_key) is not None:
        delay_override = max(0, int(custom[delay_key]))

    steps_block = custom.get("steps")
    if isinstance(steps_block, Mapping):
        entry = steps_block.get(str(step_order)) or steps_block.get(step_order)
        if isinstance(entry, Mapping):
            if text_override is None and ("template_text" in entry or "text" in entry):
                text_override = str(entry.get("template_text") if "template_text" in entry else entry.get("text") or "")
            if delay_override is None and entry.get("delay_hours") is not None:
                delay_override = max(0, int(entry["delay_hours"]))
            if image_override is None and "image_url" in entry:
                image_override = str(entry.get("image_url") or "").strip() or None
        elif isinstance(entry, str) and text_override is None:
            text_override = entry
    elif isinstance(steps_block, list):
        for idx, item in enumerate(steps_block, start=1):
            if not isinstance(item, Mapping):
                continue
            item_order = int(item.get("step_order") or idx)
            if item_order == step_order:
                if text_override is None and ("template_text" in item or "text" in item):
                    text_override = str(item.get("template_text") if "template_text" in item else item.get("text") or "")
                if delay_override is None and item.get("delay_hours") is not None:
                    delay_override = max(0, int(item["delay_hours"]))
                if image_override is None and "image_url" in item:
                    image_override = str(item.get("image_url") or "").strip() or None
                break

    return text_override, delay_override, image_override


def _resolve_showcase_url(
    showcase_url: str = "",
    custom: Mapping[str, Any] | None = None,
    lead: Mapping[str, Any] | None = None,
) -> str:
    for cand in (
        showcase_url,
        (custom or {}).get("showcase_url") if custom else "",
        (lead or {}).get("showcase_url") if lead else "",
        DEFAULT_VACANCY_SHOWCASE_URL,
    ):
        val = str(cand or "").strip()
        if val:
            return val
    return DEFAULT_VACANCY_SHOWCASE_URL


def _build_whale_mass_steps(
    *,
    brand: str,
    niche: str,
    category: str,
    site: str,
    source: str,
    pool_usd: int | float | str | None,
    audience: str,
    provider: Literal["telegram", "whatsapp"],
) -> tuple[str, str, str]:
    whop_hook = ""
    if (source or "").strip().lower() == "whop_content_rewards":
        whop_hook = whop_content_rewards_hook(brand=brand, pool_usd=pool_usd)
    pain_para = whop_hook or _infer_subniche_pain(
        brand=brand,
        category=category,
        their_angle=niche,
        source=source,
    )
    step1 = f"Hey,\n\n{pain_para}\n\n{render_whale_offer(brand)}"
    step2 = VLAD_STEP2_TEMPLATE.format(audience=audience)
    step3 = render_whale_whatsapp_step3(brand) if provider == "whatsapp" else VLAD_STEP3_TEXT
    return step1, step2, step3


def _build_whale_mass_ru_steps(
    *,
    first_name: str,
    brand: str,
    niche: str,
    group_title: str = "",
) -> tuple[str, str, str]:
    clean_brand = (brand or "").strip() or "ваш проект"
    clean_group = (group_title or "").strip().lstrip("@")
    hello = f"Привет, {first_name}!" if first_name else "Привет!"
    if clean_group:
        intro = f"Мы с тобой в одном чате ({clean_group}), посмотрел профиль и {clean_brand}."
    elif niche.strip():
        intro = f"Увидел {clean_brand} и почитал, чем вы занимаетесь."
    else:
        intro = f"Увидел твой проект {clean_brand}."
    step1 = sanitize_copy_text(
        f"{hello}\n\n"
        f"{intro} Сейчас ручной продакшн и закупка креаторов съедают бюджет, а ролики быстро выгорают.\n\n"
        "Мы в SoftUGC закрываем поток коротких видео под ключ на собственной сетке аккаунтов: "
        "реалистичные AI UGC ролики без съёмок, в 13-40 раз дешевле классических клипперов и фрилансеров. "
        "На кейсах уже дали 183.5M просмотров за 90 дней и до 1 500+ публикаций в месяц.\n\n"
        f"Скинуть 3 демо-примера роликов, как это может работать для {clean_brand}?"
    )
    step2 = sanitize_copy_text(
        "Поднимаю сообщение, чтобы не затерялось в чатах. Можем за пару дней собрать пилотную связку AI UGC + ферму "
        f"под трафик {clean_brand} с фокусом на созвон и тест. Показать 3 свежих кейса?"
    )
    step3 = sanitize_copy_text(
        f"Если тема с органическим трафиком и сеткой аккаунтов для {clean_brand} сейчас не в фокусе, не буду отвлекать. Хорошего дня!"
    )
    return step1, step2, step3


def _build_agency_whitelabel_steps(
    *,
    lang: Literal["en", "ru"],
    first_name: str,
    brand: str,
    group_title: str = "",
) -> tuple[str, str, str]:
    clean_group = (group_title or "").strip().lstrip("@")
    if lang == "ru":
        clean_brand = (brand or "").strip() or "вашего агентства"
        hello = f"Привет, {first_name}!" if first_name else "Привет!"
        intro = (
            f"Мы с тобой в одном чате ({clean_group}), посмотрел ваши кейсы в {clean_brand}."
            if clean_group
            else f"Увидел ваш подход и проекты в {clean_brand}."
        )
        step1 = sanitize_copy_text(
            f"{hello}\n\n"
            f"{intro} У многих агентств сейчас затык с тем, чтобы давать клиентам стабильный дешёвый видео-охват без раздувания штата монтажёров.\n\n"
            "Мы в SoftUGC делаем white-label продакшн AI UGC-роликов + даём готовую сетку аккаунтов под ваших клиентов "
            "(опт / ретейнер под ключ, 183.5M просмотров за 90 дней, в 10-40x выгоднее ручных креаторов).\n\n"
            "Интересно посмотреть, как встроить это в линейку ваших услуг как доп-маржу? Могу скинуть примеры и формат под агентства."
        )
        step2 = sanitize_copy_text(
            "Поднимаю прошлое сообщение. Для агентств у нас есть закрытый оптовый тариф на ферму + поток AI-роликов под клиентские ниши. "
            "Прислать 3 примера под ваших клиентов?"
        )
        step3 = sanitize_copy_text(
            "Если white-label AI UGC под клиентские проекты сейчас не актуален, закрываю диалог. На связи!"
        )
        return step1, step2, step3

    clean_brand = (brand or "").strip() or "your agency"
    hello = f"Hey {first_name}," if first_name else "Hey,"
    intro = (
        f"We're in the same group ({clean_group}) and I checked out {clean_brand}."
        if clean_group
        else f"Came across {clean_brand} and the brands you scale."
    )
    step1 = sanitize_copy_text(
        f"{hello}\n\n"
        f"{intro} Most agencies hit a margin ceiling when scaling short-form because hiring clippers and warming accounts is slow.\n\n"
        "We run SoftUGC and partner with agencies on a white-label basis: AI UGC production + an owned account network "
        "for your clients at wholesale retainer pricing (183.5M views in 90 days, zero shoots).\n\n"
        f"Want to see 3 sample reels and how our white-label setup could plug into {clean_brand}?"
    )
    step2 = sanitize_copy_text(
        f"Following up briefly. Happy to share wholesale volume numbers and 3 demo reels tailored for {clean_brand}'s clients if helpful."
    )
    step3 = sanitize_copy_text("If white-label short-form supply isn't a priority this month, I'll leave it here.")
    return step1, step2, step3


def _extract_lead_extra(lead: Mapping[str, Any] | None) -> dict[str, Any]:
    if not lead:
        return {}
    extra = lead.get("extra")
    if isinstance(extra, Mapping):
        return dict(extra)
    raw_json = lead.get("extra_json")
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def _extract_creative_fatigue_days(
    lead: Mapping[str, Any] | None,
    extra: Mapping[str, Any] | None = None,
) -> int | None:
    for container in (lead or {}, extra or {}):
        raw = container.get("creative_fatigue_days")
        if raw is None or isinstance(raw, bool):
            continue
        try:
            val = int(float(raw))
            if val >= 0:
                return val
        except (TypeError, ValueError):
            continue
    return None


def _extract_pain_signal_snippet(
    lead: Mapping[str, Any] | None,
    extra: Mapping[str, Any] | None = None,
) -> str:
    for container in (lead or {}, extra or {}):
        raw = str(container.get("pain_signal_snippet") or "").strip()
        if not raw:
            continue
        cleaned = _LEGACY_BRAND_RE.sub("short-form AI", raw)
        cleaned = re.sub(r"\s+", " ", cleaned).strip().strip('"\'“”‘’')
        if not cleaned or _CYRILLIC_RE.search(cleaned) or has_needy_language(cleaned):
            continue
        if len(cleaned) > 120:
            cleaned = cleaned[:117].rsplit(" ", 1)[0].rstrip(" ,;:-") + "..."
        return cleaned.rstrip(".!?")
    return ""


def _infer_egobreak_gap_and_bottleneck(
    *,
    brand: str,
    category: str = "",
    their_angle: str = "",
    source: str = "",
) -> tuple[str, str]:
    """Return (observable_gap_sentence, peer_bottleneck_phrase) for Variant B Step 1 without pitching."""
    src = (source or "").strip().lower()
    blob = f"{(category or '').strip().lower()} {(their_angle or '').lower()}"
    target = brand.strip().rstrip(".!?") if brand else "your brand"

    if (
        src in ("app_stores", "app_store", "mobile_ua", "ios_app", "android_app", "play_store")
        or src.startswith(("app_store", "mobile_ua"))
        or re.search(r"\b(?:mobile\s+ua|mobile\s+app|ios|android|app\s+store|subscription\s+app|revenuecat|applovin)\b", blob)
    ):
        return (
            f"Looked at {target}'s organic short-form output alongside how fast mobile UA creatives burn out.",
            "shipping enough fresh hooks weekly to outpace creative fatigue is the real bottleneck",
        )
    if (
        src in ("d2c", "tiktok_shop", "d2c_whatsapp", "ecom", "e-com", "shopify")
        or src.startswith(("d2c", "tiktok_shop"))
        or re.search(r"\b(?:d2c|dtc|e-?com(?:merce)?|shopify|tiktok\s*shop|skincare|beauty|supplement|physical\s+product)\b", blob)
    ):
        return (
            f"Looked at {target}'s Reels and TikTok cadence, and daily volume looks light compared to what consumer brands need to compound right now.",
            "waiting weeks on product seeding and creator shoots bottlenecks daily short-form volume",
        )
    if (
        src in ("dexscreener_boosts", "rootdata_funded", "tma_apps", "tg_catalog_discovery", "tg_ad_spy")
        or src.startswith(("tma_", "dexscreener", "rootdata"))
        or re.search(r"\b(?:crypto|web3|defi|dex|token|wallet|protocol|ton|tma|mini\s*app|on-?chain)\b", blob)
    ):
        return (
            f"Looked at {target}'s footprint outside X and Telegram. Short-form video discovery looks pretty light right now.",
            "breaking out of the same crypto-native crowd without leaning on one-day KOL spikes is the hard part",
        )
    if re.search(r"\b(?:prop\s*trad|prop\s*firm|funded\s+trader|fintech|igaming|broker|trading|payment|neobank)\b", blob):
        return (
            f"Looked at {target}'s organic short-form channels. Output looks thin relative to how tight paid acquisition has gotten in the category.",
            "keeping consistent organic acquisition flowing without relying on fragile ad accounts is where growth stalls",
        )
    if re.search(r"\b(?:gcc|mena|dubai|uae|riyadh|ksa|saudi|qatar|kuwait)\b", blob):
        return (
            f"Looked at {target}'s short-form video presence across TikTok and Snapchat, and cadence looks lighter than the brand's actual footprint.",
            "maintaining daily short-form output without slow studio production is the main drag",
        )
    return (
        f"Looked at {target}'s organic short-form presence. Output looks pretty thin compared to the product itself.",
        "producing enough daily short-form volume to actually compound organic acquisition is where teams stall",
    )


def _build_voice_script_hint(
    *,
    brand: str,
    first_name: str,
    audience: str,
) -> str:
    """Build operator voice-note script cue referencing SoftUGC competitor-scale proof."""
    target = brand.strip().rstrip(".!?") if brand else "your brand"
    greeting = f"Hey {first_name}," if first_name else "Hey,"
    return sanitize_copy_text(
        f'20-sec voice note: "{greeting} quick context on my last note for {target}. '
        "We run SoftUGC, an owned AI short-form account network built for competitor-scale reach "
        "(183.5M views in 90 days and 1,500+ reels/mo with zero shoots) to pull qualified "
        f"{audience} organically at a fraction of clipper CPM. "
        f'Happy to share 3 custom demo reels for {target} if you want to see how the mechanism works."'
    )


def _build_whale_egobreak_steps(
    lead: Mapping[str, Any],
    *,
    brand: str,
    first_name: str,
    niche: str,
    category: str,
    source: str,
    audience: str,
    provider: Literal["telegram", "whatsapp"],
) -> tuple[str, str, str, str]:
    """Build @Dre_Ghost_ Variant B (Zero-Pitch Ego Break + Text AI-Character Fleet FUP + Anti-Needy Takeaway)."""
    extra = _extract_lead_extra(lead)
    fatigue_days = _extract_creative_fatigue_days(lead, extra)
    pain_snippet = _extract_pain_signal_snippet(lead, extra)
    target = brand.strip().rstrip(".!?") if brand else "your brand"
    greeting = f"Hey {first_name}," if first_name else "Hey,"

    gap_sentence, vertical_bottleneck = _infer_egobreak_gap_and_bottleneck(
        brand=brand,
        category=category,
        their_angle=niche,
        source=source,
    )

    if fatigue_days is not None and fatigue_days >= 21:
        observation = f"Noticed {target} has been running the same video ad creative for {fatigue_days} days."
        bottleneck = "creative refresh speed caps paid social before budget does"
    elif pain_snippet:
        observation = f'Saw your recent post mentioning "{pain_snippet}".'
        bottleneck = vertical_bottleneck
    else:
        observation = gap_sentence
        bottleneck = vertical_bottleneck

    step1 = (
        f"{greeting}\n\n"
        f"{observation} Most founders at your scale tell me {bottleneck}. "
        "Is that where you're hitting it, or something else?"
    )

    voice_script_hint = ""
    if provider == "whatsapp":
        step2 = (
            f"Quick context on {target}: we run SoftUGC, full-scale AI short-form production "
            "on our owned account network with zero shoots. Happy to send 3 demo reels if relevant."
        )
    else:
        step2 = (
            f"Quick context on {target}: we run SoftUGC, full-scale AI short-form production "
            "on our owned account network (183.5M views in 90 days, zero shoots). Happy to send 3 demo reels if relevant."
        )
    step3 = EGOBREAK_STEP3_TEXT
    return step1, step2, step3, voice_script_hint


def build_egobreak_whale_sequence(
    lead: Mapping[str, Any],
    *,
    provider: str | None = None,
    custom_step_templates: dict[str, Any] | str | None = None,
) -> OutreachSequence:
    """Build @Dre_Ghost_ Variant B Tier-1 Whale sequence (Zero-Pitch Ego Break, Text Fleet FUP, Anti-Needy Takeaway)."""
    return build_outreach_sequence(
        lead,
        copy_profile="whale_egobreak",
        language="en",
        provider=provider,
        custom_step_templates=custom_step_templates,
        use_llm=False,
    )


def _build_vacancy_ru_steps(
    *,
    brand: str,
    role: str,
    showcase_url: str,
) -> tuple[str, str, str]:
    clean_role = role.strip()
    if clean_role:
        opener = f"Добрый день! По задаче: {clean_role}."
        role_ctx = f" ({clean_role})"
        role_close = f" по «{clean_role}»"
    elif brand:
        opener = f"Добрый день! Увидел запрос по контенту для {brand}."
        role_ctx = f" для {brand}"
        role_close = f" для {brand}"
    else:
        opener = "Добрый день! По вашей задаче по коротким роликам."
        role_ctx = ""
        role_close = ""

    step1 = (
        f"{opener}\n\n"
        "Мы строим не разовые ролики, а систему лидгена (короткие AI-ролики + воронка под трафик и заявки) "
        "без живых съёмок.\n\n"
        "Релевантные кейсы: faceless-канал на 183,5 млн просмотров за 90 дней (94,8% холодный охват) "
        f"и потоковый выпуск до 90 роликов в месяц на проект. Витрина и кейсы: {showcase_url}\n\n"
        "Можем начать с небольшого тестового запуска, чтобы вы проверили формат на своих метриках. "
        "Какой объём роликов в месяц и какая площадка сейчас в приоритете?"
    )
    step2 = (
        f"Добрый день! Возвращаюсь по задаче{role_ctx}. "
        "Можем проверить формат на тестовой серии роликов ($80-100 за стартовый тест-пак, "
        "либо сначала соберём тестовый фрагмент 10-15 сек под ваш стиль), чтобы вы оценили удержание и качество до основного запуска. "
        "Если актуально, скиньте 1-2 референса или короткое ТЗ."
    )
    step3 = (
        f"Подскажите, задача{role_close} ещё открыта или уже закрыли поиск? "
        "Если актуально, можем созвониться на 10 минут и наметить тест."
    )
    return step1, step2, step3


def _build_vacancy_en_steps(
    *,
    brand: str,
    role: str,
    showcase_url: str,
) -> tuple[str, str, str]:
    ctx = role.strip() or brand.strip()
    opener = f"Hi,\n\nSaw {ctx}." if ctx else "Hi,\n\nSaw you're hiring for short-form video."
    ctx_suffix = f" for {ctx}" if ctx else ""

    step1 = (
        f"{opener} Instead of relying on one freelancer, we build a complete short-form leadgen system "
        "(AI UGC reels + conversion funnel) that ships daily volume with zero shoots.\n\n"
        "Relevant proof: 183.5M views in 90 days (94.8% non-follower reach) and up to 90 reels/mo per project. "
        f"Showcase & case studies: {showcase_url}\n\n"
        "We can start with a small test run so you see real metrics before scaling. "
        "What monthly reel volume and platform are you prioritizing?"
    )
    step2 = (
        f"Following up on my note{ctx_suffix}. We can spin up a starter test series "
        "($80-100 test batch, or a quick 10-15s custom sample cut first) tailored to your brand "
        "so you can benchmark hooks and retention before committing to volume. Send 1-2 references if you'd like to test it."
    )
    step3 = (
        f"Quick check-in{ctx_suffix}: is this role still open, or did you already lock someone in? "
        "Happy to hop on a 10-minute call if you want to test it."
    )
    return step1, step2, step3


def _build_ru_expert_steps(
    *,
    first_name_ru: str,
    brand: str,
    niche: str,
) -> tuple[str, str]:
    hello = f"Привет, {first_name_ru}!" if first_name_ru else "Привет!"
    target = brand.strip()
    if target:
        saw = f"увидел {target}"
    elif niche.strip():
        saw = "наткнулся на твой канал и контент"
    else:
        saw = "увидел твой блог и подачу"

    step1 = (
        f"{hello}\n\n"
        f"Это Тим (Tim RbM), {saw}. Видно сильную экспертизу и живую аудиторию, но у большинства экспертов "
        "контент живёт отдельно и не собирается в предсказуемую систему монетизации.\n\n"
        "Мы помогаем экспертам выстраивать продюсирование и контент-воронку под ключ: от упаковки и коротких "
        "роликов до прогрева и продаж без выгорания на рутине. Если откликается, можем созвониться на 15 минут "
        "и разобрать точки роста именно под твою аудиторию. Удобно на этой неделе?"
    )
    step2 = (
        "Привет ещё раз! Поднимаю сообщение, вдруг потерялось в потоке чатов. "
        "Могу за 15 минут подсказать пару рабочих связок по воронке и монетизации контента под твою нишу, "
        "без обязательств, просто предметно обменяться идеями. Актуально на этой неделе?"
    )
    return step1, step2


def _build_social_manual_bridge_step1(
    *,
    language: Literal["en", "ru", "ar"],
    first_name: str,
    brand: str,
) -> str:
    if language == "ru":
        greeting = f"Привет, {first_name}!" if first_name else "Привет!"
        target = brand or "ваш проект"
        return (
            f"{greeting} Сделали короткий 15-сек пример ролика под {target}, "
            "куда удобнее скинуть, в WhatsApp или Telegram?"
        )
    if language == "ar":
        greeting = f"أهلاً {first_name}،" if first_name else "أهلاً،"
        target = brand or "علامتكم"
        return (
            f"{greeting} جهزنا نموذج فيديو تجريبي قصير (15 ثانية) لـ {target}، "
            "هل يناسبكم إرساله عبر WhatsApp أم Telegram؟"
        )
    greeting = f"Hey {first_name}" if first_name else "Hey"
    target = brand or "your brand"
    return (
        f"{greeting}, put together a quick 15-sec custom sample reel for {target}, "
        "is WhatsApp or Telegram better to send it over?"
    )


_GCC_FIX_RETAINER_RE = re.compile(
    r"(?:clinic|dental|derma|aesthetic|medical|health|telehealth|lab|skincare|"
    r"cosmetic|perfume|oud|fragrance|supplement|d2c|e-?com|shopify|salla|zid|"
    r"عياد|طب|تجميل|بشرة|عطور|عود|متجر)",
    re.I,
)
_GCC_GROWTH_TONE_RE = re.compile(
    r"(?:crypto|web3|defi|prop|trading|exchange|infobiz|course|coaching|forex|كريبتو|تداول)",
    re.I,
)
_AR_NON_PERSON_FIRST_RE = re.compile(
    r"^(?:عيادة|مركز|مجمع|شركة|متجر|تطبيق|مؤسسة|أكاديمية|مستشفى|مختبر|براند|منصة)$"
)


def _extract_personal_first_name_ar(raw_name: str, raw_company: str = "") -> str:
    """Extract a clean personal first name (Arabic or Latin) for Arabic DMs, or ''."""
    latin_first = _extract_personal_first_name(raw_name, raw_company)
    if latin_first:
        return latin_first
    text = (raw_name or "").strip()
    if not text or _PLACEHOLDER_RE.search(text) or text.startswith("@") or "://" in text:
        return ""
    if re.search(r"\d", text) or "." in text or "_" in text or _NON_PERSON_RE.search(text):
        return ""
    tokens = [t for t in re.split(r"[\s|/,&\-]+", text) if t]
    if not tokens or len(tokens) > 3:
        return ""
    first = tokens[0]
    if _AR_NON_PERSON_FIRST_RE.match(first):
        return ""
    comp_clean = re.sub(r"\s+", "", (raw_company or "").strip())
    if comp_clean and first in comp_clean:
        return ""
    if re.fullmatch(r"[\u0600-\u06FF]{2,14}", first):
        return first
    return ""


def _infer_gcc_offer_model(lead: Mapping[str, Any] | None) -> Literal["fix_retainer", "revshare_cpa"]:
    if not lead:
        return "revshare_cpa"
    explicit = str(lead.get("offer_model") or "").strip().lower()
    if explicit in ("fix_retainer", "fix", "retainer"):
        return "fix_retainer"
    if explicit in ("revshare_cpa", "revshare", "cpa"):
        return "revshare_cpa"
    biz_type = str(lead.get("business_type") or "").strip().lower()
    if biz_type in {"clinic_healthtech", "d2c_physical"}:
        return "fix_retainer"
    if biz_type in {"ai_saas_app", "crypto_infobiz"}:
        return "revshare_cpa"
    probe = " ".join(
        str(lead.get(k) or "")
        for k in ("category", "niche", "lead_niche", "their_angle", "what_they_do", "bio", "company", "project")
    )
    if _GCC_FIX_RETAINER_RE.search(probe):
        return "fix_retainer"
    return "revshare_cpa"


def _infer_gcc_tone(lead: Mapping[str, Any] | None) -> Literal["brand", "growth"]:
    if not lead:
        return "brand"
    explicit = str(lead.get("gcc_tone") or lead.get("tone") or "").strip().lower()
    if explicit in ("brand", "growth"):
        return explicit  # type: ignore[return-value]
    biz_type = str(lead.get("business_type") or "").strip().lower()
    if biz_type == "crypto_infobiz":
        return "growth"
    if biz_type in {"clinic_healthtech", "d2c_physical", "ai_saas_app"}:
        return "brand"
    probe = " ".join(
        str(lead.get(k) or "")
        for k in ("category", "niche", "lead_niche", "their_angle", "what_they_do", "bio")
    )
    if _GCC_GROWTH_TONE_RE.search(probe):
        return "growth"
    return "brand"


def _build_gcc_mena_steps(
    *,
    lang: Literal["en", "ar"],
    brand: str,
    first_name: str,
    lead: Mapping[str, Any] | None = None,
) -> tuple[str, str, str]:
    """Build tailored GCC/MENA 3-step sequence for (ar|en) x (fix_retainer|revshare_cpa) x (brand|growth)."""
    offer_model = _infer_gcc_offer_model(lead)
    tone = _infer_gcc_tone(lead)

    if lang == "ar":
        target_ar = brand.strip() or "علامتكم"
        greeting_name = f" {first_name}" if first_name else ""
        if offer_model == "fix_retainer":
            step1 = (
                f"السلام عليكم{greeting_name}،\n\n"
                f"اطّلعنا على {target_ar} وحضوركم في السوق الخليجي. الاعتماد على الإعلانات المدفوعة فقط يرفع تكلفة العميل باستمرار، "
                "بينما إنتاج ريلز يومية بتصوير تقليدي يستهلك وقت الفريق والميزانية.\n\n"
                "نحن ندير منظومة SoftUGC: إنتاج وتوزيع فيديوهات AI UGC قصيرة عبر شبكة حساباتنا الخاصة على TikTok و Instagram و Snapchat، "
                "وقد حققنا أكثر من 183.5M مشاهدة خلال 90 يوماً بدون تصوير ميداني.\n\n"
                "نعمل مع العيادات والعلامات التجارية بنظام باقة شهرية متكاملة ($1.5k للشهر الأول ثم $1.2k شهرياً + CPA على النتائج). "
                f"هل تودّون استلام 3 فيديوهات تجريبية مجانية مخصصة لـ {target_ar}؟"
            )
            step2 = (
                f"مرحباً مجدداً{greeting_name}، متابعة سريعة بخصوص {target_ar}.\n\n"
                "يمكننا تجهيز 3 فيديوهات تجريبية مجانية مخصصة لهوية علامتكم لتشاهدوا جودة الطرح والأداء على TikTok و Snapchat و Instagram "
                "قبل أي التزام بالباقة ($1.5k للشهر الأول ثم $1.2k شهرياً + CPA).\n\n"
                "هل يناسبكم إرسال النماذج هنا للاطلاع؟"
            )
            step3 = (
                f"متابعة أخيرة بخصوص {target_ar} في حال ضاعت الرسالة بين المحادثات. "
                "يسعدنا تجهيز 3 فيديوهات تجريبية مجانية لعلامتكم متى ما كان التوقيت مناسباً لكم."
            )
            return step1, step2, step3

        if tone == "growth":
            step1 = (
                f"أهلاً{greeting_name}،\n\n"
                f"تابعنا {target_ar}. الاعتماد على الإعلانات الممولة أو الحملات السريعة يرفع تكلفة الاستحواذ بسرعة ويوقف النمو بمجرد إيقاف الصرف.\n\n"
                "عبر SoftUGC نشغّل توزيعاً يومياً لفيديوهات AI UGC قصيرة على شبكة حساباتنا المملوكة في TikTok و Instagram و Snapchat، "
                "وحققنا 183.5M مشاهدة خلال 90 يوماً بتكلفة أقل بـ 13 إلى 40 مرة من الطرق التقليدية.\n\n"
                f"نبدأ بباقة Start لمدة شهرين ($2,000، بهدف 500K-2M+ مشاهدة عضوية) قبل التوسع لباقة Scale (ثابت + نسبة من المبيعات). هل تودّون الاطلاع على 2-3 أمثلة من مجالك وأرقام لوحة النتائج لـ {target_ar}؟"
            )
            step2 = (
                f"أهلاً مجدداً{greeting_name}، نقدر نوصل لـ 500K-2M مشاهدة شهرية مستهدفة لـ {target_ar} "
                "ضمن باقة Start لمدة شهرين ($2,000) قبل التوسع في المرحلة التالية.\n\n"
                "هل يناسبكم استلام 2-3 أمثلة جاهزة من مجالك للاطلاع عليها اليوم؟"
            )
            step3 = (
                f"تذكير سريع بخصوص {target_ar}: باقة Start لمدة شهرين ($2,000) متاحة متى ما أردتم اختبار التوزيع العضوي."
            )
            return step1, step2, step3

        step1 = (
            f"السلام عليكم{greeting_name}،\n\n"
            f"اطّلعنا على {target_ar}. التوسع في اكتساب المستخدمين عبر الإعلانات المدفوعة يصبح مكلفاً مع تشبّع المحتوى، "
            "بينما النشر من حساب واحد لا يكفي لصناعة زخم يومي.\n\n"
            "نحن ندير منظومة SoftUGC للتوزيع العضوي عبر فيديوهات AI UGC قصيرة وشبكة حساباتنا الخاصة على TikTok و Instagram و Snapchat، "
            "بإجمالي 183.5M مشاهدة خلال 90 يوماً وبدون تصوير.\n\n"
            f"نبدأ بباقة Start لمدة شهرين ($2,000، بهدف 500K-2M+ مشاهدة عضوية) ثم ننتقل إلى باقة Scale (ثابت + نسبة من المبيعات). هل ترغبون في الاطلاع على 2-3 أمثلة من مجالكم وأرقام لوحة النتائج لـ {target_ar}؟"
        )
        step2 = (
            f"مرحباً مجدداً{greeting_name}، متابعة سريعة حول {target_ar}. "
            "يمكننا تحقيق وصول عضوي بين 500K و 2M مشاهدة مستهدفة ضمن باقة Start لمدة شهرين ($2,000).\n\n"
            "يسعدنا إرسال 2-3 أمثلة جاهزة مخصصة لمجال علامتكم للاطلاع على الجودة، هل يناسبكم إرسالها هنا؟"
        )
        step3 = (
            f"متابعة أخيرة بخصوص {target_ar}، يسعدنا مشاركة 2-3 أمثلة وأرقام لوحة النتائج متى ما كان الوقت مناسباً لفريقكم."
        )
        return step1, step2, step3

    # lang == "en" (gcc_mena_en)
    target_en = brand.strip() or "your brand"
    hello_en = f"Hi {first_name}," if first_name else "Hi,"
    if offer_model == "fix_retainer":
        if tone == "growth":
            step1 = (
                f"{hello_en}\n\n"
                f"Saw {target_en} scaling across the GCC. Paid social CPMs in KSA and UAE climb fast when creative fatigues, "
                "and traditional studio shoots slow down daily testing.\n\n"
                "We run SoftUGC: daily AI UGC reels distributed across our owned TikTok, Instagram, and Snapchat network, "
                "driving 183.5M views in 90 days with zero live shoots.\n\n"
                "We partner with GCC brands on a turnkey retainer ($1.5k first month, $1.2k/mo after + CPA). "
                f"Want us to send over 3 free demo reels built for {target_en}?"
            )
        else:
            step1 = (
                f"{hello_en}\n\n"
                f"Came across {target_en} in the GCC market. Relying solely on paid ads pushes acquisition costs higher each quarter, "
                "while in-house video production takes weeks per batch.\n\n"
                "We run SoftUGC: turnkey AI UGC short-form distribution across our owned TikTok, Instagram, and Snapchat accounts, "
                "delivering 183.5M views in 90 days with zero shoots.\n\n"
                "For GCC clinics and consumer brands we work on a dedicated monthly model ($1.5k month one, $1.2k/mo ongoing + CPA). "
                f"Would you like to review 3 free demo reels tailored for {target_en}?"
            )
        step2 = (
            f"Following up on my note for {target_en}. We can bring 500K-2M targeted GCC views/mo on TikTok, Instagram, and Snapchat "
            "before scaling the $1.5k / $1.2k + CPA retainer.\n\n"
            f"Happy to send 3 free custom demo reels for {target_en} if you'd like to take a look."
        )
        step3 = (
            f"Quick final check-in regarding {target_en}. Whenever your team is ready to test organic GCC short-form, "
            "just let me know and I will send over 3 free demo reels."
        )
        return step1, step2, step3

    if tone == "growth":
        step1 = (
            f"Hey {first_name}," if first_name else "Hey,"
        ) + (
            f"\n\nSaw {target_en} pushing growth in MENA. Paid promos spike for a day and stall out, "
            "while single-page posting rarely builds compounding user flow.\n\n"
            "We run SoftUGC: daily AI short-form distribution on our owned TikTok, Instagram, and Snapchat account network, "
            "delivering 183.5M views in 90 days at 13-40x lower cost than traditional clippers.\n\n"
            f"We start with a $2,000 2-month Start (500K-2M+ organic views target) before scaling to a fixed + sales-share tier. Open to seeing 2-3 niche examples and live dashboard numbers for {target_en}?"
        )
        step2 = (
            f"Bumping this for {target_en}: we can drive 500K-2M targeted GCC/global views on our $2,000 2-month Start before moving to Scale.\n\n"
            "Worth dropping 2-3 relevant examples here so you can check the angle?"
        )
        step3 = (
            f"Last ping on {target_en} in case this got buried. Happy to share 2-3 niche examples and dashboard numbers whenever short-form is a focus."
        )
        return step1, step2, step3

    step1 = (
        f"{hello_en}\n\n"
        f"Came across {target_en} in the GCC ecosystem. Paid acquisition costs keep rising across MENA, "
        "and posting from one brand channel rarely delivers consistent daily discovery.\n\n"
        "We run SoftUGC: organic distribution via AI short-form video and our owned TikTok, Instagram, and Snapchat network, "
        "generating 183.5M views in 90 days with zero live shoots.\n\n"
        "We start with a $2,000 2-month Start (500K-2M+ organic views target) before moving to Mo 3+ fixed + sales share. "
        f"Open to seeing 2-3 niche examples and live dashboard numbers for {target_en}?"
    )
    step2 = (
        f"Following up briefly regarding {target_en}. We can generate 500K-2M targeted views across GCC and global audiences on our $2,000 2-month Start.\n\n"
        f"Let me know if you'd like me to share 2-3 example reels and dashboard numbers for {target_en}."
    )
    step3 = (
        f"Final follow-up for {target_en} in case my earlier message was missed. "
        "Happy to share 2-3 example reels and dashboard numbers whenever the timing works."
    )
    return step1, step2, step3


def first_touch(
    product: str,
    niche: str,
    russian: bool = False,
    *,
    source: str = "",
    category: str = "",
    site: str = "",
    copy_profile: str = "",
    segment: str = "",
    language: str = "",
    provider: str = "telegram",
    pool_usd: int | float | str | None = None,
    role: str = "",
    name: str = "",
    showcase_url: str = "",
    custom_step_templates: dict[str, Any] | str | None = None,
) -> str:
    """Generate canonical SoftUGC Step 1 text for legacy B2B or any v2 outreach copy profile."""
    has_v2_params = any(
        (
            bool(copy_profile),
            bool(segment),
            bool(language),
            normalize_provider(provider) != "telegram",
            pool_usd is not None,
            bool(role),
            bool(showcase_url),
            custom_step_templates is not None,
        )
    )
    if not has_v2_params:
        if russian:
            clean_name = _product(product, True)
            return sanitize_copy_text(
                "Привет,\n\n"
                f"Видел {clean_name}. {_RU_PAIN}\n\n"
                f"{_RU_BODY}\n\n"
                f"{_RU_OFFER}"
            )
        brand = clean_brand_name(product, site=site, their_angle=niche)
        pain_para = _infer_subniche_pain(
            brand=brand,
            category=category,
            their_angle=niche,
            source=source,
        )
        return sanitize_copy_text(
            "Hey,\n\n"
            f"{pain_para}\n\n"
            f"{SOFTUGC_PITCH_TEXT}\n\n"
            f"{START_OFFER_TEXT}"
        )

    lead_row = {
        "company": product,
        "name": name,
        "their_angle": niche,
        "source": source,
        "category": category,
        "website": site,
        "pool_usd": pool_usd,
        "role": role,
    }
    seq = build_outreach_sequence(
        lead_row,
        copy_profile=copy_profile or None,
        segment=segment or None,
        language=language or ("ru" if russian else None),
        provider=provider,
        custom_step_templates=custom_step_templates,
        showcase_url=showcase_url,
        use_llm=False,
    )
    return seq.step1_text


_GENERIC_OR_BAD_DRAFT_RE = re.compile(
    r"(?:"
    r"scaling\s+reach\s+for\s+|"
    r"if\s+your\s+user\s+growth\s+has\s+hit\s+a\s+ceiling|"
    r"on\s+our\s+last\s+project,\s+zero\s+live\s+shoots|"
    r"reaching\s+qualified\s+buyers\s+consistently\s+is\s+expensive|"
    r"scaling\s+that\s+audience\s+consistently\s+with\s+high-quality\s+content|"
    r"built\s+softugc\s+as\s+a\s+plug-and-play\s+organic\s+distribution\s+arm|"
    r"solve\s+that\s+with\s+(?:creatoros|softugc),\s+a\s+plug-and-play\s+growth\s+arm|"
    r"i\s+can['’]?t\s+write\s+this\s+one|"
    r"cloudflare|just\s+a\s+moment|"
    r"\(generated\)"
    r")",
    re.I,
)
_OLD_ENDING_SENTENCE_RE = re.compile(
    r"(?:(?:\s*[,;]?\s*(?:and|plus|so)\s+|\s+)(?:"
    r"We\s+(?:also\s+)?(?:work\s+on|do|offer|run\s+on)\s+revshare[^.!?\n]*[.!?]|"
    r"No\s+upfront\s+retainer[^.!?\n]*[.!?]|"
    r"You\s+only\s+cover\s+production[^.!?\n]*[.!?]|"
    r"(?:Want|Would\s+you\s+like)\s+(?:me\s+)?to\s+(?:walk|show|see|send|share)[^?\n]*\?|"
    r"Want\s+to\s+see\s+(?:how|3\s+example|a\s+few|some)[^?\n]*\?|"
    r"Worth\s+a\s+quick\s+(?:look|chat|walkthrough)[^?\n]*\?|"
    r"Open\s+to\s+(?:seeing|a\s+quick)[^?\n]*\?|"
    r"Should\s+I\s+(?:send|show|walk)[^?\n]*\?|"
    r"Can\s+I\s+(?:send|show|walk)[^?\n]*\?|"
    r"Would\s+(?:it\s+make\s+sense|seeing)[^?\n]*\?|"
    r"Interested\s+in\s+seeing[^?\n]*\?|"
    r"Happy\s+to\s+(?:send|show|walk)[^.!?\n]*[.!?]|"
    r"Let\s+me\s+know\s+if\s+you(?:'d|\s+would|\s+want)[^.!?\n]*[.!?]"
    r")|^(?:"
    r"We\s+(?:also\s+)?(?:work\s+on|do|offer|run\s+on)\s+revshare[^.!?\n]*[.!?]|"
    r"No\s+upfront\s+retainer[^.!?\n]*[.!?]|"
    r"You\s+only\s+cover\s+production[^.!?\n]*[.!?]|"
    r"(?:Want|Would\s+you\s+like)\s+(?:me\s+)?to\s+(?:walk|show|see|send|share)[^?\n]*\?|"
    r"Want\s+to\s+see\s+(?:how|3\s+example|a\s+few|some)[^?\n]*\?|"
    r"Worth\s+a\s+quick\s+(?:look|chat|walkthrough)[^?\n]*\?|"
    r"Open\s+to\s+(?:seeing|a\s+quick)[^?\n]*\?|"
    r"Should\s+I\s+(?:send|show|walk)[^?\n]*\?|"
    r"Can\s+I\s+(?:send|show|walk)[^?\n]*\?|"
    r"Would\s+(?:it\s+make\s+sense|seeing)[^?\n]*\?|"
    r"Interested\s+in\s+seeing[^?\n]*\?|"
    r"Happy\s+to\s+(?:send|show|walk)[^.!?\n]*[.!?]|"
    r"Let\s+me\s+know\s+if\s+you(?:'d|\s+would|\s+want)[^.!?\n]*[.!?]"
    r"))+\s*$",
    re.I,
)


def _strip_revshare_sentences(text: str) -> str:
    """Remove trailing revshare/CPA offer sentences from an existing Step 1 draft."""
    cleaned = text.replace(REVSHARE_OFFER_TEXT, "").strip()
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", cleaned) if p.strip()]
    out_paras: list[str] = []
    for p in paragraphs:
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", p) if s.strip()]
        kept = [s for s in sentences if not _REVSHARE_CPA_RE.search(s)]
        if kept:
            out_paras.append(" ".join(kept))
    return "\n\n".join(out_paras).strip()


def upgrade_to_vlad_step1(
    existing_text: str | None,
    *,
    company: str = "",
    name: str = "",
    site: str = "",
    category: str = "",
    their_angle: str = "",
    source: str = "",
    copy_profile: str = "",
    segment: str = "",
    pool_usd: int | float | str | None = None,
) -> str:
    """Keep genuine custom LLM-written pain/pitch paragraphs and upgrade CTA to target offer; rebuild generic/broken drafts."""
    profile = resolve_copy_profile(copy_profile or None, segment=segment or None, source=source or None)
    raw = str(existing_text or "").replace("\u2028", "\n").replace("\r\n", "\n").strip()
    brand = clean_brand_name(company or name, site=site, their_angle=their_angle)

    if profile == "whale_mass":
        if (source or "").strip().lower() == "whop_content_rewards":
            pool_int = parse_pool_usd_value(pool_usd)
            if pool_int is not None and pool_int >= 5000 and "content rewards" not in raw.lower():
                return first_touch(
                    brand or company or name,
                    their_angle,
                    russian=False,
                    source=source,
                    category=category,
                    site=site,
                    copy_profile="whale_mass",
                    pool_usd=pool_usd,
                )

    is_genuine_custom = (
        len(raw) >= 150
        and "183.5" in raw
        and not _CYRILLIC_RE.search(raw)
        and not _PLACEHOLDER_RE.search(raw)
        and not _GENERIC_OR_BAD_DRAFT_RE.search(raw)
    )
    if not is_genuine_custom:
        return first_touch(
            brand or company or name,
            their_angle,
            russian=False,
            source=source,
            category=category,
            site=site,
            copy_profile=profile if profile != "b2b_legacy" else "",
            segment=segment,
            pool_usd=pool_usd,
        )

    cleaned = re.sub(r"\bCreatorOS\b", "SoftUGC", raw, flags=re.I)
    cleaned = re.sub(r"\bWe\s+run\s+SoftUGC\s+It's\b", "We run SoftUGC. It's", cleaned)
    cleaned = re.sub(r"\s*[—–]\s*", ", ", cleaned)
    cleaned = re.sub(r"\b\d+[\.\)]\s+([A-Z][A-Za-z0-9]+)", r"\1", cleaned)

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", cleaned) if p.strip()]
    # Normalize greeting to clean "Hey,"
    if paragraphs and re.match(r"^(?:hey|hi)\b", paragraphs[0], flags=re.I) and len(paragraphs[0]) <= 32:
        paragraphs[0] = "Hey,"
    elif paragraphs and re.match(r"^(?:hey|hi)\s*,", paragraphs[0], flags=re.I):
        rest = re.sub(r"^(?:hey|hi)\s*,\s*", "", paragraphs[0], flags=re.I).strip()
        paragraphs = ["Hey,", rest] + paragraphs[1:]
    else:
        paragraphs.insert(0, "Hey,")

    if profile == "whale_mass":
        joined_body = _strip_revshare_sentences("\n\n".join(paragraphs))
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", joined_body) if p.strip()]
        while len(paragraphs) > 2:
            tail = paragraphs[-1]
            stripped_tail = _OLD_ENDING_SENTENCE_RE.sub("", tail).strip()
            if not stripped_tail:
                paragraphs.pop()
            else:
                stripped_tail = re.sub(r"(?:[,;:\-\s]+|,\s*(?:and|plus|so))$", "", stripped_tail, flags=re.I).strip()
                if stripped_tail and stripped_tail[-1] not in ".!?":
                    stripped_tail += "."
                paragraphs[-1] = stripped_tail
                break
        if len(paragraphs) >= 2:
            trimmed = _OLD_ENDING_SENTENCE_RE.sub("", paragraphs[-1]).strip()
            if trimmed and "183.5" in trimmed:
                trimmed = re.sub(r"(?:[,;:\-\s]+|,\s*(?:and|plus|so))$", "", trimmed, flags=re.I).strip()
                if trimmed and trimmed[-1] not in ".!?":
                    trimmed += "."
                paragraphs[-1] = trimmed
        body_now = "\n\n".join(paragraphs)
        if not any("183.5" in p for p in paragraphs) or _REVSHARE_CPA_RE.search(body_now):
            return first_touch(
                brand or company or name,
                their_angle,
                russian=False,
                source=source,
                category=category,
                site=site,
                copy_profile="whale_mass",
                pool_usd=pool_usd,
            )
        target_brand = brand or "your brand"
        body_low = body_now.lower()
        if "owned account network" in body_low and ("1 500+" in body_low or "1,500+" in body_low):
            paragraphs.append(WHALE_CTA_TEMPLATE.format(brand=target_brand))
        else:
            paragraphs.append(
                "Our owned account network ships 1 500+ reels/mo, 13-40x cheaper than standard clippers. "
                + WHALE_CTA_TEMPLATE.format(brand=target_brand)
            )
        return sanitize_copy_text("\n\n".join(paragraphs))

    joined_non_whale = _strip_revshare_sentences("\n\n".join(paragraphs))
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", joined_non_whale) if p.strip()]
    if any(START_OFFER_TEXT in p for p in paragraphs):
        return "\n\n".join(paragraphs)

    # Drop standalone short CTA paragraph at the end if present
    while len(paragraphs) > 2:
        tail = paragraphs[-1]
        stripped_tail = _OLD_ENDING_SENTENCE_RE.sub("", tail).strip()
        if not stripped_tail:
            paragraphs.pop()
        else:
            stripped_tail = re.sub(r"(?:[,;:\-\s]+|,\s*(?:and|plus|so))$", "", stripped_tail, flags=re.I).strip()
            if stripped_tail and stripped_tail[-1] not in ".!?":
                stripped_tail += "."
            paragraphs[-1] = stripped_tail
            break

    # Also strip trailing old revshare/CTA sentence attached to the 183.5M paragraph
    if len(paragraphs) >= 2:
        trimmed = _OLD_ENDING_SENTENCE_RE.sub("", paragraphs[-1]).strip()
        if trimmed and "183.5" in trimmed:
            trimmed = re.sub(r"(?:[,;:\-\s]+|,\s*(?:and|plus|so))$", "", trimmed, flags=re.I).strip()
            if trimmed and trimmed[-1] not in ".!?":
                trimmed += "."
            paragraphs[-1] = trimmed

    if not any("183.5" in p for p in paragraphs):
        return first_touch(
            brand or company or name,
            their_angle,
            russian=False,
            source=source,
            category=category,
            site=site,
        )

    paragraphs.append(START_OFFER_TEXT)
    return "\n\n".join(paragraphs)


def followup_one(
    product: str = "",
    niche: str = "",
    russian: bool = False,
    *,
    audience: str = "",
    category: str = "",
    site: str = "",
    copy_profile: str = "",
    segment: str = "",
    language: str = "",
    provider: str = "telegram",
    role: str = "",
    showcase_url: str = "",
    custom_step_templates: dict[str, Any] | str | None = None,
) -> str:
    has_v2 = any(
        (
            bool(copy_profile),
            bool(segment),
            bool(language),
            normalize_provider(provider) != "telegram",
            bool(role),
            bool(showcase_url),
            custom_step_templates is not None,
        )
    )
    if not has_v2:
        if russian:
            clean_ru = clean_brand_name(product, site=site, their_angle=niche, allow_cyrillic=True)
            name = clean_ru or "вашего проекта"
            return f"Рассказать, как мы можем получить это для {name}?"
        aud = (audience or "").strip().lower()
        if aud not in VALID_AUDIENCES:
            aud = infer_lead_audience(category=category, company=product, their_angle=niche, site=site)
        return VLAD_STEP2_TEMPLATE.format(audience=aud)

    seq = build_outreach_sequence(
        {
            "company": product,
            "their_angle": niche,
            "category": category,
            "website": site,
            "audience": audience,
            "role": role,
        },
        copy_profile=copy_profile or None,
        segment=segment or None,
        language=language or ("ru" if russian else None),
        provider=provider,
        custom_step_templates=custom_step_templates,
        showcase_url=showcase_url,
        use_llm=False,
    )
    return seq.step2_text


def followup_two(
    product: str = "",
    russian: bool = False,
    *,
    provider: str = "telegram",
    copy_profile: str = "",
    segment: str = "",
    language: str = "",
    role: str = "",
    site: str = "",
    niche: str = "",
    custom_step_templates: dict[str, Any] | str | None = None,
) -> str:
    prov = normalize_provider(provider)
    has_v2 = any(
        (
            bool(copy_profile),
            bool(segment),
            bool(language),
            prov != "telegram",
            bool(role),
            custom_step_templates is not None,
        )
    )
    if not has_v2:
        if russian:
            clean_ru = clean_brand_name(product, site=site, their_angle=niche, allow_cyrillic=True)
            name = clean_ru or "вашего проекта"
            return f"Интересно органическое продвижение {name}?"
        return VLAD_STEP3_TEXT

    seq = build_outreach_sequence(
        {
            "company": product,
            "their_angle": niche,
            "website": site,
            "role": role,
        },
        copy_profile=copy_profile or None,
        segment=segment or None,
        language=language or ("ru" if russian else None),
        provider=prov,
        custom_step_templates=custom_step_templates,
        use_llm=False,
    )
    return seq.step3_text


def interest_reply(russian: bool = False) -> str:
    if russian:
        return "15 минут по твоему продукту. Когда удобно?"
    return "15 minutes on your product. What time works?"


def _how_it_works(product: str, russian: bool) -> str:
    name = _product(product, russian)
    if russian:
        return (
            f"Один короткий ролик на аккаунтах, которые ведём. "
            f"Платишь, только если {name} продаёт. 15 минут. Когда удобно?"
        )
    return (
        f"One short cut on accounts we run. "
        f"You pay only if {name} sells. 15 minutes. What time works?"
    )


def _send_cases(product: str, russian: bool) -> str:
    name = _product(product, russian)
    if russian:
        return f"Больше цифр здесь нет. 15 минут по {name}. Когда удобно?"
    return f"No more numbers here. 15 minutes on {name}. What time works?"


def _not_now(product: str, russian: bool) -> str:
    name = _product(product, russian)
    if russian:
        return f"Понял. Про {name} напишу позже."
    return f"Understood. I will write about {name} later."


def _price(product: str, russian: bool) -> str:
    name = _product(product, russian)
    if russian:
        return (
            f"Платишь, только если {name} продаёт. "
            f"Сумму назовём на 15-минутном созвоне."
        )
    return f"You pay only if {name} sells. The amount is set on a 15-minute call."


def scenario_message(scenario: str, product: str, niche: str = "", russian: bool = False) -> str:
    if scenario == "no_reply_1":
        return followup_one(product, niche, russian=russian)
    if scenario == "no_reply_2":
        return followup_two(product, russian=russian)
    if scenario == "interested":
        return interest_reply(russian=russian)
    if scenario == "how_it_works":
        return _how_it_works(product, russian)
    if scenario == "send_cases":
        return _send_cases(product, russian)
    if scenario == "not_now":
        return _not_now(product, russian)
    if scenario == "price":
        return _price(product, russian)
    raise ValueError(f"unknown scenario: {scenario}")


VLAD_SONNET_SYSTEM_PROMPT = (
    "You write B2B cold Telegram DMs for SoftUGC in natural founder-to-founder English.\n"
    "Reference gold-standard example approved by Vlad:\n"
    "Paragraph 2 (pain):\n"
    "\"Saw Crypto Executives. You're probably running into the same thing most agencies hit: "
    "every new client means more manual BD, and outreach just scales 1:1 with your hours. "
    "Makes it tough to get consistent deal flow when you're always starting from scratch.\"\n"
    "Paragraph 3 (SoftUGC pitch):\n"
    "\"We run SoftUGC. It's organic distribution using AI short-form video and a network of accounts we own. "
    "Works as a growth arm that runs itself: 183.5M views in 90 days, no shoots, traffic costs 13 to 40x less than standard clippers.\"\n\n"
    "Hard rules for EVERY item:\n"
    "1. \"pain\": 2 short, concrete sentences in English. If \"brand\" is non-empty, start with \"Saw <brand>.\" "
    "(if \"brand\" is empty, start with \"Came across what you're building.\"). Diagnose the REAL acquisition/distribution "
    "bottleneck specific to THIS exact product (from what_they_do & website) - never paste their bio/slogan back verbatim, "
    "never compliment them, NO em-dashes (— or –) or double hyphens (--), NO placeholders, NO \"(generated)\" label, ZERO Cyrillic.\n"
    "2. \"pitch\": 2 short sentences in English presenting SoftUGC lightly tailored to how organic AI short-form video + "
    "our owned account network drives their specific funnel. MUST keep exact facts: \"SoftUGC\", \"183.5M views in 90 days\", "
    "\"no shoots\", \"13 to 40x less than standard clippers\". NO em-dashes (— or –) or double hyphens (--).\n"
    "3. \"audience\": pick the single most accurate noun for their end customers from STRICTLY "
    "[\"buyers\", \"students\", \"users\", \"players\", \"listeners\"].\n\n"
    "Return ONLY a valid JSON array: [{\"i\": 0, \"pain\": \"...\", \"pitch\": \"...\", \"audience\": \"users\"}, ...]"
)

WHALE_SONNET_SYSTEM_PROMPT = (
    "You write enterprise B2B cold DMs for SoftUGC mass production in natural founder-to-founder English.\n"
    "Hard rules for EVERY item:\n"
    "1. NEVER mention revshare, revenue-share, or CPA anywhere.\n"
    "2. \"pain\": 2 short, concrete sentences in English. If source is \"whop_content_rewards\" and pool_usd >= 5000, "
    "reference their $<pool_usd> Content Rewards campaign and offer to run their next cycle or parallel test through our "
    "owned account network at a fraction of clipper CPM without junk clips. Otherwise start with \"Saw <brand>.\" "
    "(or \"Came across what you're building.\" if brand is empty) and diagnose their real short-form scale bottleneck.\n"
    "3. \"pitch\": 2 short sentences in English pitching SoftUGC mass AI short-form production. MUST keep exact facts: "
    "\"SoftUGC\", \"183.5M views in 90 days\", \"owned account network\", \"1 500+ reels/mo\", "
    "\"13-40x cheaper than standard clippers\". NO em-dashes (— or –) or double hyphens (--), NO placeholders, ZERO Cyrillic.\n"
    "4. \"audience\": pick one of [\"buyers\", \"students\", \"users\", \"players\", \"listeners\"].\n\n"
    "Return ONLY a valid JSON array: [{\"i\": 0, \"pain\": \"...\", \"pitch\": \"...\", \"audience\": \"users\"}, ...]"
)

WHALE_RU_SYSTEM_PROMPT = (
    "Ты пишешь живое первое B2B-сообщение в Telegram от SoftUGC на естественном русском языке без канцелярита.\n"
    "Жёсткие правила:\n"
    "1. Строго русский язык (допустимы только SoftUGC, AI, UGC, Reels, Shorts, TikTok и ссылки), ZERO устаревших брендов, ZERO длинных тире (— и –) и двойных дефисов (--).\n"
    "2. Если передан group_title/source_group, органично начни с общего чата («Мы с тобой в одном чате ...») и зацепись за их продукт/канал.\n"
    "3. Оффер: своя сетка аккаунтов + AI UGC-ролики под ключ от SoftUGC, в 13-40 раз дешевле живых клипперов и фрилансеров, кейс 183.5M просмотров за 90 дней.\n"
    "4. Закрой мягким предложением скинуть 3 демо-примера роликов под их проект.\n"
    "Верни ТОЛЬКО JSON массив: [{\"i\": 0, \"step1_text\": \"...\", \"audience\": \"buyers\"}, ...]"
)

AGENCY_WHITELABEL_RU_SYSTEM_PROMPT = (
    "Ты пишешь B2B-сообщение владельцу маркетинг/SEO/трафик-агентства от SoftUGC про white-label партнёрство.\n"
    "Правила: строго русский язык, ZERO длинных тире (— и –) и --, без воды. Предлагай white-label AI UGC + готовую ферму аккаунтов оптом/по ретейнеру под их клиентов.\n"
    "Верни ТОЛЬКО JSON массив: [{\"i\": 0, \"step1_text\": \"...\", \"audience\": \"buyers\"}, ...]"
)

AGENCY_WHITELABEL_EN_SYSTEM_PROMPT = (
    "You write concise B2B cold DMs from SoftUGC to marketing/growth/SEO agency owners pitching white-label AI UGC + owned account farm at wholesale retainer pricing. English only, zero Cyrillic, zero em-dashes.\n"
    "Return ONLY a valid JSON array: [{\"i\": 0, \"step1_text\": \"...\", \"audience\": \"buyers\"}, ...]"
)

VACANCY_RU_SYSTEM_PROMPT = (
    "Ты пишешь деловой отклик на RU-вакансию / запрос роликов от лица команды SoftUGC (Тим).\n"
    "Правила:\n"
    "1. Строго 100% на русском языке (допустимы только SoftUGC, AI, UGC, Reels, Shorts, TikTok и ссылки).\n"
    "2. Позиционирование: строим систему лидгена (короткие ролики + воронка), не разовый фриланс.\n"
    "3. Обязательно упомяни кейс 183,5 млн просмотров за 90 дней, поток до 90 роликов/мес, "
    "ссылку на витрину showcase_url и предложение начать с теста (без цены $80-100 в Step 1).\n"
    "4. НЕ используй длинные тире (— и –) или двойные дефисы (--) и устаревшие бренды.\n"
    "Верни ТОЛЬКО JSON массив: [{\"i\": 0, \"step1_text\": \"...\", \"audience\": \"users\"}, ...]"
)

VACANCY_EN_SYSTEM_PROMPT = (
    "You write concise business outreach replies to EN video/content vacancies and client reels inquiries for SoftUGC.\n"
    "Rules:\n"
    "1. English only, ZERO Cyrillic, NO em-dashes (— or –) or double hyphens (--), NO revshare/CPA.\n"
    "2. Position SoftUGC as a full short-form leadgen system (AI UGC reels + funnel), mention 183.5M views in 90 days, "
    "up to 90 reels/mo, include showcase_url, and offer a small test batch (save $80-100 pricing details for Step 2).\n"
    "Return ONLY a valid JSON array: [{\"i\": 0, \"step1_text\": \"...\", \"audience\": \"users\"}, ...]"
)

RU_EXPERT_SYSTEM_PROMPT = (
    "Ты пишешь мягкое личное первое сообщение в Telegram от Тима (Tim RbM) российскому эксперту про продюсирование.\n"
    "Правила:\n"
    "1. Строго на русском языке, тёплый личный тон без канцелярита, длинных тире (— и –) и двойных дефисов (--).\n"
    "2. НЕ называй цену/фикс 100-300K ₽ и проценты в холодном первом сообщении.\n"
    "3. Коротко отметь подачу/экспертизу, предложи выстроить продюсирование и контент-воронку под ключ и созвониться на 15 минут.\n"
    "Верни ТОЛЬКО JSON массив: [{\"i\": 0, \"step1_text\": \"...\", \"audience\": \"buyers\"}, ...]"
)

SOCIAL_MANUAL_BRIDGE_SYSTEM_PROMPT = (
    "You write a strict 1-line DM bridge for high-ICP leads without Telegram/WhatsApp found yet.\n"
    "Rules:\n"
    "1. Strictly ONE line (no newlines), matching the requested language ('en', 'ru', or 'ar').\n"
    "2. Ask whether WhatsApp or Telegram is better to send a 15-sec custom sample reel for their brand.\n"
    "3. NO em-dashes (— or –) or double hyphens (--).\n"
    "Return ONLY a valid JSON array: [{\"i\": 0, \"step1_text\": \"...\", \"audience\": \"users\"}, ...]"
)

GCC_MENA_AR_SYSTEM_PROMPT = (
    "You write natural modern Gulf business Arabic (فصحى بيضاء خليجية) cold DMs for SoftUGC targeting GCC/MENA brands.\n"
    "Rules:\n"
    "1. Natural Gulf business Arabic ONLY, ZERO Cyrillic, NO em-dashes (— or –) or double hyphens (--), NO legacy brand names (only SoftUGC), NO guarantee/refund words.\n"
    "2. Mention SoftUGC, 183.5M views in 90 days across TikTok/Instagram/Snapchat owned accounts, zero live shoots.\n"
    "3. Respect the lead's offer_model: if 'fix_retainer' (clinics/D2C), pitch $1.5k 1st month / $1.2k monthly + CPA; "
    "otherwise pitch the $2,000 2-month Start (500K-2M+ organic views target) before Mo 3+ fixed + sales share (never revshare-only / production-costs-only).\n"
    "4. End with a clean Interest CTA offering 2-3 example reels and live dashboard numbers.\n"
    "Return ONLY a valid JSON array: [{\"i\": 0, \"step1_text\": \"...\", \"audience\": \"buyers\"}, ...]"
)

GCC_MENA_EN_SYSTEM_PROMPT = (
    "You write tailored GCC/MENA B2B cold DMs for SoftUGC in natural business English.\n"
    "Rules:\n"
    "1. English only, ZERO Cyrillic, NO em-dashes (— or –) or double hyphens (--), NO legacy brand names (only SoftUGC), NO guarantee/refund words.\n"
    "2. Mention SoftUGC, 183.5M views in 90 days across owned TikTok/Instagram/Snapchat accounts, zero shoots.\n"
    "3. Respect offer_model ('fix_retainer': $1.5k 1st month / $1.2k/mo + CPA; otherwise $2,000 2-month Start before Mo 3+ fixed + sales share, never revshare-only / production-costs-only) and tone ('brand' vs 'growth').\n"
    "4. End with a clean Interest CTA offering 2-3 niche examples and live dashboard numbers.\n"
    "Return ONLY a valid JSON array: [{\"i\": 0, \"step1_text\": \"...\", \"audience\": \"buyers\"}, ...]"
)


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    try:
        import certifi

        ctx.load_verify_locations(certifi.where())
    except (ImportError, OSError):
        return ctx
    return ctx


def _build_format_context(
    lead: Mapping[str, Any],
    *,
    brand: str,
    first_name: str,
    role: str,
    audience: str,
    showcase_url: str,
    pool_usd: int | float | str | None,
) -> dict[str, Any]:
    pool_int = parse_pool_usd_value(pool_usd)
    pool_fmt = f"${pool_int:,}" if pool_int is not None else ""
    return {
        "brand": brand or "your brand",
        "Brand": brand or "your brand",
        "company": brand or str(lead.get("company") or lead.get("project") or "your product"),
        "name": str(lead.get("name") or first_name or ""),
        "first_name": first_name,
        "role": role or brand or "коротких роликов",
        "showcase_url": showcase_url,
        "audience": audience,
        "pool_usd": str(pool_int or ""),
        "pool": pool_fmt,
        "niche": str(lead.get("category") or lead.get("niche") or ""),
        "their_angle": str(lead.get("their_angle") or lead.get("what_they_do") or ""),
        "website": str(lead.get("website") or lead.get("project_url") or lead.get("site") or ""),
        "site": str(lead.get("website") or lead.get("project_url") or lead.get("site") or ""),
        "group_title": str(lead.get("group_title") or lead.get("source_group") or lead.get("group") or "").strip().lstrip("@"),
    }


def _default_steps_for_profile(
    profile: str,
    lead: Mapping[str, Any],
    *,
    brand: str,
    first_name: str,
    role: str,
    audience: str,
    lang: Literal["en", "ru", "ar"],
    prov: Literal["telegram", "whatsapp"],
    showcase: str,
) -> tuple[str, str, str]:
    niche = str(lead.get("their_angle") or lead.get("what_they_do") or lead.get("one_liner") or lead.get("note") or "")
    category = str(lead.get("category") or lead.get("niche") or "")
    site = str(lead.get("website") or lead.get("project_url") or lead.get("site") or lead.get("url") or "")
    source = str(lead.get("source") or lead.get("lead_source") or "")
    pool_usd = lead.get("pool_usd") if lead.get("pool_usd") is not None else lead.get("bounty_usd")

    group_title = str(lead.get("group_title") or lead.get("source_group") or lead.get("group") or "").strip()

    if profile in ("softugc_v3", "softugc_v3_ru"):
        try:
            from leadgen.softugc_v3_copy import (
                _clean_brand_for_copy,
                _infer_buyer_type,
                _sanitize_v3_brand,
                build_v3_fallback_step1,
                build_v3_step2,
                build_v3_step3,
            )
        except ImportError:
            from softugc_v3_copy import (  # type: ignore[no-redef]
                _clean_brand_for_copy,
                _infer_buyer_type,
                _sanitize_v3_brand,
                build_v3_fallback_step1,
                build_v3_step2,
                build_v3_step3,
            )
        v3_lang: Literal["ru", "en"] = "ru" if profile == "softugc_v3_ru" else "en"
        lead_ctx = dict(lead)
        if brand and not lead_ctx.get("company"):
            lead_ctx["company"] = brand
        if first_name and not lead_ctx.get("name"):
            lead_ctx["name"] = first_name
        lead_name_s = str(lead_ctx.get("name") or "").strip()
        buyer_t = str(lead.get("buyer_type") or "").strip().lower() or _infer_buyer_type(lead_ctx)
        v3_brand = _clean_brand_for_copy(lead_ctx) or _sanitize_v3_brand(brand, lead_name=lead_name_s)
        s1 = build_v3_fallback_step1(lead_ctx, lang=v3_lang)
        s2 = build_v3_step2(v3_lang, brand=v3_brand, buyer_type=buyer_t, lead_name=lead_name_s)
        s3 = build_v3_step3(v3_lang, brand=v3_brand, buyer_type=buyer_t, lead_name=lead_name_s)
        return s1, s2, s3
    if profile == "gcc_mena_ar":
        return _build_gcc_mena_steps(lang="ar", brand=brand, first_name=first_name, lead=lead)
    if profile == "gcc_mena_en":
        return _build_gcc_mena_steps(lang="en", brand=brand, first_name=first_name, lead=lead)
    if profile == "whale_mass_ru":
        return _build_whale_mass_ru_steps(
            first_name=first_name,
            brand=brand,
            niche=niche,
            group_title=group_title,
        )
    if profile == "agency_whitelabel_ru":
        return _build_agency_whitelabel_steps(
            lang="ru",
            first_name=first_name,
            brand=brand,
            group_title=group_title,
        )
    if profile == "agency_whitelabel_en":
        return _build_agency_whitelabel_steps(
            lang="en",
            first_name=first_name,
            brand=brand,
            group_title=group_title,
        )
    if profile == "whale_mass":
        return _build_whale_mass_steps(
            brand=brand,
            niche=niche,
            category=category,
            site=site,
            source=source,
            pool_usd=pool_usd,
            audience=audience,
            provider=prov,
        )
    if profile == "whale_egobreak":
        s1, s2, s3, _hint = _build_whale_egobreak_steps(
            lead,
            brand=brand,
            first_name=first_name,
            niche=niche,
            category=category,
            source=source,
            audience=audience,
            provider=prov,
        )
        return s1, s2, s3
    if profile == "vacancy_ru":
        return _build_vacancy_ru_steps(brand=brand, role=role, showcase_url=showcase)
    if profile == "vacancy_en":
        return _build_vacancy_en_steps(brand=brand, role=role, showcase_url=showcase)
    if profile == "ru_expert":
        s1, s2 = _build_ru_expert_steps(first_name_ru=first_name, brand=brand, niche=niche)
        return s1, s2, ""
    if profile == "social_manual_bridge":
        s1 = _build_social_manual_bridge_step1(language=lang, first_name=first_name, brand=brand)
        return s1, "", ""
    if profile == "ofm":
        s1 = (
            "Hey,\n\n"
            "Saw you're scaling creators and recruiting VAs for IG and X traffic. "
            "Hiring and warming manual accounts takes weeks, burns budget, and still hits shadowbans before steady volume kicks in.\n\n"
            f"{SOFTUGC_PITCH_TEXT}\n\n"
            f"{START_OFFER_TEXT}"
        )
        s2 = VLAD_STEP2_TEMPLATE.format(audience=audience)
        s3 = render_whale_whatsapp_step3(brand) if prov == "whatsapp" else VLAD_STEP3_TEXT
        return s1, s2, s3

    # b2b_legacy
    if lang == "ru":
        prod_name = _product(brand or str(lead.get("company") or ""), True)
        s1 = (
            "Привет,\n\n"
            f"Видел {prod_name}. {_RU_PAIN}\n\n"
            f"{_RU_BODY}\n\n"
            f"{_RU_OFFER}"
        )
        s2 = f"Рассказать, как мы можем получить это для {prod_name}?"
        s3 = f"Интересно органическое продвижение {prod_name}?"
        return s1, s2, s3

    pain_para = _infer_subniche_pain(brand=brand, category=category, their_angle=niche, source=source)
    s1 = f"Hey,\n\n{pain_para}\n\n{SOFTUGC_PITCH_TEXT}\n\n{START_OFFER_TEXT}"
    s2 = VLAD_STEP2_TEMPLATE.format(audience=audience)
    s3 = render_whale_whatsapp_step3(brand) if prov == "whatsapp" else VLAD_STEP3_TEXT
    return s1, s2, s3


def build_outreach_sequence(
    lead: Mapping[str, Any],
    *,
    copy_profile: str | None = None,
    segment: str | None = None,
    language: str | None = None,
    provider: str | None = None,
    custom_step_templates: dict[str, Any] | str | None = None,
    showcase_url: str = "",
    use_llm: bool = False,
    llm_result: Mapping[str, Any] | None = None,
    variant_key: str | None = None,
) -> OutreachSequence:
    """Build complete validated Step 1..N sequence for any SoftUGC copy profile and provider."""
    prov = normalize_provider(provider or str(lead.get("provider") or "telegram"))
    req_lang_raw = (language or "").strip().lower() or None
    lead_lang_raw = str(lead.get("language") or lead.get("language_hint") or "").strip().lower() or None

    profile = resolve_copy_profile(
        copy_profile if copy_profile is not None else lead.get("copy_profile"),
        segment=segment if segment is not None else lead.get("segment"),
        language=req_lang_raw or lead_lang_raw,
        source=str(lead.get("source") or lead.get("lead_source") or ""),
        default_profile="b2b_legacy",
    )
    req_variant = (variant_key or "").strip().upper()
    if profile == "whale_mass" and req_variant in ("B", "VARIANT_B", "WHALE_EGOBREAK"):
        profile = "whale_egobreak"
    lang = resolve_profile_language(
        profile,
        req_lang_raw or lead_lang_raw,
        lead=lead,
    )
    custom = _parse_custom_step_templates(
        custom_step_templates if custom_step_templates is not None else lead.get("custom_step_templates_json")
    )
    showcase = _resolve_showcase_url(showcase_url=showcase_url, custom=custom, lead=lead)

    allow_cyr = lang == "ru"
    allow_ar = lang == "ar"
    raw_comp = str(lead.get("company") or lead.get("project") or lead.get("brand") or "").strip()
    raw_name = str(lead.get("name") or lead.get("founder_name") or "").strip()
    site = str(lead.get("website") or lead.get("project_url") or lead.get("site") or lead.get("url") or "").strip()
    angle = str(lead.get("their_angle") or lead.get("what_they_do") or lead.get("one_liner") or lead.get("note") or "").strip()
    category = str(lead.get("category") or lead.get("niche") or "").strip()
    role = str(lead.get("role") or lead.get("vacancy_title") or lead.get("title") or "").strip()
    pool_usd = lead.get("pool_usd") if lead.get("pool_usd") is not None else lead.get("bounty_usd")

    brand = clean_brand_name(
        raw_comp or ("" if allow_cyr else raw_name),
        site=site,
        their_angle=angle,
        allow_cyrillic=allow_cyr,
        allow_arabic=allow_ar,
    )
    if allow_cyr:
        first_name = _extract_personal_first_name_ru(raw_name, brand)
    elif allow_ar:
        first_name = _extract_personal_first_name_ar(raw_name, brand)
    else:
        first_name = _extract_personal_first_name(raw_name, brand)
    aud = str((llm_result or {}).get("audience") or lead.get("audience") or "").strip().lower()
    if aud not in VALID_AUDIENCES:
        aud = infer_lead_audience(category=category, company=brand or raw_comp, their_angle=angle, site=site)

    s1, s2, s3 = _default_steps_for_profile(
        profile,
        lead,
        brand=brand,
        first_name=first_name,
        role=role,
        audience=aud,
        lang=lang,
        prov=prov,
        showcase=showcase,
    )

    used_llm = False
    if use_llm and llm_result and str(llm_result.get("step1_text") or "").strip():
        cand_s1 = sanitize_copy_text(str(llm_result.get("step1_text") or ""))
        ok_lang, _ = check_copy_language(cand_s1, lang)
        if (
            ok_lang
            and not _PLACEHOLDER_RE.search(cand_s1)
            and not _GENERIC_OR_BAD_DRAFT_RE.search(cand_s1)
            and (
                profile not in ("whale_mass", "b2b_legacy", "ofm")
                or not _REVSHARE_CPA_RE.search(cand_s1)
            )
            and (
                profile not in ("gcc_mena_ar", "gcc_mena_en")
                or _infer_gcc_offer_model(lead) == "fix_retainer"
                or not _REVSHARE_CPA_RE.search(cand_s1)
            )
            and (
                profile != "whale_egobreak"
                or (
                    not _REVSHARE_CPA_RE.search(cand_s1)
                    and not has_needy_language(cand_s1)
                    and "softugc" not in cand_s1.lower()
                )
            )
        ):
            s1 = cand_s1
            used_llm = True

    fmt_ctx = _build_format_context(
        lead,
        brand=brand,
        first_name=first_name,
        role=role,
        audience=aud,
        showcase_url=showcase,
        pool_usd=pool_usd,
    )
    prof_meta = PROFILE_METADATA[profile]
    default_delays = list(prof_meta["delays"])
    step_texts = [s1, s2, s3]

    ov1, d1, _ = _extract_step_override(custom, 1)
    ov2, d2, _ = _extract_step_override(custom, 2)
    ov3, d3, _ = _extract_step_override(custom, 3)

    if ov1 is not None:
        step_texts[0] = _safe_format_template(ov1, fmt_ctx)
        used_llm = False
    if ov2 is not None:
        step_texts[1] = _safe_format_template(ov2, fmt_ctx)
    if ov3 is not None:
        step_texts[2] = _safe_format_template(ov3, fmt_ctx)

    # On WhatsApp, never use the meme caption even if passed through a shared default template
    if prov == "whatsapp" and step_texts[2].strip() == VLAD_STEP3_TEXT:
        step_texts[2] = render_whale_whatsapp_step3(brand)

    delays = [
        d1 if d1 is not None else default_delays[0],
        d2 if d2 is not None else (default_delays[1] if len(default_delays) > 1 else 24),
        d3 if d3 is not None else (default_delays[2] if len(default_delays) > 2 else 72),
    ]

    # Enforce active step count per profile unless custom override explicitly adds an extra step
    max_steps = len(default_delays)
    if ov3 is not None and ov3.strip():
        max_steps = max(max_steps, 3)
    elif ov2 is not None and ov2.strip():
        max_steps = max(max_steps, 2)

    final_texts: list[str] = []
    for idx in range(3):
        if idx >= max_steps:
            final_texts.append("")
            continue
        cleaned_step = sanitize_copy_text(step_texts[idx])
        if profile == "social_manual_bridge" and idx == 0:
            cleaned_step = " ".join(cleaned_step.splitlines()).strip()
        if cleaned_step:
            ok_lang, reason = check_copy_language(cleaned_step, lang)
            if not ok_lang:
                raise ValueError(f"Language mismatch in step {idx + 1} for profile {profile!r}: {reason}")
            if profile == "whale_egobreak":
                needy_hits = has_needy_language(cleaned_step)
                if needy_hits:
                    raise ValueError(
                        f"Anti-needy guardrail blocked step {idx + 1} for profile {profile!r}: {', '.join(needy_hits)}"
                    )
        final_texts.append(cleaned_step)

    step3_img = step3_image_for_profile(profile, provider=prov, custom_step_templates=custom)

    resolved_variant = (
        str(prof_meta.get("variant_key") or "")
        or str(variant_key or "").strip()
    )
    prewarm_story = bool(prof_meta.get("prewarm_story", False)) and prov == "telegram"
    voice_followup = bool(prof_meta.get("voice_followup", False)) and prov == "telegram"
    step2_voice_hint = (
        _build_voice_script_hint(brand=brand, first_name=first_name, audience=aud)
        if voice_followup
        else ""
    )

    step_specs: list[OutreachStepSpec] = []
    for idx in range(max_steps):
        if not final_texts[idx] and idx > 0:
            continue
        is_voice_step = idx == 1 and voice_followup
        step_specs.append(
            OutreachStepSpec(
                step_order=len(step_specs) + 1,
                delay_hours=delays[idx],
                template_text=final_texts[idx],
                image_url=step3_img if idx == 2 else None,
                send_as_voice=is_voice_step,
                send_as_video_note=False,
                voice_script_hint=step2_voice_hint if is_voice_step else "",
            )
        )

    return OutreachSequence(
        copy_profile=profile,
        language=lang,
        provider=prov,
        step1_text=final_texts[0],
        step2_text=final_texts[1],
        step3_text=final_texts[2],
        step3_image_url=step3_img,
        audience=aud,
        steps=tuple(step_specs),
        used_llm=used_llm,
        variant_key=resolved_variant,
        prewarm_story=prewarm_story,
        voice_followup=voice_followup,
    )


def _post_chat_completions(
    *,
    system_prompt: str,
    user_items: list[dict[str, Any]],
    model: str,
    timeout: int,
    llm_post_fn: Callable[..., Any] | None = None,
) -> list[dict[str, Any]]:
    import http.client
    import time
    import urllib.error
    import urllib.request

    if not user_items:
        return []

    def _parse_json_items(raw_text: str, active_model: str) -> list[dict[str, Any]]:
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text.strip(), flags=re.MULTILINE).strip()
        m = re.search(r"\[.*\]", cleaned, flags=re.DOTALL)
        if not m:
            raise ValueError(f"{active_model} returned non-JSON: {cleaned[:200]}")
        parsed = json.loads(m.group(0))
        if not isinstance(parsed, list):
            raise ValueError(f"{active_model} returned non-list JSON")
        objs = [obj for obj in parsed if isinstance(obj, dict)]
        if not objs:
            raise ValueError(f"{active_model} returned empty JSON array")
        return objs

    if llm_post_fn is not None:
        raw_res = llm_post_fn(system_prompt=system_prompt, items=user_items, model=model, timeout=timeout)
        if isinstance(raw_res, list):
            return [obj for obj in raw_res if isinstance(obj, dict)]
        if isinstance(raw_res, str):
            content = raw_res.strip()
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.MULTILINE).strip()
            m = re.search(r"\[.*\]", cleaned, flags=re.DOTALL)
            if not m:
                raise RuntimeError(f"{model} returned non-JSON: {content[:200]}")
            parsed = json.loads(m.group(0))
            return [obj for obj in parsed if isinstance(obj, dict)]
        raise RuntimeError(f"Unsupported llm_post_fn return type: {type(raw_res).__name__}")

    try:
        from leadgen.relay_route import (
            GatewayResponseError,
            chain,
            completions_url,
            endpoint as relay_endpoint,
            extract_completion_text,
            is_kie_configured,
            note_failure,
            resolve_model,
        )
    except ImportError:
        from relay_route import (  # type: ignore[no-redef]
            GatewayResponseError,
            chain,
            completions_url,
            endpoint as relay_endpoint,
            extract_completion_text,
            is_kie_configured,
            note_failure,
            resolve_model,
        )

    key, base = relay_endpoint()
    if not key:
        raise RuntimeError("LLM API key (RELAYFAST_API_KEY / LLM_API_KEY) not set")

    models = chain(preferred_model=model) or [model]
    deadline = time.monotonic() + max(float(timeout), 30.0)
    last_exc: Exception | None = None
    ctx = _ssl_context()
    kie_mode = is_kie_configured()

    for idx, cand_model in enumerate(models):
        rem = deadline - time.monotonic()
        if idx > 0 and rem <= 1.5:
            break
        req_timeout = max(3.0, min(float(timeout), rem))
        req_model = resolve_model(cand_model, base) if kie_mode else cand_model
        req_url = completions_url(req_model, base)
        body = json.dumps(
            {
                "model": req_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(user_items, ensure_ascii=False)},
                ],
                "temperature": 0.4,
                "max_tokens": max(600, 380 * len(user_items)),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            req_url,
            data=body,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": "SoftUGC-Leadgen/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=req_timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            content = extract_completion_text(payload, model=req_model).strip()
            if not content:
                raise ValueError(f"{req_model} returned empty content")
            return _parse_json_items(content, req_model)
        except GatewayResponseError as exc:
            last_exc = exc
            if note_failure(cand_model, exc.status_code, exc.body):
                continue
            raise
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            setattr(exc, "_cached_body", detail)
            last_exc = exc
            if note_failure(cand_model, exc.code, detail):
                continue
            raise
        except (OSError, http.client.HTTPException, TimeoutError, ValueError, KeyError, IndexError) as exc:
            last_exc = exc
            if note_failure(cand_model, 0, ""):
                continue
            raise

    if last_exc is not None:
        raise last_exc
    raise RuntimeError("No LLM models available in chain")


WHALE_EGOBREAK_SYSTEM_PROMPT = (
    "Write a concise English peer-to-peer Step 1 opener (Variant B, Zero-Pitch Ego Break) for a Tier-1 founder/CMO. "
    "Cite one concrete observable gap (ad creative fatigue days, recent post pain, or short-form volume gap) and ask a calm question "
    "WITHOUT pitching SoftUGC, dumping view/reel numbers, or using needy language "
    "(never 'just checking in', 'would love to', 'no worries if not', 'is there any chance', 'doing me dirty'). "
    "Return JSON array: [{\"i\": 0, \"step1_text\": \"...\", \"audience\": \"users\"}]."
)


def _system_prompt_for_profile(
    profile: str,
    *,
    custom: Mapping[str, Any] | None = None,
) -> str:
    prompt_map = {
        "whale_mass": WHALE_SONNET_SYSTEM_PROMPT,
        "whale_mass_ru": WHALE_RU_SYSTEM_PROMPT,
        "whale_egobreak": WHALE_EGOBREAK_SYSTEM_PROMPT,
        "agency_whitelabel_ru": AGENCY_WHITELABEL_RU_SYSTEM_PROMPT,
        "agency_whitelabel_en": AGENCY_WHITELABEL_EN_SYSTEM_PROMPT,
        "vacancy_ru": VACANCY_RU_SYSTEM_PROMPT,
        "vacancy_en": VACANCY_EN_SYSTEM_PROMPT,
        "ru_expert": RU_EXPERT_SYSTEM_PROMPT,
        "social_manual_bridge": SOCIAL_MANUAL_BRIDGE_SYSTEM_PROMPT,
        "gcc_mena_ar": GCC_MENA_AR_SYSTEM_PROMPT,
        "gcc_mena_en": GCC_MENA_EN_SYSTEM_PROMPT,
        "ofm": VLAD_SONNET_SYSTEM_PROMPT,
        "b2b_legacy": VLAD_SONNET_SYSTEM_PROMPT,
    }
    base_prompt = prompt_map.get(profile, VLAD_SONNET_SYSTEM_PROMPT)
    override = ""
    if custom:
        override = sanitize_copy_text(
            str(custom.get("system_prompt") or custom.get("prompt_override") or custom.get("llm_prompt") or "")
        )
    if override:
        return f"{base_prompt}\n\nAdditional campaign instructions:\n{override}"
    return base_prompt


def _validate_and_assemble_llm_step1(
    *,
    profile: str,
    lang: Literal["en", "ru", "ar"],
    lead: Mapping[str, Any],
    brand: str,
    obj: Mapping[str, Any],
    prov: Literal["telegram", "whatsapp"],
    showcase: str,
    custom: Mapping[str, Any],
) -> tuple[str, str, bool]:
    """Validate LLM output object for profile; returns (step1_text, audience, used_llm)."""
    aud = str(obj.get("audience") or "").strip().lower()
    if aud not in VALID_AUDIENCES:
        aud = infer_lead_audience(
            category=str(lead.get("category") or ""),
            company=brand or str(lead.get("company") or ""),
            their_angle=str(lead.get("their_angle") or ""),
            site=str(lead.get("website") or ""),
        )

    if profile in ("b2b_legacy", "ofm", "whale_mass"):
        pain = sanitize_copy_text(re.sub(r"\s*[—–]\s*", ": ", str(obj.get("pain") or "")))
        pitch = sanitize_copy_text(re.sub(r"\s*[—–]\s*", ": ", str(obj.get("pitch") or "")))
        pain = re.sub(r"\s*\(generated\)\s*", "", pain, flags=re.I).strip()
        pitch = re.sub(r"\s*\(generated\)\s*", "", pitch, flags=re.I).strip()

        if profile == "whale_mass":
            source = str(lead.get("source") or lead.get("lead_source") or "").strip().lower()
            pool_usd = lead.get("pool_usd") if lead.get("pool_usd") is not None else lead.get("bounty_usd")
            pool_int = parse_pool_usd_value(pool_usd)
            if source == "whop_content_rewards" and pool_int is not None and pool_int >= 5000:
                if "content rewards" not in pain.lower() or f"{pool_int:,}" not in pain:
                    pain = whop_content_rewards_hook(brand=brand, pool_usd=pool_int)

            valid_whale_llm = (
                bool(pain)
                and bool(pitch)
                and "183.5" in pitch
                and "softugc" in pitch.lower()
                and not _REVSHARE_CPA_RE.search(pitch)
                and not _REVSHARE_CPA_RE.search(pain)
                and not _CYRILLIC_RE.search(pain + " " + pitch)
                and not _PLACEHOLDER_RE.search(pain + " " + pitch)
            )
            if valid_whale_llm:
                p_low = pitch.lower()
                has_scale = (
                    "owned account network" in p_low
                    and ("1 500+" in p_low or "1,500+" in p_low)
                    and ("13-40x" in p_low or "13 to 40x" in p_low)
                )
                effective_pitch = pitch if has_scale else WHALE_PITCH_TEXT
                target_brand = brand or "your brand"
                s1 = f"Hey,\n\n{pain}\n\n{effective_pitch}\n\n{WHALE_CTA_TEMPLATE.format(brand=target_brand)}"
                return sanitize_copy_text(s1), aud, True
        else:
            valid_legacy = (
                bool(pain)
                and bool(pitch)
                and "183.5" in pitch
                and "softugc" in pitch.lower()
                and not _REVSHARE_CPA_RE.search(pitch)
                and not _REVSHARE_CPA_RE.search(pain)
                and not _CYRILLIC_RE.search(pain + " " + pitch)
                and not _PLACEHOLDER_RE.search(pain + " " + pitch)
            )
            if valid_legacy:
                s1 = f"Hey,\n\n{pain}\n\n{pitch}\n\n{START_OFFER_TEXT}"
                return sanitize_copy_text(s1), aud, True
    else:
        raw_s1 = sanitize_copy_text(re.sub(r"\s*[—–]\s*", ", ", str(obj.get("step1_text") or obj.get("text") or "")))
        ok_lang, _ = check_copy_language(raw_s1, lang)
        if (
            raw_s1
            and ok_lang
            and not _PLACEHOLDER_RE.search(raw_s1)
            and not _GENERIC_OR_BAD_DRAFT_RE.search(raw_s1)
        ):
            if profile == "social_manual_bridge":
                one_line = " ".join(raw_s1.splitlines()).strip()
                low_line = one_line.lower()
                if "whatsapp" in low_line and "telegram" in low_line:
                    return one_line, aud, True
            elif profile in ("vacancy_ru", "vacancy_en"):
                if showcase in raw_s1 and ("$80" not in raw_s1):
                    return raw_s1, aud, True
            elif profile == "ru_expert":
                if not re.search(r"(?:100|200|300)\s*[kк]\s*₽", raw_s1, re.I):
                    return raw_s1, aud, True
            elif profile in ("gcc_mena_ar", "gcc_mena_en"):
                expected_offer = _infer_gcc_offer_model(lead)
                has_retainer_num = bool(re.search(r"(?:1[.,]5\s*k|1,?500|1[.,]2\s*k|1,?200)", raw_s1, re.I))
                has_start_offer = bool(re.search(r"(?:2[.,]?000|\$2\s*k)", raw_s1, re.I)) and not _REVSHARE_CPA_RE.search(raw_s1)
                offer_ok = has_retainer_num if expected_offer == "fix_retainer" else has_start_offer
                demo_ok = (
                    ("فيديوهات تجريبية" in raw_s1 or "تجريبية" in raw_s1 or "أمثلة" in raw_s1)
                    if profile == "gcc_mena_ar"
                    else ("demo" in raw_s1.lower() or "example" in raw_s1.lower())
                )
                if offer_ok and demo_ok and "183.5" in raw_s1 and "softugc" in raw_s1.lower():
                    return raw_s1, aud, True
            elif profile == "whale_egobreak":
                if (
                    "softugc" not in raw_s1.lower()
                    and "183.5" not in raw_s1
                    and not _REVSHARE_CPA_RE.search(raw_s1)
                    and not has_needy_language(raw_s1)
                    and "?" in raw_s1
                ):
                    return raw_s1, aud, True

    seq = build_outreach_sequence(
        lead,
        copy_profile=profile,
        language=lang,
        provider=prov,
        custom_step_templates=custom,
        showcase_url=showcase,
        use_llm=False,
    )
    return seq.step1_text, seq.audience, False


def generate_vlad_sonnet_batch(
    leads: list[dict],
    *,
    model: str = "claude-sonnet-5",
    timeout: int = 90,
    copy_profile: str = "",
    segment: str = "",
    language: str = "",
    provider: str = "telegram",
    custom_step_templates: dict[str, Any] | str | None = None,
    llm_post_fn: Callable[..., Any] | None = None,
) -> list[dict[str, str]]:
    """Generate individualized Step 1 + Step 2 {audience} via claude-sonnet-5 with deterministic fallback."""
    if not leads:
        return []

    prov = normalize_provider(provider)
    custom = _parse_custom_step_templates(custom_step_templates)

    resolved_profiles: list[str] = []
    resolved_langs: list[Literal["en", "ru", "ar"]] = []
    brands: list[str] = []
    showcases: list[str] = []

    for l in leads:
        req_lang = (language or "").strip().lower() or None
        lead_lang = str(l.get("language") or l.get("language_hint") or "").strip().lower() or None
        prof = resolve_copy_profile(
            copy_profile or l.get("copy_profile"),
            segment=segment or l.get("segment"),
            language=req_lang or lead_lang,
            source=str(l.get("source") or l.get("lead_source") or ""),
            default_profile="b2b_legacy",
        )
        lang = resolve_profile_language(prof, req_lang or lead_lang, lead=l)
        allow_cyr = lang == "ru"
        allow_ar = lang == "ar"
        raw_comp = str(l.get("company") or l.get("project") or l.get("name") or "").strip()
        site = str(l.get("website") or l.get("project_url") or l.get("site") or "").strip()
        angle = str(l.get("their_angle") or l.get("one_liner") or "").strip()
        brand = clean_brand_name(
            raw_comp,
            site=site,
            their_angle=angle,
            allow_cyrillic=allow_cyr,
            allow_arabic=allow_ar,
        )
        resolved_profiles.append(prof)
        resolved_langs.append(lang)
        brands.append(brand)
        showcases.append(_resolve_showcase_url(custom=custom, lead=l))

    groups: dict[tuple[str, Literal["en", "ru", "ar"]], list[int]] = {}
    for idx, (prof, lang) in enumerate(zip(resolved_profiles, resolved_langs)):
        groups.setdefault((prof, lang), []).append(idx)

    by_idx_obj: dict[int, dict[str, Any]] = {}
    for (prof, lang), idxs in groups.items():
        items = []
        for idx in idxs:
            l = leads[idx]
            angle = str(l.get("their_angle") or l.get("what_they_do") or l.get("one_liner") or "").strip()
            site = str(l.get("website") or l.get("project_url") or l.get("site") or "").strip()
            items.append(
                {
                    "i": idx,
                    "brand": brands[idx],
                    "language": lang,
                    "category": str(l.get("category") or "").strip(),
                    "website": site,
                    "what_they_do": angle[:600],
                    "source": str(l.get("source") or l.get("lead_source") or "").strip(),
                    "pool_usd": l.get("pool_usd"),
                    "role": str(l.get("role") or l.get("title") or "").strip(),
                    "showcase_url": showcases[idx],
                }
            )
        sys_prompt = _system_prompt_for_profile(prof, custom=custom)
        parsed = _post_chat_completions(
            system_prompt=sys_prompt,
            user_items=items,
            model=model,
            timeout=timeout,
            llm_post_fn=llm_post_fn,
        )
        for obj in parsed:
            if "i" in obj:
                try:
                    by_idx_obj[int(obj["i"])] = obj
                except (TypeError, ValueError):
                    continue

    out: list[dict[str, str]] = []
    for idx, l in enumerate(leads):
        prof = resolved_profiles[idx]
        lang = resolved_langs[idx]
        obj = by_idx_obj.get(idx) or {}
        step1_text, aud, _ = _validate_and_assemble_llm_step1(
            profile=prof,
            lang=lang,
            lead=l,
            brand=brands[idx],
            obj=obj,
            prov=prov,
            showcase=showcases[idx],
            custom=custom,
        )
        # Re-apply custom step1 override if explicitly provided in custom_step_templates
        ov1, _, _ = _extract_step_override(custom, 1)
        if ov1 is not None:
            seq = build_outreach_sequence(
                l,
                copy_profile=prof,
                language=lang,
                provider=prov,
                custom_step_templates=custom,
                showcase_url=showcases[idx],
                use_llm=False,
            )
            step1_text = seq.step1_text
            aud = seq.audience
        out.append({"step1_text": step1_text, "audience": aud})
    return out


def generate_outreach_copy_batch(
    leads: list[Mapping[str, Any]],
    *,
    copy_profile: str | None = None,
    segment: str | None = None,
    language: str | None = None,
    provider: str = "telegram",
    custom_step_templates: dict[str, Any] | str | None = None,
    showcase_url: str = "",
    use_llm: bool = True,
    model: str = "claude-sonnet-5",
    timeout: int = 90,
    llm_post_fn: Callable[..., Any] | None = None,
) -> list[dict[str, Any]]:
    """Generate full multi-step outreach sequences (deterministic + optional LLM personalization) for any profile."""
    if not leads:
        return []

    prov = normalize_provider(provider)
    custom = _parse_custom_step_templates(custom_step_templates)
    try:
        from leadgen.relay_route import has_llm_api_key
    except ImportError:
        from relay_route import has_llm_api_key  # type: ignore[no-redef]
    can_call_llm = bool(use_llm and (llm_post_fn is not None or has_llm_api_key()))

    llm_by_idx: dict[int, dict[str, str]] = {}
    if can_call_llm:
        try:
            llm_rows = generate_vlad_sonnet_batch(
                [dict(l) for l in leads],
                model=model,
                timeout=timeout,
                copy_profile=copy_profile or "",
                segment=segment or "",
                language=language or "",
                provider=prov,
                custom_step_templates=custom,
                llm_post_fn=llm_post_fn,
            )
            for idx, r in enumerate(llm_rows):
                llm_by_idx[idx] = r
        except Exception:
            llm_by_idx = {}

    results: list[dict[str, Any]] = []
    for idx, lead in enumerate(leads):
        seq = build_outreach_sequence(
            lead,
            copy_profile=copy_profile,
            segment=segment,
            language=language,
            provider=prov,
            custom_step_templates=custom,
            showcase_url=showcase_url,
            use_llm=bool(llm_by_idx.get(idx)),
            llm_result=llm_by_idx.get(idx),
        )
        results.append(seq.to_dict())
    return results


def build_ofm_vlad_copy_batch(rows: list[dict]) -> list[dict]:
    """Build Vlad's canonical 3-step English SoftUGC sequence for OFM agencies/buyers."""
    try:
        from app.runtime_config import should_allow_auto_sonnet as _allow_auto_sonnet

        sonnet_ok = _allow_auto_sonnet()
    except ImportError:
        sonnet_ok = (
            os.environ.get("CRMTG_VPS_RUNTIME") == "1"
            or os.environ.get("CRMTG_EPHEMERAL_RUNTIME") != "1"
            or os.environ.get("CRMTG_AUTO_SONNET") == "1"
        )
    try:
        from leadgen.relay_route import has_llm_api_key
    except ImportError:
        from relay_route import has_llm_api_key  # type: ignore[no-redef]
    allow_sonnet = has_llm_api_key() and sonnet_ok

    ofm_fallback_step1 = (
        "Hey,\n\n"
        "Saw you're scaling creators and recruiting VAs for IG and X traffic. "
        "Hiring and warming manual accounts takes weeks, burns budget, and still hits shadowbans before steady volume kicks in.\n\n"
        f"{SOFTUGC_PITCH_TEXT}\n\n"
        f"{START_OFFER_TEXT}"
    )

    sonnet_payloads: list[dict] = []
    for r in rows:
        channels_txt = ", ".join(str(c) for c in (r.get("channels") or []) if str(c).strip())
        sig = str(r.get("signal_summary") or "").strip()
        sample = str(r.get("sample_message") or r.get("their_angle") or "").strip()
        raw_comp = str(r.get("company") or r.get("project") or "").strip()
        person_name = str(r.get("name") or "").strip()
        if (
            raw_comp.lower()
            in {
                "ofm",
                "ofm agency",
                "franceofm",
                "ofmfrancenetwork",
                "networkofm",
                "mofmnetwork",
                "redditworldofm",
                "aimodelnetwork",
                "adultdeskai",
            }
            or (person_name and raw_comp.casefold() == person_name.casefold())
            or any(ord(ch) >= 0x2600 for ch in raw_comp)
        ):
            raw_comp = ""
        angle_parts = [p for p in (sig, channels_txt and f"Channels: {channels_txt}", sample[:420]) if p]
        sonnet_payloads.append(
            {
                "company": raw_comp,
                "name": str(r.get("name") or "").strip(),
                "website": str(r.get("project_url") or r.get("url") or "").strip(),
                "category": "OFM Agency",
                "their_angle": " | ".join(angle_parts)
                or "OFM agency scaling Instagram and X creator traffic via VAs",
                "source": str(r.get("source") or "ofm_tg"),
            }
        )

    sonnet_results: list[dict[str, str]] = [{} for _ in rows]
    if allow_sonnet and sonnet_payloads:
        chunks = [
            (list(range(start, min(start + 15, len(sonnet_payloads)))), sonnet_payloads[start : start + 15])
            for start in range(0, len(sonnet_payloads), 15)
        ]
        if len(chunks) > 1:
            with ThreadPoolExecutor(max_workers=min(3, len(chunks))) as pool:
                futs = [
                    (idxs, pool.submit(generate_vlad_sonnet_batch, chunk_p, model="claude-sonnet-5"))
                    for idxs, chunk_p in chunks
                ]
                for idxs, fut in futs:
                    try:
                        gen_list = fut.result()
                    except Exception:
                        gen_list = []
                    for i, gen_obj in zip(idxs, gen_list):
                        if isinstance(gen_obj, dict):
                            sonnet_results[i] = gen_obj
        else:
            try:
                gen_list = generate_vlad_sonnet_batch(chunks[0][1], model="claude-sonnet-5")
            except Exception:
                gen_list = []
            for i, gen_obj in zip(chunks[0][0], gen_list):
                if isinstance(gen_obj, dict):
                    sonnet_results[i] = gen_obj

    out: list[dict] = []
    for r, pay, gen_obj in zip(rows, sonnet_payloads, sonnet_results):
        s1 = str(gen_obj.get("step1_text") or "").strip()
        aud = str(gen_obj.get("audience") or "").strip().lower()
        if aud not in VALID_AUDIENCES:
            aud = "buyers"
        if (
            not s1
            or "SoftUGC" not in s1
            or START_OFFER_TEXT not in s1
            or _REVSHARE_CPA_RE.search(s1)
            or "Came across your project." in s1
        ):
            s1 = ofm_fallback_step1
        s1 = re.sub(r"\bCreatorOS\b", "SoftUGC", s1, flags=re.I)
        f1 = followup_one(
            str(pay.get("company") or "").strip() or "your agency",
            str(pay.get("their_angle") or ""),
            audience=aud,
            category="OFM",
            site=str(pay.get("website") or ""),
        )
        out.append(
            {
                "first_touch": s1,
                "step1_text": s1,
                "hook": s1,
                "audience": aud,
                "followup_1": f1,
                "step2_text": f1,
                "followup_2": VLAD_STEP3_TEXT,
                "step3_text": VLAD_STEP3_TEXT,
            }
        )
    return out


def build_reverse_bridge_draft(
    lead: Mapping[str, Any],
    *,
    tg_handle: str = "",
) -> dict[str, str]:
    """Build tailored WhatsApp and Email reverse-bridge drafts pointing non-TG whales to Telegram."""
    raw_comp = str(lead.get("company") or lead.get("project") or lead.get("brand") or "").strip()
    raw_name = str(lead.get("name") or lead.get("founder_name") or "").strip()
    site = str(lead.get("website") or lead.get("project_url") or lead.get("site") or lead.get("url") or "").strip()
    angle = str(
        lead.get("their_angle")
        or lead.get("what_they_do")
        or lead.get("one_liner")
        or lead.get("note")
        or ""
    ).strip()
    category = str(lead.get("category") or lead.get("niche") or "").strip()
    source = str(lead.get("lead_source") or lead.get("source") or "").strip()
    pool_usd = lead.get("pool_usd") if lead.get("pool_usd") is not None else lead.get("bounty_usd")

    brand = clean_brand_name(raw_comp or raw_name, site=site, their_angle=angle)
    first_name = _extract_personal_first_name(raw_name, brand)
    whop_hook = (
        whop_content_rewards_hook(brand=brand, pool_usd=pool_usd)
        if source.lower() == "whop_content_rewards"
        else ""
    )
    pain_para = whop_hook or _infer_subniche_pain(
        brand=brand,
        category=category,
        their_angle=angle,
        source=source,
    )
    pain_para = sanitize_copy_text(re.sub(r"\s*[—–]\s*", ", ", pain_para))
    offer = sanitize_copy_text(render_whale_offer(brand))

    clean_handle = normalize_tg_handle(tg_handle, strict=False)
    tg_link = f"https://t.me/{clean_handle}" if clean_handle else ""

    wa_greeting = f"Hey {first_name}," if first_name else "Hey,"
    email_greeting = f"Hi {first_name}," if first_name else "Hi,"
    target = brand or "your brand"

    if tg_link:
        wa_bridge = f"You can also check our demo showcase & ping me directly on Telegram: {tg_link}"
        email_bridge = (
            f"Feel free to reply here or message me directly on Telegram ({tg_link}) "
            "and I will send over 3 demo reels."
        )
    else:
        wa_bridge = "Happy to drop the demo reels here or connect via SoftUGC Telegram if easier."
        email_bridge = (
            "Feel free to reply here or reach us via SoftUGC Telegram "
            "and I will send over 3 demo reels."
        )

    whatsapp_draft = sanitize_copy_text(f"{wa_greeting}\n\n{pain_para}\n\n{offer}\n\n{wa_bridge}")
    email_subject = sanitize_copy_text(f"3 demo AI UGC reels for {target}")
    email_body = sanitize_copy_text(f"{email_greeting}\n\n{pain_para}\n\n{offer}\n\n{email_bridge}")

    return {
        "whatsapp_draft": whatsapp_draft,
        "email_subject": email_subject,
        "email_body": email_body,
        "tg_link": tg_link,
    }


def big_client_offer() -> str:
    """Team note only. Do not paste this into a lead message."""
    return (
        "Текст для команды, не для отправки лиду. В рассылку это не ставить.\n"
        "Для кого: крупные — Roblox-подобные, лейблы, GTA.\n"
        "Что: клиппинг и AI UGC.\n"
        "Оплата за результат.\n"
        "Доказательство: кейс Roblox. Цифры вписывает Влад, миллионы не выдумывать."
    )
