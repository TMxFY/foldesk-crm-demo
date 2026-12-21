#!/usr/bin/env python3
"""Single Source of Truth (SSOT) for SoftUGC v3 outbound copy, LLM prompts, and validators.

Approved SoftUGC v3 positioning (2026-12-11):
  - Core model: "Pay for views, not videos" + "Clipping needs footage. We don't."
  - Geo wording: strictly "Tier-1" without percentages (never "50%+ US", never "50-60%").
  - Pricing:
      Test:   500K views / 30 days -> $1,500 one-time ($3.00 CPM)
      Growth: 2M views/mo -> $5,000/mo ($2.50 CPM)
      Scale:  5M views/mo -> $10,000/mo ($2.00 CPM)
      Guarantee: free over-delivery first, then proportional refund ($3.00/$2.50/$2.00 per 1K missed) -> Step 3 only.
  - Real cases:
      XPLabs:      8M views / 90d -> 75K clicks, 9,800 installs, 2,000 wallets
      Kurilo Cars: 5M views / 40d -> 10K clicks, 13 buyers
      Animus:      700K views / 30d -> 1,200 clicks, 36 buyers
  - Cadence: strictly 3 touches (Step 1 day 0 -> Step 2 +72h -> Step 3 +96h [day +6..7]).
  - Strict bans: zero em-dashes (—), zero double-hyphens (--), zero URLs in cold copy,
    zero "refund" in Step 1, zero "3 free/demo reels", zero fake flattery, zero weak-organic criticism,
    and 100% formal "вы" in Russian.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
import http.client
import inspect
import json
import logging
import re
from typing import Any, Literal
import unicodedata
import urllib.error

try:
    from leadgen.greeting_names import (
        LATIN_TO_CYRILLIC_FIRST_NAMES,
        _KNOWN_HUMAN_FIRST_NAMES,
        _NON_PERSON_TOKENS,
        has_latin_name_in_ru_greeting,
        has_non_person_greeting_name,
        resolve_greeting_first_name,
        validate_greeting,
    )
    from leadgen.lead_helpers import fix_utf8_mojibake, select_outreach_branch
    from leadgen.relay_route import chat_with_model
except ImportError:
    from greeting_names import (  # type: ignore[no-redef]
        LATIN_TO_CYRILLIC_FIRST_NAMES,
        _KNOWN_HUMAN_FIRST_NAMES,
        _NON_PERSON_TOKENS,
        has_latin_name_in_ru_greeting,
        has_non_person_greeting_name,
        resolve_greeting_first_name,
        validate_greeting,
    )
    from lead_helpers import fix_utf8_mojibake, select_outreach_branch  # type: ignore[no-redef]
    from relay_route import chat_with_model  # type: ignore[no-redef]

logger = logging.getLogger("leadgen.softugc_v3_copy")

SOFTUGC_V3_STEP_DELAYS: tuple[int, int, int] = (0, 72, 96)

_LEGACY_BRAND_RE = re.compile(r"\bCreator\s*OS\b", re.I)
_REVSHARE_CPA_RE = re.compile(r"\b(?:rev[- ]?share|revenue[- ]?share|cpa)\b", re.I)
_URL_IN_COPY_RE = re.compile(r"(?:https?://|www\.|t\.me/|telegram\.me/)", re.I)
_STEP1_REFUND_RE = re.compile(
    r"\b(?:refund|refunds|money[- ]?back)\b|рефанд|возврат\w*|верн[её]м\s+деньги",
    re.I,
)
_STEP1_FREE_DEMO_RE = re.compile(
    r"(?:"
    r"\b3\s+(?:quick\s+|custom\s+|free\s+)?(?:demo\s+)?(?:reels|videos|samples)\b|"
    r"\bfree\s+(?:demo|sample|custom)\s+(?:reels|videos)\b|"
    r"(?<![А-Яа-яЁё0-9])3\s+(?:коротких\s+|бесплатных\s+|демо[- ]?)?(?:примера|ролика|видео|сэмпла)|"
    r"бесплатн\w*\s+(?:демо|ролик\w*|пример\w*|видео)|"
    r"тестов(?:ые|ых)\s+ролик"
    r")",
    re.I,
)
_FORBIDDEN_CLICHE_RE = re.compile(
    r"(?:"
    r"\blove\s+how\b|"
    r"\bhope\s+this\s+finds\s+you\s+well\b|"
    r"\bhope\s+you(?:'re|\s+are)\s+doing\s+(?:well|great)\b|"
    r"\byour\s+organic\s+(?:looks|is)\s+(?:pretty\s+)?thin\b|"
    r"\bdoing\s+me\s+dirty\b|"
    r"\b50\s*%\s*\+\s*US\b|"
    r"\b50\s*[-–]\s*60\s*%|"
    r"доброго\s+времени\s+суток|"
    r"меня\s+зовут\b|"
    r"слаб(?:ая|ой|ую)\s+органик|"
    r"надеюсь,?\s+у\s+(?:вас|тебя)\s+вс[её]\s+хорошо|"
    r"183\.5\s*M"
    r")",
    re.I,
)
_INSUFFICIENT_INFO_RE = re.compile(
    r"(?:not\s+enough\s+information|недостаточно\s+данных|как\s+ии|as\s+an\s+ai)",
    re.I,
)
_WEAK_EN_CTA_RE = re.compile(
    r"(?:"
    r"\bworth\s+exploring\b|"
    r"\bopen\s+to\s+a\s+quick\s+look\b|"
    r"\bworth\s+a\s+quick\s+look\b|"
    r"\bopen\s+to\s+exploring(?:\s+(?:it|this))?\b|"
    r"\bworth\s+seeing\s+how\s+this\s+plugs(?:\s+in|\s+into)?\b|"
    r"\bworth\s+a\s+quick\s+chat\b|"
    r"\bopen\s+to\s+a\s+quick\s+chat\b|"
    r"\binterested\s+in\s+learning\s+more\b"
    r")",
    re.I,
)
_WEAK_RU_CTA_RE = re.compile(
    r"(?:"
    r"интересно\s+обсудить(?:\s+такой\s+формат)?|"
    r"рассказать\s+подробнее|"
    r"скинуть\s+детали|"
    r"(?<=[.!?\s])интересно\?\s*$"
    r")",
    re.I,
)
_RU_FORBIDDEN_COPY_RE = re.compile(
    r"(?:"
    r"meta\s*pixel|пиксел\w*|ретаргетинг\w*|ретаргет\w*|клиппер\w*|клиппинг\w*|"
    r"накладываем\s+[^\n.!?]{0,60}поверх"
    r")",
    re.I,
)
_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_NEUTRAL_TECH_TOKENS_RE = re.compile(
    r"\b(?:SoftUGC|AI|UGC|Tier-?1|white[- ]?label|Meta|Pixel|Ad\s+Library|TikTok|Reels|Shorts|Instagram|YouTube|"
    r"App\s+Store|Google\s+Play|CPM|CTR|KPI|ROI|B2B|D2C|SaaS|App|Web3|TG|USD|XPLabs|Animus|Kurilo|Cars)\b",
    re.I,
)
_HANDLE_OR_EMAIL_RE = re.compile(
    r"(?:[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|(?<![A-Za-z0-9_])@[A-Za-zА-Яа-яЁё0-9_]{2,})",
    re.I,
)
_CONTACT_OR_BOT_LEAK_RE = re.compile(
    r"(?:(?<![А-Яа-яЁёA-Za-z])почта\s*(?::|\s+\S+@\S+)|(?<![A-Za-z])e-?mail\s*(?::|\s+\S+@\S+)|\bactive\s+meta\s+video\s+ads\b|(?<![A-Za-z0-9_./])/(?:start|menu|help|support|buy|subscribe|catalog|price|faq|bot|pay|app)\b)",
    re.I,
)
_LEGACY_V2_PITCH_RE = re.compile(
    r"(?:183[.,]5\s*(?:M|млн)|\b1[03]\s*(?:to|[-–])\s*40\s*x\b|в\s+1[03]\s*[-–]\s*40\s*раз|\b1[\s,]?500\+?\s*(?:reels|ролик|публикац)|\bstandard\s+clippers\b|\b500K\s*[-–]\s*2M\s+reach\b|\bdoing\s+me\s+dirty\b|\b50\s*%\s*\+\s*US\b|\brev[- ]?share\b)",
    re.I,
)
_LEGACY_3_DEMO_RE = re.compile(r"\b3\s+(?:quick\s+|custom\s+|free\s+)?demo\s+reels\b", re.I)
_DOSSIER_URL_STRIP_RE = re.compile(r"(?:https?://\S+|www\.\S+|t\.me/\S+|telegram\.me/\S+)", re.I)
_DOSSIER_EMAIL_STRIP_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", re.I)
_DOSSIER_HANDLE_STRIP_RE = re.compile(r"(?<![A-Za-z0-9_])@[A-Za-zА-Яа-яЁё0-9_]+", re.I)
_DOSSIER_CONTACT_LABEL_RE = re.compile(
    r"(?:почта|e-?mail|контакт[ы]?|связь|сотрудничество|пиши(?:те)?|вопросы?|admin|bot\s+linki|sayt|savollar|yangiliklar)\s*:?",
    re.I,
)
_DOSSIER_BOT_CMD_RE = re.compile(r"(?<![A-Za-z0-9_./])/[a-zA-Z][a-zA-Z0-9_]{1,24}\b")
_DOSSIER_META_ADS_PREFIX_RE = re.compile(r"\bactive\s+meta\s+video\s+ads\b(?:\s*\([^)]*\))?\s*:?", re.I)
_DOSSIER_EMOJI_RE = re.compile(r"[\U00010000-\U0010ffff\u2600-\u27bf\ufe0e\ufe0f\u200d]", flags=re.UNICODE)
_DOSSIER_JUNK_PHRASE_RE = re.compile(
    r"(?:"
    r"\b(?:ceo|founder|co-founder|cto|cmo|coo|cfo|head\s+of|vp\s+of|director|manager|owner|admin)\b|"
    r"\b(?:have\s+an\s+issue|send\s+us\s+a\s+message|dm\s+(?:me|us|for)|message\s+(?:me|us)|contact\s+(?:us|me))\b|"
    r"сразу\s+пишите|управление\s+подпиской|по\s+команде|в\s+боте|в\s+лс|по\s+вопросам|связь\s+в|сотрудничеств|"
    r"почта|e-?mail|active\s+meta\s+video\s+ads"
    r")",
    re.I,
)
_DASH_REPL_RE = re.compile(r"\s*(?:—|--+)\s*|\s+–\s+")

# Strict RU informal "ты" patterns with Cyrillic word boundaries (zero false positives on substrings)
_RU_INFORMAL_WORDS: tuple[str, ...] = (
    "ты",
    "тебя",
    "тебе",
    "тобой",
    "тобою",
    "твой",
    "твоя",
    "твоё",
    "твое",
    "твои",
    "твоего",
    "твоей",
    "твоему",
    "твоим",
    "твоих",
    "твоими",
    "твою",
    "твоём",
    "твоем",
    "можешь",
    "хочешь",
    "крутишь",
    "льёшь",
    "льешь",
    "ведёшь",
    "ведешь",
    "делаешь",
    "развиваешь",
    "используешь",
    "продаёшь",
    "продаешь",
    "запускаешь",
    "гонишь",
    "тестируешь",
    "снимаешь",
    "платишь",
    "видишь",
    "смотришь",
    "знаешь",
    "думаешь",
    "подскажи",
    "посмотри",
    "скажи",
    "напиши",
    "скинь",
    "глянь",
)
_RU_INFORMAL_VY_RE = re.compile(
    r"(?<![А-Яа-яЁёA-Za-z0-9_])(?:"
    + "|".join(re.escape(w) for w in _RU_INFORMAL_WORDS)
    + r")(?![А-Яа-яЁёA-Za-z0-9_])",
    re.I,
)

POST_REPLY_PLAYBOOK: dict[str, dict[str, str]] = {
    "en": {
        "yes_interested": (
            "Send a 60-sec Loom or clean screenshot of a live client dashboard (Tier-1 audience) "
            "+ 1 line linking directly to their dossier angle + offer 2 time slots for a 15-min call "
            "(fallback link: https://cal.com/timorlenok/softugc)."
        ),
        "how_much": (
            "Never hide pricing: share Test $1,500 (500K views / 30d, $3.00 CPM) | "
            "Growth $5,000/mo (2M views, $2.50 CPM) | Scale $10,000/mo (5M views, $2.00 CPM) "
            "+ close for a 15-min call."
        ),
        "silent_48h": (
            "Send 1 soft bump offering to drop 2 existing portfolio reels matching their niche "
            "(never custom free reels)."
        ),
    },
    "ru": {
        "yes_interested": (
            "В течение 15-60 мин отправить 60-сек Loom или скрин живого клиентского дашборда "
            "(Tier-1 аудитория) + 1 строку привязки из досье + 2 слота на 15-мин созвон "
            "(запасная ссылка: https://cal.com/timorlenok/softugc)."
        ),
        "how_much": (
            "Цену не прятать: сразу дать вилку Test $1,500 (500K просмотров / 30 дн, $3.00 CPM) | "
            "Growth $5,000/мес (2M просмотров, $2.50 CPM) | Scale $10,000/мес (5M просмотров, $2.00 CPM) "
            "+ закрыть на 15-мин созвон."
        ),
        "silent_48h": (
            "1 мягкий пинг с предложением скинуть 2 готовых ролика из портфолио под их нишу "
            "(без кастомных бесплатных роликов)."
        ),
    },
}


def sanitize_v3_copy_text(text: str) -> str:
    """Eliminate em/en/double dashes, legacy brand tokens, and normalize spacing."""
    s = _LEGACY_BRAND_RE.sub("SoftUGC", str(text or ""))
    s = s.replace("\u2028", "\n").replace("\r\n", "\n")
    s = _DASH_REPL_RE.sub(", ", s)
    s = re.sub(r"[ \t]+([,.;?!])", r"\1", s)
    s = re.sub(r"([,;:])\s*,+", r"\1", s)
    s = re.sub(r"([.!?])\s*,", r"\1", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return "\n".join(line.strip() for line in s.split("\n")).strip()


def validate_ru_formal_vy(text: str) -> tuple[bool, str]:
    """Reject any informal Russian 'ты/твой/тебе/можешь' forms while allowing formal 'вы'."""
    m = _RU_INFORMAL_VY_RE.search(str(text or ""))
    if m:
        return False, f"informal RU 'ты'-form detected ({m.group(0)!r}); strictly use formal 'вы'"
    return True, ""


def _check_v3_language(text: str, lang: Literal["ru", "en"]) -> tuple[bool, str]:
    s = str(text or "").strip()
    if not s:
        return False, "empty"
    if lang == "en":
        if _CYRILLIC_RE.search(s):
            return False, "Language mismatch: Cyrillic characters are forbidden in EN copy"
        if not _LATIN_RE.search(s):
            return False, "Language mismatch: English copy must contain Latin characters"
        return True, ""
    if lang == "ru":
        cleaned = _NEUTRAL_TECH_TOKENS_RE.sub(" ", s)
        cleaned = re.sub(r"\b[a-z0-9.-]+\.[a-z]{2,}\b", " ", cleaned, flags=re.I)
        cyr = len(_CYRILLIC_RE.findall(cleaned))
        lat = len(_LATIN_RE.findall(cleaned))
        if cyr < 12 or cyr < lat:
            return False, f"Language mismatch: Russian copy requires dominant Cyrillic (cyr={cyr}, lat={lat})"
        return True, ""
    return False, f"Unsupported language: {lang!r}"


_GENERIC_COMPANY_NAMES_RE = re.compile(
    r"^(?:главная|о\s+компании|о\s+нас|контакты|каталог|home|index|welcome|about|catalog|"
    r"your\s+(?:brand|product|team|funnel|company|project)|вашего\s+проекта|ваших\s+клиентских\s+проектов)$",
    re.I,
)
_AGENCY_EXCLUDE_SAAS_RE = re.compile(
    r"\b(?:for\s+agenc(?:y|ies)|for\s+marketers|agency\s+owners?|для\s+агентств|агентствам)\b",
    re.I,
)
_AGENCY_DETECT_RE = re.compile(
    r"(?:"
    r"\b(?:marketing|digital|creative|performance|seo|smm|design|growth|ugc|content|ad|media|branding|pr|web|social)\s+(?:agency|studio)\b|"
    r"(?:рекламн\w*|маркетингов\w*|креативн\w*|диджитал|digital|продуктов\w*|pr|контент[- ]?)\s*агентств\w*|"
    r"агентств\w*\s+(?:маркетинг\w*|диджитал|исследован\w*|реклам\w*|креатив\w*|smm|performance|seo|geo|«[^»]+»)|"
    r"(?:креативн\w*|дизайн|брендинг|веб|web|ai|digital|продакшн)[- ]+студи\w*|"
    r"\bстуди\w+\b[^.!\n]{0,80}(?:креатив|дизайн|маркетинг|ai|брендинг|сайт|разработ|партн[её]р)|"
    r"\b(?:seo|geo)[/-]продвижен\w*|"
    r"(?:закрыва\w*\s+)?smm\s+и\s+performance(?:\s+для\s+клиент)?|"
    r"исследовани\w*,\s*дизайн\s+и\s+разработк"
    r")",
    re.I,
)
_RU_CIS_TLDS = (".ru", ".su", ".рф", ".by", ".kz", ".uz")
_RU_CIS_SOCIAL_HOSTS = frozenset(
    {"t.me", "telegram.me", "vk.com", "tenchat.ru", "dzen.ru", "vc.ru", "habr.com", "ok.ru"}
)


def _infer_buyer_type(
    lead: Mapping[str, Any],
    dossier: Mapping[str, Any] | None = None,
) -> str:
    explicit = str(lead.get("buyer_type") or "").strip().lower()
    if explicit == "agency":
        return "agency"
    d = dossier or (lead.get("dossier") if isinstance(lead.get("dossier"), Mapping) else {}) or {}
    site = d.get("site") if isinstance(d.get("site"), Mapping) else {}
    dom = str(site.get("domain") or "").strip().lower().removeprefix("www.")
    if not dom:
        for raw_u in (lead.get("website"), lead.get("url"), lead.get("lead_url")):
            s = str(raw_u or "").strip().lower()
            if s:
                dom = re.sub(r"^https?://(?:www\.)?", "", s).split("/", 1)[0].split(":", 1)[0]
                if dom:
                    break
    if dom and (dom.endswith(".agency") or "-agency." in dom or dom.startswith("agency.")):
        return "agency"
    blob = " | ".join(
        fix_utf8_mojibake(str(v or ""))
        for v in (
            lead.get("company"),
            site.get("hero_offer"),
            site.get("title"),
            site.get("meta_description"),
            lead.get("live_site_title"),
            lead.get("live_site_description"),
            lead.get("live_tg_bio"),
            lead.get("bio"),
            lead.get("their_angle"),
            lead.get("product_desc"),
        )
        if str(v or "").strip()
    )
    if blob and not _AGENCY_EXCLUDE_SAAS_RE.search(blob) and _AGENCY_DETECT_RE.search(blob):
        return "agency"
    return explicit or "buyer"


def _is_ru_intl_lead(
    lead: Mapping[str, Any],
    dossier: Mapping[str, Any] | None = None,
) -> bool:
    d = dossier or (lead.get("dossier") if isinstance(lead.get("dossier"), Mapping) else {}) or {}
    site = d.get("site") if isinstance(d.get("site"), Mapping) else {}
    meta = d.get("meta_ads") if isinstance(d.get("meta_ads"), Mapping) else {}
    dom = str(site.get("domain") or "").strip().lower().removeprefix("www.")
    if not dom:
        for raw_u in (lead.get("website"), lead.get("url"), lead.get("lead_url"), site.get("final_url")):
            s = str(raw_u or "").strip().lower()
            if s:
                dom = re.sub(r"^https?://(?:www\.)?", "", s).split("/", 1)[0].split(":", 1)[0]
                if dom:
                    break
    if not dom:
        return False
    if dom.endswith(_RU_CIS_TLDS) or any(
        dom == h or dom.endswith("." + h) for h in _RU_CIS_SOCIAL_HOSTS
    ):
        return False
    if int(meta.get("active_ads_count") or 0) > 0:
        return True
    site_blob = fix_utf8_mojibake(
        " ".join(str(site.get(k) or "") for k in ("hero_offer", "title", "meta_description"))
    ).strip()
    lat = len(_LATIN_RE.findall(site_blob))
    cyr = len(_CYRILLIC_RE.findall(site_blob))
    if lat >= 18 and cyr <= 4:
        return True
    if re.search(r"\b(?:usa|us\s+market|tier-?1|global|worldwide|europe|eu)\b", site_blob, re.I):
        return True
    return False


def _resolve_branch_for_lang(
    dossier: Mapping[str, Any],
    lang: Literal["ru", "en"],
    *,
    is_ru_intl: bool = False,
) -> str:
    if lang == "en":
        return select_outreach_branch(dossier) if dossier else "C"
    meta = dossier.get("meta_ads") if isinstance(dossier.get("meta_ads"), Mapping) else {}
    app_store = dossier.get("app_store") if isinstance(dossier.get("app_store"), Mapping) else {}
    if is_ru_intl and int(meta.get("active_ads_count") or 0) > 0:
        return "A"
    has_store = bool(
        int(app_store.get("rating_count") or 0) > 0
        or str(app_store.get("app_name") or "").strip()
        or str(app_store.get("store_url") or "").strip()
    )
    if has_store:
        return "B"
    return "C"


def _sanitize_dossier_hint(raw: str) -> str:
    """Strip URLs, emails, @handles, bot commands, contact labels, and raw Meta-ad prefixes from dossier hints."""
    s = fix_utf8_mojibake(str(raw or ""))
    s = _DOSSIER_URL_STRIP_RE.sub(" ", s)
    s = _DOSSIER_EMAIL_STRIP_RE.sub(" ", s)
    s = _DOSSIER_HANDLE_STRIP_RE.sub(" ", s)
    s = _DOSSIER_BOT_CMD_RE.sub(" ", s)
    s = _DOSSIER_CONTACT_LABEL_RE.sub(" ", s)
    s = _DOSSIER_META_ADS_PREFIX_RE.sub(" ", s)
    s = _DOSSIER_EMOJI_RE.sub(" ", s)
    s = re.sub(r"[·|•]+", " ", s)
    s = re.sub(r"\s*[,;:]\s*(?:[,;:]\s*)+", ", ", s)
    return re.sub(r"\s+", " ", s).strip(" ,;:-•·|")


def _clean_v3_detail_snippet(raw: str, *, lang: Literal["ru", "en"], brand: str) -> str:
    """Return a clean word-bounded product detail for v3 fallback copy, or empty string if noisy."""
    raw_s = fix_utf8_mojibake(str(raw or "")).strip()
    if not raw_s:
        return ""
    seg = raw_s.split("|", 1)[0].strip()
    if not seg or _DOSSIER_JUNK_PHRASE_RE.search(seg):
        return ""
    s = _sanitize_dossier_hint(seg)
    if not s or len(s) < 8:
        return ""
    if "@" in s or "/" in s or "http" in s.lower():
        return ""
    brand_low = str(brand or "").strip().casefold()
    if brand_low and (s.casefold() == brand_low or s.casefold() in brand_low):
        return ""
    if lang == "ru":
        if not validate_ru_formal_vy(s)[0]:
            return ""
        cyr = len(_CYRILLIC_RE.findall(s))
        lat = len(_LATIN_RE.findall(s))
        if cyr < 6 or lat > cyr:
            return ""
    else:
        if _CYRILLIC_RE.search(s) or len(_LATIN_RE.findall(s)) < 6:
            return ""
    if len(s) > 58:
        cut = s[:58]
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        s = cut.strip(" ,;:-.")
    s = s.rstrip(" ,;:-.")
    s = re.sub(
        r"\s+(?:и|в|с|к|по|на|для|от|из|о|об|который|которая|которые|чтобы|and|or|to|for|with|of|in|at|who|which|that|the|a|an|your|our|their)$",
        "",
        s,
        flags=re.I,
    ).strip(" ,;:-.")
    if len(s) < 8:
        return ""
    return s


_BRAND_ORG_MARKER_RE = re.compile(
    r"(?<![A-Za-zА-Яа-яЁё0-9])(?:"
    r"app|apps|ai|io|vc|lab|labs|studio|studios|agency|media|tech|soft|cloud|pay|finance|"
    r"crypto|defi|dao|protocol|network|games|gaming|digital|ventures|capital|global|pro|"
    r"crm|saas|ecom|store|shop|club|hub|design|auto|retail|box|bridge|scale|inc|llc|ltd|"
    r"corp|gmbh|plc|bv|group|team|bot|bots|production|productions|marketing|consulting|"
    r"advisory|partners|holdings|solutions|systems|services|service|clinic|school|academy|"
    r"exchange|wallet|cars|motors|travel|beauty|health|fitness|food|coffee|records|"
    r"music|films|video|reels|"
    r"ип|ооо|оао|зао|пао|ао|нко|"
    r"школа|бренд|студия|агентство|бюро|сервис|платформа|компания|группа|маркет|отдел|"
    r"клиника|завод|производство|онлайн|академия|клуб|сообщество|магазин|проект|канал|"
    r"блог|продакшн|продакшен|маркетинг|реклама|контент|дизайн|логистика|карго|финансы|"
    r"недвижимость|мебель|косметика|одежда|доставка|ремонт|трейд|авто|консалтинг|"
    r"партнер|партнёр|менеджмент|инвест|капитал|холдинг"
    r")(?![A-Za-zА-Яа-яЁё0-9])",
    re.I,
)

_CYRILLIC_HUMAN_FIRST_NAMES: frozenset[str] = frozenset(
    {
        "александр", "александра", "алексей", "алина", "алиса", "алёна", "алена",
        "анастасия", "анатолий", "андрей", "анна", "антон", "арина", "артём", "артем",
        "артур", "богдан", "борис", "вадим", "валентин", "валентина", "валерий",
        "валерия", "ваня", "варвара", "василий", "вася", "вера", "вероника", "вика",
        "виктор", "виктория", "виталий", "влад", "владимир", "владислав", "вова",
        "всеволод", "вячеслав", "галина", "гена", "геннадий", "георгий", "герман",
        "глеб", "гоша", "григорий", "гриша", "давид", "даниил", "данил", "данила",
        "дарина", "дарья", "даша", "денис", "диана", "дима", "дмитрий", "евгений",
        "евгения", "ева", "егор", "екатерина", "елена", "женя", "захар", "злата",
        "иван", "игорь", "илья", "инга", "инна", "ира", "ирина", "карина", "катя",
        "кира", "кирилл", "коля", "константин", "костя", "кристина", "ксения", "лада",
        "лариса", "лев", "лёва", "лева", "леонид", "лера", "лёша", "леша", "лида",
        "лидия", "лиза", "люба", "любовь", "людмила", "майя", "макс", "максим",
        "маргарита", "марина", "мария", "марк", "матвей", "маша", "милана", "михаил",
        "миша", "надежда", "настя", "наталия", "наталья", "никита", "николай", "нина",
        "оксана", "олег", "ольга", "оля", "павел", "паша", "пётр", "петр", "петя",
        "полина", "регина", "рита", "роман", "рома", "ростислав", "руслан", "савелий",
        "саша", "света", "светлана", "семён", "семен", "сергей", "серёжа", "сережа",
        "слава", "снежана", "соня", "софия", "софья", "станислав", "стас", "степан",
        "тамара", "таня", "татьяна", "тёма", "тема", "тима", "тимофей", "тимур",
        "толя", "ульяна", "фёдор", "федор", "федя", "филипп", "элина", "юлия", "юля",
        "юрий", "ярослав", "яна",
    }
)

_KNOWN_HUMAN_FIRST_NAMES_ALL: frozenset[str] = (
    frozenset(_KNOWN_HUMAN_FIRST_NAMES)
    | frozenset(k.casefold() for k in LATIN_TO_CYRILLIC_FIRST_NAMES.keys())
    | frozenset(v.casefold() for v in LATIN_TO_CYRILLIC_FIRST_NAMES.values())
    | _CYRILLIC_HUMAN_FIRST_NAMES
)

_SURNAME_SUFFIXES_LATIN: tuple[str, ...] = (
    "ova", "ina", "eva", "skaya", "sky", "ski", "vich", "chuk", "yuk",
    "son", "sen", "mann", "berg", "stein", "smith", "jones", "brown", "miller",
    "wilson", "moore", "taylor", "anderson", "thomas", "jackson", "white", "harris",
    "martin", "thompson", "garcia", "martinez", "robinson", "clark", "rodriguez",
    "lewis", "lee", "walker", "hall", "allen", "young", "king", "wright", "scott",
    "green", "baker", "adams", "nelson", "carter", "mitchell", "perez", "roberts",
)

# Note: intentionally excludes ambiguous common-noun suffix "ко" (e.g. "Золотое Яблоко").
_SURNAME_SUFFIXES_CYRILLIC: tuple[str, ...] = (
    "ов", "ова", "ев", "ева", "ёв", "ёва", "ин", "ина", "ын", "ына",
    "ский", "ская", "цкий", "цкая", "енко", "чук", "юк", "ич", "вич",
    "дзе", "швили", "янц", "езе", "гезе",
)

_GENERIC_FOLLOWUP_BRAND_SLOTS: frozenset[str] = frozenset(
    {
        "вашего проекта",
        "ваших клиентских проектов",
        "your team",
        "your funnel",
        "your brand",
        "your product",
    }
)

_FOLLOWUP_BRAND_SLOT_PATTERNS: dict[int, tuple[re.Pattern[str], ...]] = {
    2: (
        re.compile(r"(?:^|\n)\s*Поднимаю сообщение по органике для\s+([^.!?\n]{1,64}?)(?=[.!?\n]|$)", re.I),
        re.compile(r"(?:^|\n)\s*Bumping this with quick proof for\s+([^.!?\n]{1,64}?)(?=[.!?\n]|$)", re.I),
    ),
    3: (
        re.compile(r"(?:^|\n)\s*Последний короткий фоллоуап для\s+([^.!?\n]{1,64}?)(?=[.!?\n]|$)", re.I),
        re.compile(r"(?:^|\n)\s*Closing the loop here for\s+([^.!?\n]{1,64}?)(?=[.!?\n]|$)", re.I),
    ),
}

_SKIP_BRAND_HOSTS: frozenset[str] = frozenset(
    {
        "t.me", "telegram.me", "telegram.org", "vk.com", "vk.cc", "zoom.us",
        "google.com", "youtube.com", "youtu.be", "instagram.com", "tiktok.com",
        "x.com", "twitter.com", "linkedin.com", "facebook.com", "fb.com",
        "github.com", "gitlab.com", "linktr.ee", "linktree.com", "bit.ly",
        "tinyurl.com", "notion.so", "notion.site", "docs.google.com",
        "drive.google.com", "wa.me", "whatsapp.com", "vc.ru", "habr.com",
        "dzen.ru", "tenchat.ru", "discord.gg", "discord.com", "apple.com",
        "play.google.com", "apps.apple.com", "calendly.com", "cal.com",
        "luma.com", "lu.ma", "medium.com", "substack.com", "reddit.com",
        "gmail.com", "mail.ru", "yandex.ru", "yandex.com", "mail.yandex.ru",
        "outlook.com", "icloud.com", "yahoo.com", "proton.me", "protonmail.com",
        "jitsi.org", "teams.microsoft.com", "microsoft.com", "stripe.com",
        "wildberries.ru", "ozon.ru", "avito.ru", "tilda.cc", "tilda.ws",
        "chatgpt.com", "openai.com", "figma.com", "canva.com", "miro.com",
        "example.com", "example.org", "example.net", "airtable.com",
        "dropbox.com", "loom.com", "typeform.com", "shopify.com", "webflow.io",
        "webflow.com", "wix.com", "wordpress.com", "hubspot.com",
        "salesforce.com", "slack.com",
    }
)

_BRAND_SUBDOMAIN_PREFIXES: frozenset[str] = frozenset(
    {
        "www", "app", "get", "try", "use", "go", "my", "hey", "docs", "join",
        "blog", "lk", "beta", "api", "support", "mail", "promo", "teams",
        "cdn", "status", "portal", "shop", "store", "admin", "dev", "staging",
        "m", "lp",
    }
)

_TWO_LEVEL_PUBLIC_SUFFIXES: frozenset[str] = frozenset(
    {
        "co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au",
        "com.ua", "org.ua", "in.ua", "com.br", "co.nz", "co.za", "co.jp",
        "co.kr", "co.in", "com.tr", "com.mx", "com.sg", "com.hk", "org.ru",
        "net.ru", "com.ru", "msk.ru", "spb.ru", "pp.ru", "co.il", "com.pl",
    }
)

_SLUG_UPPER_TOKENS: frozenset[str] = frozenset(
    {"ai", "io", "ui", "ux", "db", "os", "sdk", "api", "crm", "ugc"}
)

_DOMAIN_IN_TEXT_RE = re.compile(
    r"(?<![@\w./-])(?:https?://)?(?:www\.)?("
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
    r"\.(?:ru|su|рф|by|kz|uz|io|ai|com|app|co|net|org|dev|so|me|xyz|cc|gg|tv|pro|"
    r"cloud|tech|store|shop|online|site|club|agency|studio|vc|ly|be|ma|eu|uk|de|fr|"
    r"es|it|nl|pl|ua|in|us|ca|au)"
    r")(?![\w.-])",
    re.I,
)

_PAREN_SEGMENT_RE = re.compile(r"\(([^()]{1,64})\)")
_HONORIFIC_PREFIX_RE = re.compile(r"^(?:dr|mr|mrs|ms|prof)\.?\s+", re.I)
_TRAILING_ROLE_SEG_RE = re.compile(
    r"\s*[,/|]\s*(?:(?:co-?)?founder|ceo|cto|cmo|coo|cfo|cro|head|owner|creator|"
    r"growth|marketing|sales|manager|director|partner|builder|author|"
    r"фаундер|основатель|директор|менеджер|продюсер|маркетолог|разработчик|"
    r"предприниматель|эксперт|автор)(?:\s+of\b.*)?$",
    re.I,
)
_INITIAL_TOK_RE = re.compile(r"^[A-Za-zА-Яа-яЁё]\.(?:[A-Za-zА-Яа-яЁё]\.?)?$")
_ALPHA_TOK_RE = re.compile(r"^[A-Za-zА-Яа-яЁё]+(?:[-'’][A-Za-zА-Яа-яЁё]+)*\.?$")


def _strip_accents(text: str) -> str:
    out: list[str] = []
    for ch in str(text or ""):
        low = ch.casefold()
        if low in ("ё", "й"):
            out.append(low)
            continue
        decomp = unicodedata.normalize("NFD", low)
        for d in decomp:
            if unicodedata.category(d) != "Mn":
                out.append(d)
    return "".join(out)


def _norm_person_cmp(text: str) -> str:
    return re.sub(r"[^a-zа-яё0-9]+", "", _strip_accents(text))


def _has_internal_camelcase(tok: str) -> bool:
    for i in range(1, len(tok)):
        if tok[i - 1].islower() and tok[i].isupper():
            return True
    if re.search(r"[A-ZА-ЯЁ]{2,}[a-zа-яё]", tok):
        return True
    return False


def _matches_lead_name_norm(cand: str, lead_name: str) -> bool:
    if not lead_name:
        return False
    cand_norm = _norm_person_cmp(cand)
    if not cand_norm:
        return False
    lead_raw = fix_utf8_mojibake(str(lead_name or "")).strip()
    lead_outer = _PAREN_SEGMENT_RE.sub(" ", lead_raw).strip()
    lead_inners = [m.group(1).strip() for m in _PAREN_SEGMENT_RE.finditer(lead_raw)]
    lead_norms = {
        _norm_person_cmp(part)
        for part in (lead_raw, lead_outer, *lead_inners)
        if _norm_person_cmp(part)
    }
    return cand_norm in lead_norms


def _token_looks_like_surname(tok_low: str, *, allow_weak_latin_cyr: bool = False) -> bool:
    if len(tok_low) >= 3 and tok_low.endswith(_SURNAME_SUFFIXES_CYRILLIC):
        return True
    if len(tok_low) >= 4 and tok_low.endswith(_SURNAME_SUFFIXES_LATIN):
        return True
    if allow_weak_latin_cyr and len(tok_low) >= 4 and tok_low.endswith(("ov", "ev", "in", "yi")):
        return True
    return False


def is_person_name_not_brand(raw: str | None, *, lead_name: str = "") -> bool:
    """Return True when raw looks like a human personal name rather than a brand/project."""
    s = " ".join(fix_utf8_mojibake(str(raw or "")).strip().split())
    if not s:
        return False
    if _BRAND_ORG_MARKER_RE.search(s):
        return False

    # Handle parenthetical format such as "Дмитрий (Дмитрий Мирошников)", "Дмитрий (Founder)", "John (Founder)".
    paren_match = _PAREN_SEGMENT_RE.search(s)
    if paren_match:
        outer = " ".join(_PAREN_SEGMENT_RE.sub(" ", s).strip().split())
        inner = " ".join(paren_match.group(1).strip().split())
        if inner and is_person_name_not_brand(inner, lead_name=lead_name):
            return True
        if outer and is_person_name_not_brand(outer, lead_name=lead_name):
            return True
        if outer and inner:
            outer_low = _strip_accents(outer).rstrip(".")
            inner_low = _strip_accents(inner)
            if outer_low in _KNOWN_HUMAN_FIRST_NAMES_ALL and inner_low.startswith(outer_low):
                return True
        return False

    # Strip leading honorific ("Dr. John Smith") and trailing role suffix ("Дмитрий, CEO", "Дмитрий Мирошников / CEO").
    s_role_clean = _TRAILING_ROLE_SEG_RE.sub("", s).strip(" ,/|")
    if s_role_clean and s_role_clean != s:
        return is_person_name_not_brand(s_role_clean, lead_name=lead_name)
    s_no_hon = _HONORIFIC_PREFIX_RE.sub("", s).strip()
    if s_no_hon and s_no_hon != s:
        if is_person_name_not_brand(s_no_hon, lead_name=lead_name):
            return True

    if any(ch in s for ch in ("@", "/", "_", "&", "+", ":", "|", ",")) or re.search(r"\d", s):
        return False

    tokens = [t for t in s.split(" ") if t]
    if not (1 <= len(tokens) <= 3):
        return False

    folded_tokens: list[str] = []
    has_initial = False
    for tok in tokens:
        if _has_internal_camelcase(tok):
            return False
        if _INITIAL_TOK_RE.fullmatch(tok):
            has_initial = True
            folded_tokens.append(_strip_accents(tok).rstrip("."))
            continue
        if "." in tok:
            if not (tok.endswith(".") and tok.count(".") == 1 and len(tok[:-1]) == 1 and tok[0].isalpha()):
                return False
            has_initial = True
        tok_folded = _strip_accents(tok)
        if not _ALPHA_TOK_RE.fullmatch(tok_folded):
            return False
        folded_tokens.append(tok_folded.rstrip("."))

    # Single-word candidate: ONLY reject if it is a known human first name (never reject unknown brand slugs like "Junheeth", "Mellow", "Apergrex").
    if len(tokens) == 1:
        tok_low = folded_tokens[0]
        if tok_low in _KNOWN_HUMAN_FIRST_NAMES_ALL and tok_low not in _NON_PERSON_TOKENS:
            return True
        return False

    # Use lead_name match only when mixed-script or parenthetical personal format is present,
    # so 2-word brand-only leads (e.g. name=company="Золотое Яблоко" / "Red Bull") never false-positive.
    has_cyr_tok = any(bool(re.search(r"[А-Яа-яЁё]", t)) for t in tokens)
    has_lat_tok = any(bool(re.search(r"[A-Za-z]", t)) for t in tokens)
    if (
        (has_cyr_tok and has_lat_tok or "(" in str(lead_name or ""))
        and _matches_lead_name_norm(s, lead_name)
    ):
        return True

    first_low = folded_tokens[0]
    last_low = folded_tokens[-1]
    if first_low in _KNOWN_HUMAN_FIRST_NAMES_ALL or last_low in _KNOWN_HUMAN_FIRST_NAMES_ALL:
        return True
    if any(_token_looks_like_surname(t, allow_weak_latin_cyr=has_initial) for t in folded_tokens):
        # Single-word surname suffix only triggers on 2-3 token sequences; guard against generic words when paired with non-person tokens.
        if has_initial or any(t not in _NON_PERSON_TOKENS for t in folded_tokens):
            return True
    if has_initial and any(len(t) >= 3 for t in folded_tokens):
        return True
    return False


def has_v3_person_name_in_brand_slot(
    text: str,
    *,
    step_order: int = 2,
    lead_name: str = "",
) -> tuple[bool, str]:
    """Detect a personal name mistakenly injected into SoftUGC v3 Step 2/3 'для <brand>' / 'for <brand>' slot."""
    if step_order not in (2, 3):
        return False, ""
    s = str(text or "")
    for pat in _FOLLOWUP_BRAND_SLOT_PATTERNS.get(step_order, ()):
        m = pat.search(s)
        if not m:
            continue
        slot = " ".join(m.group(1).strip().strip(" ,;:").split())
        if not slot or slot.casefold() in _GENERIC_FOLLOWUP_BRAND_SLOTS:
            continue
        if is_person_name_not_brand(slot, lead_name=lead_name):
            return True, f"person name in follow-up brand slot ({slot!r})"
    return False, ""


def has_v3_legacy_or_tag_violation(
    text: str,
    *,
    step_order: int = 1,
    lead_name: str = "",
) -> tuple[bool, str]:
    """Detect legacy v2 copy, legacy brand, @tags, emails, URLs, bot commands, or person-name brand leaks in SoftUGC v3 text."""
    s = str(text or "").strip()
    if not s:
        return False, ""
    if _LEGACY_BRAND_RE.search(s):
        return True, "forbidden legacy brand"
    if _LEGACY_V2_PITCH_RE.search(s):
        return True, "legacy v2 outreach copy"
    if _HANDLE_OR_EMAIL_RE.search(s):
        return True, "forbidden @handle or email in outreach copy"
    if _CONTACT_OR_BOT_LEAK_RE.search(s):
        return True, "forbidden contact label, bot command, or raw meta-ads prefix"
    if _URL_IN_COPY_RE.search(s):
        return True, "URLs/links are forbidden in cold v3 copy"
    if step_order == 1 and _STEP1_FREE_DEMO_RE.search(s):
        return True, "3 free/demo reels offer is banned in SoftUGC v3"
    if _LEGACY_3_DEMO_RE.search(s):
        return True, "legacy 3 demo reels offer is banned in SoftUGC v3"
    if step_order in (2, 3):
        bad_person, person_reason = has_v3_person_name_in_brand_slot(
            s, step_order=step_order, lead_name=lead_name
        )
        if bad_person:
            return True, person_reason
    return False, ""


def _sanitize_v3_brand(raw: str | None, *, lead_name: str = "") -> str:
    """Clean brand/display names so @handles, links, bot commands, emojis, and person names never leak into v3 copy."""
    raw_s = fix_utf8_mojibake(str(raw or "")).strip()
    raw_low = raw_s.lower()
    if not raw_s or raw_s.startswith("@") or "://" in raw_s or raw_low.startswith("www."):
        return ""
    cand = _sanitize_dossier_hint(raw_s)
    cand_low = cand.lower()
    if not cand or "@" in cand or "://" in cand or cand_low.startswith("www.") or len(cand) > 48:
        return ""
    if _GENERIC_COMPANY_NAMES_RE.match(cand):
        return ""
    if _URL_IN_COPY_RE.search(cand):
        return ""
    if is_person_name_not_brand(cand, lead_name=lead_name):
        return ""
    return cand


def _normalize_domain_host(raw: str) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    s = re.sub(r"^https?://", "", s)
    s = s.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].split(":", 1)[0]
    s = s.removeprefix("www.").strip(".")
    return s


def _humanize_domain_root(root: str) -> str:
    r = str(root or "").strip(" -_.")
    if len(r) < 2:
        return ""
    if "-" in r or "_" in r:
        parts = [p for p in re.split(r"[-_]+", r) if p]
        if not parts:
            return ""
        out = [
            p.upper() if p.lower() in _SLUG_UPPER_TOKENS else (p.capitalize() if p.islower() else p)
            for p in parts
        ]
        return " ".join(out)
    return r.capitalize() if r.islower() else r


def _brand_from_host(host: str, *, dead_host: str = "", lead_name: str = "") -> str:
    dom = _normalize_domain_host(host)
    if not dom or "." not in dom:
        return ""
    if dead_host and (dom == dead_host or dom.endswith("." + dead_host)):
        return ""
    if dom in _SKIP_BRAND_HOSTS or any(dom.endswith("." + h) for h in _SKIP_BRAND_HOSTS):
        return ""
    parts = [p for p in dom.split(".") if p]
    if len(parts) < 2:
        return ""
    if len(parts) >= 3 and ".".join(parts[-2:]) in _TWO_LEVEL_PUBLIC_SUFFIXES:
        base_parts = parts[:-2]
    else:
        base_parts = parts[:-1]
    if not base_parts:
        return ""
    while len(base_parts) >= 2 and base_parts[0] in _BRAND_SUBDOMAIN_PREFIXES:
        base_parts = base_parts[1:]
    root = base_parts[0] if base_parts else ""
    if not root or re.fullmatch(r"v\d+(?:\.\d+)*", root, re.I):
        return ""
    if sum(1 for ch in root if ch.isalpha()) < 2:
        return ""
    cand = _humanize_domain_root(root)
    if not cand:
        return ""
    return _sanitize_v3_brand(cand, lead_name=lead_name)


def _brand_from_domain_or_text(
    *,
    domains: tuple[str, ...],
    texts: tuple[str, ...],
    dead_host: str = "",
    lead_name: str = "",
) -> str:
    for raw_dom in domains:
        cand = _brand_from_host(raw_dom, dead_host=dead_host, lead_name=lead_name)
        if cand:
            return cand
    for raw_txt in texts:
        cleaned = fix_utf8_mojibake(str(raw_txt or ""))
        if not cleaned:
            continue
        cleaned = _DOSSIER_EMAIL_STRIP_RE.sub(" ", cleaned)
        cleaned = _DOSSIER_HANDLE_STRIP_RE.sub(" ", cleaned)
        for m in _DOMAIN_IN_TEXT_RE.finditer(cleaned):
            cand = _brand_from_host(m.group(1), dead_host=dead_host, lead_name=lead_name)
            if cand:
                return cand
    return ""


def _clean_brand_for_copy(lead: Mapping[str, Any], dossier: Mapping[str, Any] | None = None) -> str:
    d = dossier or (lead.get("dossier") if isinstance(lead.get("dossier"), Mapping) else {}) or {}
    site = d.get("site") if isinstance(d.get("site"), Mapping) else {}
    app_store = d.get("app_store") if isinstance(d.get("app_store"), Mapping) else {}
    dead_host = _normalize_domain_host(str(lead.get("dead_website") or ""))
    is_dead_rescued = str(lead.get("live_site_status") or "") == "dead_rescued"
    lead_name = fix_utf8_mojibake(
        str(
            lead.get("live_tg_name")
            or lead.get("name")
            or lead.get("first_name")
            or ""
        )
    ).strip()

    for raw in (lead.get("company"), lead.get("project"), app_store.get("app_name")):
        raw_s = fix_utf8_mojibake(str(raw or "")).strip()
        if not raw_s or raw_s.startswith("@"):
            continue
        cand = _sanitize_v3_brand(raw_s, lead_name=lead_name)
        cand_low = cand.lower()
        if not cand:
            continue
        if dead_host and (cand_low == dead_host or dead_host in cand_low):
            continue
        return cand

    if not is_dead_rescued:
        dom_cand = _brand_from_domain_or_text(
            domains=(
                str(site.get("domain") or ""),
                str(lead.get("website") or ""),
                str(lead.get("url") or ""),
                str(lead.get("project_url") or ""),
                str(lead.get("company_domain") or ""),
            ),
            texts=(
                str(lead.get("note") or ""),
                str(lead.get("their_angle") or ""),
                str(lead.get("bio") or ""),
                str(lead.get("live_tg_bio") or ""),
            ),
            dead_host=dead_host,
            lead_name=lead_name,
        )
        if dom_cand:
            return dom_cand
    return ""


def _extract_dossier_summary_for_prompt(
    lead: Mapping[str, Any],
    *,
    lang: Literal["ru", "en"],
) -> dict[str, Any]:
    dossier = lead.get("dossier") if isinstance(lead.get("dossier"), Mapping) else {}
    site = dossier.get("site") if isinstance(dossier.get("site"), Mapping) else {}
    pixels = dossier.get("pixels") if isinstance(dossier.get("pixels"), Mapping) else {}
    meta = dossier.get("meta_ads") if isinstance(dossier.get("meta_ads"), Mapping) else {}
    app_store = dossier.get("app_store") if isinstance(dossier.get("app_store"), Mapping) else {}

    ru_intl = (lang == "ru") and _is_ru_intl_lead(lead, dossier)
    branch = _resolve_branch_for_lang(dossier, lang, is_ru_intl=ru_intl)
    buyer_type = _infer_buyer_type(lead, dossier)
    brand = _clean_brand_for_copy(lead, dossier)

    raw_name = fix_utf8_mojibake(
        str(
            lead.get("live_tg_name")
            or lead.get("name")
            or lead.get("first_name")
            or ""
        )
    ).strip()
    first_name = resolve_greeting_first_name(raw_name, lang)
    if first_name and brand:
        raw_norm = re.sub(r"[^a-zа-яё0-9]+", "", raw_name.casefold())
        br_norm = re.sub(r"[^a-zа-яё0-9]+", "", brand.casefold())
        fn_norm = re.sub(r"[^a-zа-яё0-9]+", "", first_name.casefold())
        if br_norm and (raw_norm == br_norm or fn_norm == br_norm):
            first_name = ""

    is_dead_rescued = str(lead.get("live_site_status") or "") == "dead_rescued"
    hero_offer = ""
    if not is_dead_rescued:
        hero_offer = _sanitize_dossier_hint(
            str(
                site.get("hero_offer")
                or lead.get("live_site_title")
                or lead.get("live_site_description")
                or ""
            )
        )[:160]

    ad_angles = [
        cleaned_a
        for cleaned_a in (_sanitize_dossier_hint(str(a)) for a in (meta.get("ad_angles") or []))
        if cleaned_a
    ][:2]
    bio_hint = _sanitize_dossier_hint(str(lead.get("live_tg_bio") or lead.get("bio") or ""))[:180]
    angle_hint = _sanitize_dossier_hint(str(lead.get("their_angle") or lead.get("product_desc") or ""))[:180]
    personal_channel = fix_utf8_mojibake(str(lead.get("personal_channel") or "")).strip()[:220]
    sample = fix_utf8_mojibake(str(lead.get("sample") or "")).strip()[:220]
    group_ref = fix_utf8_mojibake(str(lead.get("group") or lead.get("group_username") or "")).strip()[:120]
    company_raw = _sanitize_dossier_hint(str(lead.get("company") or brand or ""))[:80] or brand
    live_title = (
        ""
        if is_dead_rescued
        else _sanitize_dossier_hint(str(lead.get("live_site_title") or site.get("title") or ""))[:160]
    )
    live_desc = (
        ""
        if is_dead_rescued
        else _sanitize_dossier_hint(str(lead.get("live_site_description") or site.get("meta_description") or ""))[:200]
    )

    payload_ctx: dict[str, Any] = {
        "language": lang,
        "target_language": lang,
        "branch": branch,
        "buyer_type": buyer_type,
        "market_scope": ("tier1_global" if lang == "en" else ("international" if ru_intl else "ru_cis")),
        "first_name": first_name,
        "brand": brand,
        "company": company_raw,
        "website": "" if is_dead_rescued else str(lead.get("website") or site.get("final_url") or "").strip()[:160],
        "site_domain": "" if is_dead_rescued else str(site.get("domain") or ""),
        "hero_offer": hero_offer,
        "live_site_title": live_title,
        "live_site_description": live_desc,
        "meta_pixel": False if lang == "ru" else bool(pixels.get("meta_pixel")),
        "tiktok_pixel": False if lang == "ru" else bool(pixels.get("tiktok_pixel")),
        "active_ads_count": int(meta.get("active_ads_count") or 0),
        "creative_fatigue_days": meta.get("creative_fatigue_days"),
        "ad_angles": ad_angles,
        "app_name": str(app_store.get("app_name") or ""),
        "app_rating_count": int(app_store.get("rating_count") or 0),
        "bio": bio_hint,
        "live_tg_bio": bio_hint,
        "product_desc": str(lead.get("product_desc") or "").strip()[:180],
        "bio_hint": bio_hint,
        "angle_hint": angle_hint,
    }
    if group_ref:
        payload_ctx["group"] = group_ref
    if personal_channel:
        payload_ctx["personal_channel"] = personal_channel
    if sample:
        payload_ctx["sample"] = sample
    if is_dead_rescued:
        payload_ctx["site_note"] = (
            "Website is dead/unavailable; DO NOT mention any website URL or domain."
        )
    return payload_ctx


def build_v3_step1_messages(
    lead: Mapping[str, Any],
    *,
    lang: Literal["ru", "en"],
) -> list[dict[str, str]]:
    """Build LLM chat messages for SoftUGC v3 Step 1 using verified dossier branch A/B/C."""
    ctx = _extract_dossier_summary_for_prompt(lead, lang=lang)
    branch = ctx["branch"]
    is_agency = ctx["buyer_type"] == "agency"
    is_ru_intl = ctx.get("market_scope") == "international"

    if lang == "ru":
        if is_agency:
            branch_guidance = (
                "RU AGENCY (Partner / White-Label): "
                "Address them strictly as an agency/studio serving clients (NOT a standalone B2C funnel). "
                "Anchor on 1 verified detail (company, case focus, hero_offer, or bio_hint). "
                "Offer white-label organic distribution on our owned TikTok/Reels/Shorts network with 2M+ guaranteed "
                "views/mo for client projects (RF/CIS and international markets), with zero filming or production overhead "
                "on their side (pay for views, not videos). "
                "End with a concrete B2B agency CTA like: "
                "'Рассматриваете такой формат как дополнительный канал под ваших клиентов?'"
            )
        elif branch == "A" and is_ru_intl:
            branch_guidance = (
                "RU BRANCH A (International Product Running Meta Ads): "
                "Anchor on their active overseas Meta Ads (active_ads_count / ad_angles) and verified hero_offer. "
                "ZERO mention of Meta Pixel or retargeting! Pitch running 2M+ guaranteed Tier-1 organic views/mo "
                "(US/EU/global) through our owned TikTok/Reels/Shorts network alongside their paid acquisition, "
                "zero filming/production, pay only for real views. "
                "End with a concrete CTA like: 'Готовы протестировать это как дополнительный канал привлечения?'"
            )
        elif branch == "B":
            geo_part = " с Tier-1 аудиторией (США/Европа)" if is_ru_intl else ""
            branch_guidance = (
                "RU BRANCH B (Mobile App): "
                "Anchor strictly on their verified app_name (and rating_count if >0). ZERO Meta Pixel/retargeting. "
                f"Offer 2M+ guaranteed organic views/mo{geo_part} on our owned TikTok/Reels/Shorts network "
                "without filming or production overhead to drive organic installs (pay for views, not videos). "
                "End with a concrete CTA like: 'Готовы протестировать это как дополнительный канал привлечения?'"
            )
        else:
            geo_rule = (
                "Focus on global/Tier-1 reach (US/EU) since this is an international product."
                if is_ru_intl
                else "Do NOT mention Tier-1 or US audience — this is an RF/CIS Russian-language business; offer 2M+ guaranteed monthly organic views on our TikTok/Reels/Shorts network."
            )
            branch_guidance = (
                "RU BRANCH C (Product / Service / Founder): "
                "Anchor strictly on 1 verified concrete product/service detail from hero_offer, angle_hint, or bio_hint "
                "(NEVER invent details, NEVER quote spiritual/awkward chat jokes). "
                f"{geo_rule} "
                "Say clearly in natural Russian that we launch organic traffic on our own TikTok/Reels/Shorts network "
                "guaranteeing 2M+ views/mo with zero filming or production headache (you pay for real views, not videos). "
                "End with a concrete B2B CTA like: 'Готовы протестировать это как дополнительный канал привлечения?'"
            )
    else:
        if branch == "A":
            branch_guidance = (
                "BRANCH A (Paid Ads + Meta Pixel Synergy): "
                "Anchor strictly on their verified active Meta Ads count / ad_angles or detected Meta Pixel + hero_offer. "
                "Pitch layering 2M+ guaranteed Tier-1 organic views/mo on top of their winning ad angles "
                "across our own TikTok/Reels/Shorts network (zero filming needed), so their existing Meta Pixel retargeting closes "
                "that extra warm website/app traffic. NEVER claim retargeting video viewers from our accounts. "
                "End with a strong, specific B2B CTA like: "
                "'Would you be open to testing this as an extra acquisition layer alongside your paid ads?'"
            )
        elif branch == "B":
            branch_guidance = (
                "BRANCH B (Mobile App): "
                "Anchor strictly on their verified app_name (and rating_count if >0). "
                "Pitch layering 2M+ guaranteed Tier-1 organic views/mo on top of their app positioning "
                "across our owned TikTok/Reels/Shorts network (no shoots, no clippers) to drive warm app installs. "
                "End with a strong, specific B2B CTA like: "
                "'Would you be open to testing organic short-form as an extra install channel for your app?'"
            )
        else:
            branch_guidance = (
                "BRANCH C (Product / Website Funnel): "
                "Anchor strictly on 1 concrete verified product detail from hero_offer, angle_hint, or bio_hint "
                "(NEVER invent details, NEVER mention dead domains). "
                "Pitch layering 2M+ guaranteed Tier-1 organic views/mo on top of their current funnel "
                "across our owned TikTok/Reels/Shorts network without shoots or clippers (pay for views, not videos). "
                "End with a strong, specific B2B CTA like: "
                "'Would you be open to testing this as an extra acquisition layer?'"
            )

        if is_agency:
            branch_guidance += (
                " AGENCY OVERRIDE: Frame as white-label 2M+ guaranteed Tier-1 organic views/mo on our owned network "
                "for their client retainers with zero filming or clipper overhead, ending with: "
                "'Would you be open to testing this as a white-label acquisition channel for your clients?'"
            )

    if lang == "ru":
        lang_rules = (
            "- ЯЗЫК: Живой, естественный деловой русский (ru), БЕЗ канцелярита и переводных калек. Обращение СТРОГО на «вы / вас / вам / ваш»! "
            "ЗАПРЕЩЕНЫ любые формы на «ты» (ты, твой, тебе, тебя, можешь, хочешь, крутишь, льёшь, смотри).\n"
            "- ПРИВЕТСТВИЕ: ВСЕГДА начинай сообщение с короткого естественного приветствия для Telegram: "
            "если `first_name` непустой, начни строго с «Привет, <first_name>!» или «<first_name>, привет!», "
            "НИКОГДА не пиши латинские буквы в русском приветствии (NEVER write Latin letters in the Russian greeting, используй только кириллицу, без КАПСА). "
            "Если `first_name` пустой, НИКОГДА не угадывай и не используй бренд/ник, начни строго с «Привет!».\n"
            "- ЗАПРЕЩЁННЫЕ В RU ШТАМПЫ И СЛОВА (НЕ ИСПОЛЬЗОВАТЬ НИКОГДА):\n"
            "  * ZERO 'Meta Pixel', 'пиксель', 'ретаргетинг' (в РФ нет таргета Meta)\n"
            "  * ZERO 'клипперы', 'клиппинг', 'биржа клипперов'\n"
            "  * ZERO кальки 'накладываем ... поверх вашей воронки'\n"
            "  * ZERO слабых CTA: 'Интересно обсудить?', 'Рассказать подробнее?', 'Скинуть детали?', 'Интересно?'\n"
            "- Never expand, transliterate, or guess a different/gendered name; NEVER guess, transliterate, or invent a name; "
            "НИКОГДА не цитируй шутки или личные реплики из чата."
        )
    else:
        lang_rules = (
            "- LANGUAGE: Crisp founder-to-founder English (en), ZERO Cyrillic.\n"
            "- GREETING: ALWAYS open with a short natural Telegram greeting: "
            "if `first_name` is non-empty, open strictly with 'Hey <first_name>,' (normal capitalization, never ALL CAPS). "
            "If `first_name` is empty, NEVER guess, transliterate, or invent a name, and NEVER greet with a company, brand, role, or handle: "
            "open strictly with 'Hey,'.\n"
            "- CTA RULE: NEVER use weak, generic AI endings like 'Worth exploring?', 'Open to a quick look?', 'Worth a quick look?', "
            "'Open to exploring it?', 'Worth seeing how this plugs in?', 'Worth a quick chat?', or 'Interested in learning more?'. "
            "ALWAYS close with a clear B2B action-oriented question matching the 'Would you be open to testing this as an extra acquisition layer?' bar.\n"
            "- Never expand, transliterate, or guess a different/gendered name; NEVER quote jokes or casual smalltalk."
        )

    sys_prompt = (
        "You write ONE high-signal B2B cold Telegram Step 1 DM for SoftUGC (SoftUGC v3 positioning).\n"
        f"{lang_rules}\n"
        f"- {branch_guidance}\n"
        "- FORMAT: Single Telegram message bubble, 45-75 words, strictly 140-520 characters (hard max 560), "
        "ending cleanly with a low-friction question mark '?'.\n"
        "- STRICTLY FORBIDDEN (ANY VIOLATION REJECTS OUTPUT):\n"
        "  * ZERO URLs or links (no https://, no www., no t.me/)\n"
        "  * ZERO @handles, @mentions, Telegram tags, email addresses, bot /commands, or contact headers (never copy @username or email/Почта from bio/note)\n"
        "  * ZERO em-dashes (—) or double-hyphens (--) or braces ({{ / }})\n"
        "  * ZERO mention of 'refund', 'money-back', 'рефанд', 'возврат' (save guarantee for Step 3)\n"
        "  * ZERO mention of '3 demo reels', '3 free videos', '3 примера', 'бесплатных ролика'\n"
        "  * ZERO revshare/CPA, ZERO '50%+ US', ZERO '50-60%' (say 'Tier-1' without percentage splits), ZERO '183.5M', ZERO legacy brand names\n"
        "  * ZERO fake compliments ('Love how...') and ZERO criticism ('your organic looks thin')\n"
        "- Output ONLY the raw message text with no quotes or markdown."
    )

    return [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": json.dumps(ctx, ensure_ascii=False, indent=2)},
    ]


def validate_v3_step1(
    text: str,
    lang: Literal["ru", "en"],
    *,
    forbidden_domains: tuple[str, ...] = (),
    allow_tier1: bool = True,
) -> tuple[bool, str]:
    """Strict SSOT validator for SoftUGC v3 Step 1 copy."""
    s = str(text or "").strip()
    if not s:
        return False, "empty message"
    if _LEGACY_BRAND_RE.search(s):
        return False, "forbidden legacy brand"
    if _REVSHARE_CPA_RE.search(s):
        return False, "forbidden revshare/CPA wording"
    if "—" in s or "--" in s:
        return False, "forbidden em-dash (—) or double hyphen (--)"
    if "{{" in s or "}}" in s:
        return False, "unrendered template braces"
    if _URL_IN_COPY_RE.search(s):
        return False, "URLs/links are forbidden in Step 1"
    if _HANDLE_OR_EMAIL_RE.search(s):
        return False, "forbidden @handle or email in Step 1"
    if _CONTACT_OR_BOT_LEAK_RE.search(s):
        return False, "forbidden contact label, bot command, or raw meta-ads prefix in Step 1"
    if _LEGACY_V2_PITCH_RE.search(s):
        return False, "legacy v2 outreach copy (183.5M / 13-40x / 1500+ reels / clippers)"
    if _STEP1_REFUND_RE.search(s):
        return False, "refund wording belongs in Step 3, not Step 1"
    if _STEP1_FREE_DEMO_RE.search(s):
        return False, "3 free/demo reels offer is banned in SoftUGC v3"
    if _FORBIDDEN_CLICHE_RE.search(s):
        return False, "forbidden cliche / fake compliment / organic criticism"
    if _INSUFFICIENT_INFO_RE.search(s):
        return False, "AI refusal text detected"
    if lang == "en" and _WEAK_EN_CTA_RE.search(s):
        return False, "weak generic EN CTA; use concrete acquisition-layer CTA"
    if lang == "ru":
        if _RU_FORBIDDEN_COPY_RE.search(s):
            return False, "forbidden RU wording (Meta Pixel/retargeting/клипперы/calque)"
        if _WEAK_RU_CTA_RE.search(s):
            return False, "weak generic RU CTA; use concrete acquisition/client CTA"
        if not allow_tier1 and re.search(r"\btier-?1\b", s, re.I):
            return False, "Tier-1 wording is excluded for RU/CIS businesses"
    for host in forbidden_domains:
        if host and re.search(rf"(?<![a-z0-9-]){re.escape(host)}(?![a-z0-9-])", s, re.I):
            return False, f"must not cite dead domain ({host})"

    if len(s) < 110:
        return False, f"too short ({len(s)} chars; min 110)"
    if len(s) > 560:
        return False, f"too long ({len(s)} chars; max 560)"
    if not re.search(r'[.?!][)"»\']*$', s):
        return False, "truncated output (missing terminal punctuation .?!)"

    ok_lang, lang_reason = _check_v3_language(s, lang)
    if not ok_lang:
        return False, lang_reason

    ok_greet, greet_reason = validate_greeting(s, lang)
    if not ok_greet:
        return False, greet_reason

    if lang == "ru":
        ok_vy, vy_reason = validate_ru_formal_vy(s)
        if not ok_vy:
            return False, vy_reason

    return True, ""


def build_v3_fallback_step1(
    lead: Mapping[str, Any],
    *,
    lang: Literal["ru", "en"],
) -> str:
    """Deterministic, 100%-validated SoftUGC v3 Step 1 fallback anchored on dossier branch A/B/C."""
    ctx = _extract_dossier_summary_for_prompt(lead, lang=lang)
    branch = ctx["branch"]
    first_name = ctx["first_name"]
    brand = ctx["brand"]
    hero = ctx["hero_offer"]
    ad_angles = ctx["ad_angles"]
    ads_count = int(ctx["active_ads_count"] or 0)
    app_name = ctx["app_name"]
    is_agency = ctx["buyer_type"] == "agency"

    is_ru_intl = ctx.get("market_scope") == "international"

    def _fit_560(txt: str) -> str:
        clean = sanitize_v3_copy_text(txt)
        if len(clean) <= 560:
            return clean
        cut = clean[:555]
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        return cut.rstrip(" ,;:-.") + "?"

    if lang == "ru":
        greet = f"Привет, {first_name}!" if first_name else "Привет!"
        subj = brand or "вашего проекта"
        if is_agency:
            body = (
                f"{greet} Посмотрели кейсы {subj}. "
                "Мы в SoftUGC делаем white-label органику в TikTok, Reels и Shorts на своей сетке "
                "с гарантией от 2M просмотров в месяц под клиентские проекты на РФ/СНГ и зарубежные рынки, "
                "без съёмок и продакшена с вашей стороны. "
                "Рассматриваете такой формат как дополнительный канал под ваших клиентов?"
            )
            return _fit_560(body)

        tier_label = "Tier-1 просмотров в месяц" if is_ru_intl else "просмотров в месяц"
        if branch == "A" and is_ru_intl:
            if ads_count > 0 and ad_angles:
                anchor = f"заметили {ads_count} активных объявлений в Meta Ads по {subj}"
            else:
                anchor = f"видим, что {subj} активно работает на зарубежном рынке"
            anchor_cap = anchor[0].upper() + anchor[1:]
            body = (
                f"{greet} {anchor_cap}. "
                "Мы в SoftUGC запускаем органический трафик через собственную сетку TikTok, Reels и Shorts, "
                "гарантируем от 2M Tier-1 просмотров в месяц без съёмок и продакшена: вы платите за реальные просмотры, а не за ролики. "
                "Готовы протестировать это как дополнительный канал привлечения?"
            )
            return _fit_560(body)

        if branch == "B":
            app_lbl = app_name or subj
            body = (
                f"{greet} Изучили приложение {app_lbl}. "
                f"Мы в SoftUGC запускаем органический трафик через собственную сетку TikTok, Reels и Shorts, гарантируем от 2M {tier_label} "
                "без съёмок и продакшена, чтобы приводить живые установки с оплатой только за реальные просмотры. "
                "Готовы протестировать это как дополнительный канал привлечения?"
            )
            return _fit_560(body)

        detail = _clean_v3_detail_snippet(hero or ctx["angle_hint"] or "", lang="ru", brand=brand)
        if brand and detail:
            anchor = f"Посмотрели {brand} ({detail})."
        elif brand:
            anchor = f"Посмотрели проект {brand}."
        else:
            anchor = "Изучили ваш продукт и текущее продвижение."
        body = _fit_560(
            f"{greet} {anchor} "
            f"Мы в SoftUGC запускаем органический трафик через собственную сетку TikTok, Reels и Shorts, гарантируем от 2M {tier_label} "
            "без съёмок и продакшена: вы платите за реальные просмотры, а не за ролики. "
            "Готовы протестировать это как дополнительный канал привлечения?"
        )
        if detail and not validate_v3_step1(body, lang="ru", allow_tier1=is_ru_intl)[0]:
            safe_anchor = f"Посмотрели проект {brand}." if brand else "Изучили ваш продукт и текущее продвижение."
            body = _fit_560(
                f"{greet} {safe_anchor} "
                f"Мы в SoftUGC запускаем органический трафик через собственную сетку TikTok, Reels и Shorts, гарантируем от 2M {tier_label} "
                "без съёмок и продакшена: вы платите за реальные просмотры, а не за ролики. "
                "Готовы протестировать это как дополнительный канал привлечения?"
            )
        return body

    # EN
    greet = f"Hey {first_name}," if first_name else "Hey,"
    subj = brand or "your brand"
    if is_agency:
        body = (
            f"{greet} checked out {subj}. "
            "We run SoftUGC as a white-label engine delivering 2M+ guaranteed Tier-1 organic views/mo "
            "across our owned TikTok/Reels/Shorts network for agency retainers, "
            "with zero filming or clipper overhead. Would you be open to testing this as a white-label acquisition channel for your clients?"
        )
        return _fit_560(body)

    if branch == "A":
        if ads_count > 0 and brand:
            anchor = f"noticed {brand} has {ads_count} active ads in Meta Ad Library"
        elif ctx["meta_pixel"] and brand:
            anchor = f"noticed {brand} has Meta Pixel live on the funnel"
        else:
            anchor = f"noticed {subj} is running paid Meta campaigns"
        body = (
            f"{greet} {anchor}. "
            "At SoftUGC we layer 2M+ guaranteed Tier-1 organic views/mo on top of your winning ad angles "
            "across our owned TikTok, Reels and Shorts network with no filming needed, so your existing Meta Pixel "
            "retargeting can close that extra warm site traffic. Would you be open to testing this as an extra acquisition layer alongside your paid ads?"
        )
        return _fit_560(body)

    if branch == "B":
        app_lbl = app_name or subj
        body = (
            f"{greet} looked at {app_lbl}. "
            "At SoftUGC we layer 2M+ guaranteed Tier-1 organic views/mo across our owned TikTok, Reels "
            "and Shorts network with zero filming or manual clipping, so you pay for real views driving high-intent "
            f"installs. Would you be open to testing organic short-form as an extra install channel for {app_lbl}?"
        )
        return _fit_560(body)

    detail = _clean_v3_detail_snippet(hero or ctx["angle_hint"] or "", lang="en", brand=brand)
    if brand and detail:
        anchor = f"looked at {brand} ({detail})."
    elif brand:
        anchor = f"checked out what you're building at {brand}."
    else:
        anchor = "checked out your product funnel."
    body = _fit_560(
        f"{greet} {anchor} "
        "At SoftUGC we layer 2M+ guaranteed Tier-1 organic views/mo on top of your funnel across our "
        "owned TikTok, Reels and Shorts network without shoots or clippers: you pay for views, not videos. "
        "Would you be open to testing this as an extra acquisition layer?"
    )
    if detail and not validate_v3_step1(body, lang="en")[0]:
        safe_anchor = f"checked out what you're building at {brand}." if brand else "checked out your product funnel."
        body = _fit_560(
            f"{greet} {safe_anchor} "
            "At SoftUGC we layer 2M+ guaranteed Tier-1 organic views/mo on top of your funnel across our "
            "owned TikTok, Reels and Shorts network without shoots or clippers: you pay for views, not videos. "
            "Would you be open to testing this as an extra acquisition layer?"
        )
    return body


def build_v3_step2(
    lang: Literal["ru", "en"],
    *,
    brand: str = "",
    buyer_type: str = "buyer",
    lead_name: str = "",
) -> str:
    """SoftUGC v3 Step 2 (+72h): address skepticism + real cases + live dashboard."""
    clean_brand = _sanitize_v3_brand(brand, lead_name=lead_name)
    is_agency = str(buyer_type or "").strip().lower() == "agency"
    if lang == "ru":
        target = f"для {clean_brand}" if clean_brand else ("под ваши клиентские проекты" if is_agency else "для вашего проекта")
        sample_note = "3-5 примеров под клиентские проекты" if is_agency else "3-5 примеров"
        return sanitize_v3_copy_text(
            f"Поднимаю сообщение по органике {target}. "
            "Сразу уточню: это не боты, не накрутка и не подрядчики с оплатой за продакшен, мы сами делаем "
            f"нативные ролики с нуля на своей сетке аккаунтов и перед стартом вы утверждаете {sample_note}.\n\n"
            "На живых кейсах уже дали XPLabs 8M просмотров за 90 дней (9,800 установок) и Animus 700K просмотров "
            "за 30 дней (36 продаж). Могу скинуть скрин живого клиентского дашборда с охватами и гео, актуально?"
        )
    target = f"for {clean_brand}" if clean_brand else "for your team"
    return sanitize_v3_copy_text(
        f"Bumping this with quick proof {target}. "
        "No bots and no clipper herding: we produce original native videos from scratch across our own network, "
        "and you approve 3-5 samples once before anything scales.\n\n"
        "Recent verified runs: XPLabs hit 8M views in 90d (9,800 installs) and Animus did 700K views in 30d (36 buyers). "
        "Shall I send a screenshot of a live client dashboard showing Tier-1 reach?"
    )


def build_v3_step3(
    lang: Literal["ru", "en"],
    *,
    brand: str = "",
    buyer_type: str = "buyer",
    lead_name: str = "",
) -> str:
    """SoftUGC v3 Step 3 (+96h after Step 2): proportional refund guarantee + 500K/30d/$1,500 Test tier."""
    del buyer_type
    clean_brand = _sanitize_v3_brand(brand, lead_name=lead_name)
    if lang == "ru":
        target = f"для {clean_brand}" if clean_brand else "для вашего проекта"
        return sanitize_v3_copy_text(
            f"Последний короткий фоллоуап {target}. "
            "Чтобы не заходить сразу в крупный пакет, можно начать с разового теста: 500K просмотров за 30 дней "
            "за $1,500 (под РФ/СНГ или зарубежную аудиторию). При недоборе сначала бесплатно докручиваем просмотры, а если "
            "всё равно остаётся разница, возвращаем пропорциональную сумму.\n\n"
            "Если тема органики сейчас не в приоритете, не буду больше отвлекать. Удачного запуска!"
        )
    target = f"for {clean_brand}" if clean_brand else "for your funnel"
    return sanitize_v3_copy_text(
        f"Closing the loop here {target}. "
        "If a full 2M monthly package is bigger than what you want to test right now, we offer a one-time Test "
        "tier: 500K guaranteed Tier-1 views over 30 days for $1,500. If we ever fall short, we "
        "over-deliver free first and refund proportionally for any missed views.\n\n"
        "If organic distribution isn't a focus right now, I'll leave it here. Wishing your team a great quarter."
    )


def _strip_llm_wrapping(raw_text: str) -> str:
    txt = str(raw_text or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt).strip()
    if txt.startswith("{") and txt.endswith("}"):
        try:
            obj = json.loads(txt)
            if isinstance(obj, Mapping):
                ext = obj.get("step1_text") or obj.get("text") or obj.get("message")
                if isinstance(ext, str) and ext.strip():
                    txt = ext.strip()
        except ValueError:
            pass
    if len(txt) >= 2 and txt[0] == txt[-1] and txt[0] in {'"', "'"}:
        txt = txt[1:-1].strip()
    return sanitize_v3_copy_text(txt)


def _call_llm_raw(
    llm_fn: Callable[..., Any] | None,
    messages: list[dict[str, str]],
) -> tuple[str, str]:
    if llm_fn is None:
        return chat_with_model(
            messages, max_tokens=2400, temperature=0.45, timeout=45
        )
    sig = inspect.signature(llm_fn)
    params = sig.parameters
    accepts_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kw: dict[str, Any] = {}
    if accepts_kw or "max_tokens" in params:
        kw["max_tokens"] = 2400
    if accepts_kw or "temperature" in params:
        kw["temperature"] = 0.45
    if accepts_kw or "timeout" in params:
        kw["timeout"] = 45
    res = llm_fn(messages, **kw)
    if isinstance(res, tuple):
        content = str(res[0] or "") if len(res) >= 1 else ""
        model = str(res[1] or "custom") if len(res) >= 2 else "custom"
        return content, model
    if isinstance(res, Mapping):
        content = str(res.get("content") or res.get("text") or res.get("step1_text") or "")
        model = str(res.get("model") or "custom")
        return content, model
    return str(res or ""), "custom"


def generate_v3_step1_llm(
    lead: Mapping[str, Any],
    *,
    lang: Literal["ru", "en"],
    llm_fn: Callable[..., Any] | None = None,
    max_attempts: int = 3,
    forbidden_domains: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Generate and strictly validate SoftUGC v3 Step 1 via LLM, falling back cleanly only on total failure."""
    messages = build_v3_step1_messages(lead, lang=lang)
    ctx = _extract_dossier_summary_for_prompt(lead, lang=lang)
    first_name_hint = ctx["first_name"]
    allow_tier1 = (lang == "en") or (ctx.get("market_scope") == "international")
    attempts_limit = max(1, int(max_attempts))
    last_reason = "no_attempts"
    model_used = ""

    for attempt in range(1, attempts_limit + 1):
        try:
            raw_out, model_used = _call_llm_raw(llm_fn, list(messages))
        except (
            RuntimeError,
            OSError,
            ValueError,
            TypeError,
            urllib.error.URLError,
            http.client.HTTPException,
        ) as exc:
            last_reason = f"llm_error:{exc}"
            raw_out = ""
            logger.warning("SoftUGC v3 LLM attempt %d failed: %s", attempt, exc)

        cleaned = _strip_llm_wrapping(raw_out)
        ok, reason = validate_v3_step1(
            cleaned,
            lang=lang,
            forbidden_domains=forbidden_domains,
            allow_tier1=allow_tier1,
        )
        if ok:
            return {
                "ok": True,
                "step1_text": cleaned,
                "source": "llm",
                "model": model_used,
                "attempts": attempt,
                "branch": ctx["branch"],
                "reason": "",
            }

        last_reason = reason
        if attempt < attempts_limit:
            err_tags: list[str] = []
            if lang == "ru" and has_latin_name_in_ru_greeting(cleaned):
                err_tags.append("latin_name_in_ru_greeting")
            if has_non_person_greeting_name(cleaned, lang):
                err_tags.append("non_person_greeting_name")
            tag_prefix = f"[{', '.join(err_tags)}] " if err_tags else ""
            if lang == "ru":
                tier_rule = "" if allow_tier1 else " ZERO 'Tier-1' mentions."
                extra_hint = (
                    "Strictly use formal 'вы / вас / вам / ваш' (ZERO 'ты/твой/тебе'). "
                    "ZERO Meta Pixel/пиксель/ретаргетинг/клипперы/накладываем поверх/Интересно обсудить/Рассказать подробнее."
                    f"{tier_rule} "
                    + (
                        f"Open with 'Привет, {first_name_hint}!' or 'Привет!' (Cyrillic only)."
                        if first_name_hint
                        else "Omit the name completely and open strictly with 'Привет!' (no name/brand)."
                    )
                )
            else:
                extra_hint = (
                    "Do NOT use weak CTAs ('Worth exploring?', 'Open to a quick look?', 'Worth a quick look?', 'Worth seeing how this plugs in?'). "
                    "End with a concrete acquisition-layer CTA like 'Would you be open to testing this as an extra acquisition layer?'. "
                    + (
                        f"Open with 'Hey {first_name_hint},' or 'Hey,'."
                        if first_name_hint
                        else "Omit the name completely and open strictly with 'Hey,' (no name/brand)."
                    )
                )
            if cleaned:
                messages.append({"role": "assistant", "content": cleaned})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Validation failed / Rejected because: {tag_prefix}{last_reason}. Rewrite from scratch fixing that exact error. "
                        f"{extra_hint} Keep 140-520 chars, end with '?', ZERO URLs, ZERO — or --, "
                        "ZERO refund, ZERO 3 demo reels."
                    ),
                }
            )

    fallback = build_v3_fallback_step1(lead, lang=lang)
    return {
        "ok": False,
        "step1_text": fallback,
        "source": "deterministic_fallback",
        "model": model_used,
        "attempts": attempts_limit,
        "branch": ctx["branch"],
        "reason": last_reason,
    }


