#!/usr/bin/env python3
"""Single Source of Truth (SSOT) for SoftUGC v3 outbound copy, LLM prompts, and validators.

Approved SoftUGC v3 positioning (2026-12-11):
  - Core model: "Pay for views, not videos" + "Clipping needs footage. We don't."
  - Geo wording: strictly "50-60% Tier-1 audience" (never "50%+ US").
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
import urllib.error

try:
    from leadgen.greeting_names import (
        has_latin_name_in_ru_greeting,
        has_non_person_greeting_name,
        resolve_greeting_first_name,
        validate_greeting,
    )
    from leadgen.lead_dossier import select_outreach_branch
    from leadgen.relay_route import chat_with_model
except ImportError:
    from greeting_names import (  # type: ignore[no-redef]
        has_latin_name_in_ru_greeting,
        has_non_person_greeting_name,
        resolve_greeting_first_name,
        validate_greeting,
    )
    from lead_dossier import select_outreach_branch  # type: ignore[no-redef]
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
_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_NEUTRAL_TECH_TOKENS_RE = re.compile(
    r"\b(?:SoftUGC|AI|UGC|Tier-?1|Meta|Pixel|Ad\s+Library|TikTok|Reels|Shorts|Instagram|YouTube|"
    r"App\s+Store|Google\s+Play|CPM|CTR|KPI|ROI|B2B|D2C|SaaS|App|Web3|TG|USD|XPLabs|Animus|Kurilo|Cars)\b",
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
            "Send a 60-sec Loom or clean screenshot of a live client dashboard (50-60% Tier-1 audience) "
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
            "(50-60% Tier-1 аудитории) + 1 строку привязки из досье + 2 слота на 15-мин созвон "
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


def _clean_brand_for_copy(lead: Mapping[str, Any], dossier: Mapping[str, Any] | None = None) -> str:
    d = dossier or (lead.get("dossier") if isinstance(lead.get("dossier"), Mapping) else {}) or {}
    site = d.get("site") if isinstance(d.get("site"), Mapping) else {}
    app_store = d.get("app_store") if isinstance(d.get("app_store"), Mapping) else {}
    dead_raw = str(lead.get("dead_website") or "").strip().lower()
    dead_host = re.sub(r"^https?://(?:www\.)?", "", dead_raw).split("/", 1)[0]

    for raw in (lead.get("company"), app_store.get("app_name")):
        cand = str(raw or "").strip()
        cand_low = cand.lower()
        if not cand or cand.startswith("@") or "://" in cand or cand_low.startswith("www.") or len(cand) > 48:
            continue
        if _URL_IN_COPY_RE.search(cand):
            continue
        if dead_host and (cand_low == dead_host or dead_host in cand_low):
            continue
        return cand
    dom = str(site.get("domain") or "").strip()
    if dom and (not dead_host or dom.lower() != dead_host):
        root = dom.split(".")[0]
        if len(root) >= 2:
            return root.capitalize() if root.islower() else root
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

    branch = select_outreach_branch(dossier) if dossier else "C"
    brand = _clean_brand_for_copy(lead, dossier)

    raw_name = str(
        lead.get("live_tg_name")
        or lead.get("name")
        or lead.get("first_name")
        or ""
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
        hero_offer = str(
            site.get("hero_offer")
            or lead.get("live_site_title")
            or lead.get("live_site_description")
            or ""
        ).strip()[:160]

    ad_angles = [str(a).strip() for a in (meta.get("ad_angles") or []) if str(a).strip()][:2]
    bio_hint = str(lead.get("live_tg_bio") or lead.get("bio") or "").strip()
    bio_hint = re.sub(r"https?://\S+", "", bio_hint).strip()[:180]
    angle_hint = str(lead.get("their_angle") or lead.get("product_desc") or "").strip()
    angle_hint = re.sub(r"https?://\S+", "", angle_hint).strip()[:180]
    personal_channel = str(lead.get("personal_channel") or "").strip()[:220]
    sample = str(lead.get("sample") or "").strip()[:220]
    group_ref = str(lead.get("group") or lead.get("group_username") or "").strip()[:120]
    company_raw = str(lead.get("company") or brand or "").strip()[:80]
    live_title = "" if is_dead_rescued else str(lead.get("live_site_title") or site.get("title") or "").strip()[:160]
    live_desc = "" if is_dead_rescued else str(lead.get("live_site_description") or site.get("meta_description") or "").strip()[:200]

    payload_ctx: dict[str, Any] = {
        "language": lang,
        "target_language": lang,
        "branch": branch,
        "buyer_type": str(lead.get("buyer_type") or "buyer").strip().lower() or "buyer",
        "first_name": first_name,
        "brand": brand,
        "company": company_raw,
        "website": "" if is_dead_rescued else str(lead.get("website") or site.get("final_url") or "").strip()[:160],
        "site_domain": "" if is_dead_rescued else str(site.get("domain") or ""),
        "hero_offer": hero_offer,
        "live_site_title": live_title,
        "live_site_description": live_desc,
        "meta_pixel": bool(pixels.get("meta_pixel")),
        "tiktok_pixel": bool(pixels.get("tiktok_pixel")),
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

    if branch == "A":
        branch_guidance = (
            "BRANCH A (Paid Ads + Meta Pixel Synergy): "
            "Anchor strictly on their verified active Meta Ads count / ad_angles or detected Meta Pixel + hero_offer. "
            "Pitch layering 2M+ guaranteed Tier-1 organic views/mo (50-60% Tier-1 audience) on top of their winning ad angles "
            "across our own TikTok/Reels/Shorts network (zero filming needed), so their existing Meta Pixel retargeting closes "
            "that extra warm website/app traffic. NEVER claim retargeting video viewers from our accounts."
        )
    elif branch == "B":
        branch_guidance = (
            "BRANCH B (Mobile App): "
            "Anchor strictly on their verified app_name (and rating_count if >0). "
            "Pitch layering 2M+ guaranteed Tier-1 organic views/mo (50-60% Tier-1 audience) on top of their app positioning "
            "across our owned TikTok/Reels/Shorts network (no shoots, no clippers) to drive warm app installs."
        )
    else:
        branch_guidance = (
            "BRANCH C (Product / Website Funnel): "
            "Anchor strictly on 1 concrete verified product detail from hero_offer, angle_hint, or bio_hint "
            "(NEVER invent details, NEVER mention dead domains). "
            "Pitch layering 2M+ guaranteed Tier-1 organic views/mo (50-60% Tier-1 audience) on top of their current funnel "
            "across our owned TikTok/Reels/Shorts network without shoots or clippers (pay for views, not videos)."
        )

    if is_agency:
        branch_guidance += (
            " AGENCY OVERRIDE: Frame as white-label 2M+ guaranteed Tier-1 organic views/mo on our owned network "
            "for their client retainers with zero filming or clipper overhead."
        )

    if lang == "ru":
        lang_rules = (
            "- ЯЗЫК: Строго живой деловой русский (ru). Обращение СТРОГО на «вы / вас / вам / ваш»! "
            "ЗАПРЕЩЕНЫ любые формы на «ты» (ты, твой, тебе, тебя, можешь, хочешь, крутишь, льёшь, смотри).\n"
            "- ПРИВЕТСТВИЕ: ВСЕГДА начинай сообщение с короткого естественного приветствия для Telegram: "
            "если `first_name` непустой, начни строго с «Привет, <first_name>!» или «<first_name>, привет!», "
            "НИКОГДА не пиши латинские буквы в русском приветствии (NEVER write Latin letters in the Russian greeting, используй только кириллицу, без КАПСА). "
            "Если `first_name` пустой, НИКОГДА не угадывай и не используй бренд/ник, начни строго с «Привет!».\n"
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
        "  * ZERO em-dashes (—) or double-hyphens (--) or braces ({{ / }})\n"
        "  * ZERO mention of 'refund', 'money-back', 'рефанд', 'возврат' (save guarantee for Step 3)\n"
        "  * ZERO mention of '3 demo reels', '3 free videos', '3 примера', 'бесплатных ролика'\n"
        "  * ZERO revshare/CPA, ZERO '50%+ US' (always say '50-60% Tier-1'), ZERO '183.5M', ZERO legacy brand names\n"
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
    if _STEP1_REFUND_RE.search(s):
        return False, "refund wording belongs in Step 3, not Step 1"
    if _STEP1_FREE_DEMO_RE.search(s):
        return False, "3 free/demo reels offer is banned in SoftUGC v3"
    if _FORBIDDEN_CLICHE_RE.search(s):
        return False, "forbidden cliche / fake compliment / organic criticism"
    if _INSUFFICIENT_INFO_RE.search(s):
        return False, "AI refusal text detected"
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

    def _fit_560(txt: str) -> str:
        clean = sanitize_v3_copy_text(txt)
        if len(clean) <= 560:
            return clean
        return clean[:555].rstrip(" ,;:-") + "?"

    if lang == "ru":
        greet = f"Привет, {first_name}!" if first_name else "Привет!"
        subj = brand or "вашего проекта"
        if is_agency:
            body = (
                f"{greet} Посмотрели портфель {subj}. "
                "Мы в SoftUGC даём агентствам white-label поток органических AI-роликов на нашей сетке "
                "TikTok, Reels и Shorts с гарантией от 2M просмотров в месяц (50-60% Tier-1 аудитории) "
                "под клиентские ретейнеры, без съёмок и клипперов. "
                "Подсказать, как это встраивается в ваши клиентские проекты?"
            )
            return _fit_560(body)

        if branch == "A":
            if ads_count > 0 and ad_angles:
                anchor = f"заметили {ads_count} активных объявлений в Meta Ads по {subj}"
            elif ctx["meta_pixel"] and brand:
                anchor = f"видим, что у {brand} установлен Meta Pixel и идёт платный трафик"
            else:
                anchor = f"видим, что {subj} активно работает с рекламой в Meta"
            anchor_cap = anchor[0].upper() + anchor[1:]
            body = (
                f"{greet} {anchor_cap}. "
                "Мы накладываем 2M+ гарантированных органических просмотров в месяц (50-60% Tier-1 аудитории) "
                "поверх ваших рабочих рекламных связок на нашей сетке TikTok, Reels и Shorts без съёмок, "
                "чтобы ваш Meta Pixel дожимал дополнительный тёплый трафик на сайте и в поиске. "
                "Интересно посмотреть, как это встраивается в вашу воронку?"
            )
            return _fit_560(body)

        if branch == "B":
            app_lbl = app_name or subj
            body = (
                f"{greet} Изучили приложение {app_lbl}. "
                "Мы в SoftUGC даём 2M+ гарантированных органических просмотров в месяц (50-60% Tier-1 аудитории) "
                "на нашей собственной сетке TikTok, Reels и Shorts без съёмок и клипперов, "
                "чтобы приводить тёплый трафик и установки с оплатой только за просмотры. "
                "Показать, как это работает на живых кейсах?"
            )
            return _fit_560(body)

        detail = hero or ctx["angle_hint"] or ""
        if detail and len(detail) > 70:
            detail = detail[:67].rstrip(" ,;:-")
        if brand and detail:
            anchor = f"Изучили сайт {brand} ({detail})."
        elif brand:
            anchor = f"Посмотрели продукт {brand}."
        else:
            anchor = "Изучили ваш продукт и текущую воронку."
        body = (
            f"{greet} {anchor} "
            "Мы в SoftUGC даём 2M+ гарантированных органических просмотров в месяц (50-60% Tier-1 аудитории) "
            "на нашей сетке TikTok, Reels и Shorts без съёмок и ручного клиппинга: оплата только за реальные просмотры. "
            "Интересно посмотреть, как это встраивается в вашу воронку?"
        )
        return _fit_560(body)

    # EN
    greet = f"Hey {first_name}," if first_name else "Hey,"
    subj = brand or "your brand"
    if is_agency:
        body = (
            f"{greet} checked out {subj}. "
            "We run SoftUGC as a white-label engine delivering 2M+ guaranteed Tier-1 organic views/mo "
            "(50-60% Tier-1 audience) across our owned TikTok/Reels/Shorts network for agency retainers, "
            "with zero filming or clipper overhead. Worth seeing how this plugs into your client roster?"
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
            "At SoftUGC we layer 2M+ guaranteed organic views/mo (50-60% Tier-1 audience) on top of your winning ad angles "
            "across our owned TikTok, Reels and Shorts network with no filming needed, so your existing Meta Pixel "
            "retargeting can close that extra warm site traffic. Worth seeing how this plugs into your funnel?"
        )
        return _fit_560(body)

    if branch == "B":
        app_lbl = app_name or subj
        body = (
            f"{greet} looked at {app_lbl}. "
            "At SoftUGC we layer 2M+ guaranteed organic views/mo (50-60% Tier-1 audience) across our owned TikTok, Reels "
            "and Shorts network with zero filming or manual clipping, so you pay for real views driving high-intent "
            "installs. Worth seeing how this plugs into your funnel?"
        )
        return _fit_560(body)

    detail = hero or ctx["angle_hint"] or ""
    if detail and len(detail) > 68:
        detail = detail[:65].rstrip(" ,;:-")
    if brand and detail:
        anchor = f"looked at {brand} ({detail})."
    elif brand:
        anchor = f"checked out what you're building at {brand}."
    else:
        anchor = "checked out your product funnel."
    body = (
        f"{greet} {anchor} "
        "At SoftUGC we layer 2M+ guaranteed organic views/mo (50-60% Tier-1 audience) on top of your funnel across our "
        "owned TikTok, Reels and Shorts network without shoots or clippers: you pay for views, not videos. "
        "Worth seeing how this plugs into your funnel?"
    )
    return _fit_560(body)


def build_v3_step2(
    lang: Literal["ru", "en"],
    *,
    brand: str = "",
    buyer_type: str = "buyer",
) -> str:
    """SoftUGC v3 Step 2 (+72h): address bots/clippers skepticism + real cases + live Tier-1 dashboard."""
    del buyer_type
    clean_brand = str(brand or "").strip()
    if lang == "ru":
        target = f"для {clean_brand}" if clean_brand else "для вашего проекта"
        return sanitize_v3_copy_text(
            f"Поднимаю сообщение по органике {target}. "
            "Сразу уточню: это не боты и не биржа клипперов, мы сами делаем нативные ролики с нуля на своей "
            "сетке аккаунтов и перед стартом вы утверждаете 3-5 сэмплов.\n\n"
            "На живых кейсах уже дали XPLabs 8M просмотров за 90 дней (9,800 установок) и Animus 700K просмотров "
            "за 30 дней (36 продаж). Могу скинуть скрин живого клиентского дашборда с 50-60% Tier-1 аудитории, актуально?"
        )
    target = f"for {clean_brand}" if clean_brand else "for your team"
    return sanitize_v3_copy_text(
        f"Bumping this with quick proof {target}. "
        "No bots and no clipper herding: we produce original native videos from scratch across our own network, "
        "and you approve 3-5 samples once before anything scales.\n\n"
        "Recent verified runs: XPLabs hit 8M views in 90d (9,800 installs) and Animus did 700K views in 30d (36 buyers). "
        "Happy to drop a screenshot of a live client dashboard showing 50-60% Tier-1 reach, worth a look?"
    )


def build_v3_step3(
    lang: Literal["ru", "en"],
    *,
    brand: str = "",
    buyer_type: str = "buyer",
) -> str:
    """SoftUGC v3 Step 3 (+96h after Step 2): proportional refund guarantee + 500K/30d/$1,500 Test tier."""
    del buyer_type
    clean_brand = str(brand or "").strip()
    if lang == "ru":
        target = f"для {clean_brand}" if clean_brand else "для вашего проекта"
        return sanitize_v3_copy_text(
            f"Последний короткий фоллоуап {target}. "
            "Чтобы не заходить сразу в крупный пакет, можно начать с разового теста: 500K просмотров за 30 дней "
            "за $1,500 с 50-60% Tier-1 аудитории. При недоборе сначала бесплатно докручиваем просмотры, а если "
            "всё равно остаётся разница, возвращаем пропорциональную сумму.\n\n"
            "Если тема органики сейчас не в приоритете, не буду больше отвлекать. Удачного запуска!"
        )
    target = f"for {clean_brand}" if clean_brand else "for your funnel"
    return sanitize_v3_copy_text(
        f"Closing the loop here {target}. "
        "If a full 2M monthly package is bigger than what you want to test right now, we offer a one-time Test "
        "tier: 500K guaranteed views over 30 days for $1,500 (50-60% Tier-1 audience). If we ever fall short, we "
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
            cleaned, lang=lang, forbidden_domains=forbidden_domains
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
                extra_hint = (
                    "Strictly use formal 'вы / вас / вам / ваш' (ZERO 'ты/твой/тебе'). "
                    + (
                        f"Open with 'Привет, {first_name_hint}!' or 'Привет!' (Cyrillic only)."
                        if first_name_hint
                        else "Omit the name completely and open strictly with 'Привет!' (no name/brand)."
                    )
                )
            else:
                extra_hint = (
                    f"Open with 'Hey {first_name_hint},' or 'Hey,'."
                    if first_name_hint
                    else "Omit the name completely and open strictly with 'Hey,' (no name/brand)."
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
    brand = _clean_brand_for_copy(lead, dossier)
    buyer_type = str(lead.get("buyer_type") or "buyer").strip().lower() or "buyer"
    branch = select_outreach_branch(dossier) if dossier else "C"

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

    step2_text = build_v3_step2(lang, brand=brand, buyer_type=buyer_type)
    step3_text = build_v3_step3(lang, brand=brand, buyer_type=buyer_type)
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