def generate_v3_sequence_for_lead(
    lead: Mapping[str, Any],
    *,
    lang: Literal["ru", "en"],
    llm_fn: Callable[..., Any] | None = None,
    use_llm: bool = True,
    forbidden_domains: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Generate complete validated SoftUGC v3 Step 1 / Step 2 / Step 3 payload for one lead."""
    dossier = lead.get("dossier") if isinstance(lead.get("dossier"), Mapping) else {}
    ctx = _extract_dossier_summary_for_prompt(lead, lang=lang)
    brand = ctx["brand"]
    buyer_type = ctx["buyer_type"]
    branch = ctx["branch"]

    if use_llm:
        s1_res = generate_v3_step1_llm(
            lead,
            lang=lang,
            llm_fn=llm_fn,
            forbidden_domains=forbidden_domains,
        )
        step1_text = s1_res["step1_text"]
        pers_source = s1_res["source"]
        model_used = s1_res["model"]
        attempts = int(s1_res["attempts"])
        fallback_reason = s1_res["reason"]
    else:
        step1_text = build_v3_fallback_step1(lead, lang=lang)
        pers_source = "deterministic_fallback"
        model_used = ""
        attempts = 0
        fallback_reason = ""

    lead_name_s = fix_utf8_mojibake(
        str(
            lead.get("live_tg_name")
            or lead.get("name")
            or lead.get("first_name")
            or ""
        )
    ).strip()
    step2_text = build_v3_step2(lang, brand=brand, buyer_type=buyer_type, lead_name=lead_name_s)
    step3_text = build_v3_step3(lang, brand=brand, buyer_type=buyer_type, lead_name=lead_name_s)
    return {
        "language": lang,
        "copy_profile": "softugc_v3_ru" if lang == "ru" else "softugc_v3",
        "branch": branch,
        "step1_text": step1_text,
        "step2_text": step2_text,
        "step3_text": step3_text,
        "personalization_source": pers_source,
        "llm_model": model_used,
        "attempts": attempts,
        "fallback_reason": fallback_reason,
    }
