#!/usr/bin/env python3
"""Pay-per-call treg Apollo B2B whale & tech-stack discovery vein ($0/mo SaaS).

3-stage cost-optimized funnel powered by `treg` (replacing Store Leads,
BuiltWith, and Prospeo subscriptions):
1. `apollo.companies.search` ($0.026/page) — filters companies by tech stack,
   headcount/revenue proxies, geo, and vertical keywords across SoftUGC's
   5 locked verticals:
     - `d2c_ecom`: D2C / E-com whales (Shopify Plus, Klaviyo, Triple Whale,
       TikTok Pixel, $500k+/mo revenue proxy)
     - `consumer_ai_apps`: Consumer AI & Mobile Apps (RevenueCat, AppLovin,
       AppsFlyer, Adjust, iOS/Android)
     - `gcc_mena`: GCC / MENA brands (UAE, Saudi Arabia, Qatar, Kuwait, Bahrain)
     - `prop_fintech_igaming`: Prop Trading / Fintech / iGaming
     - `crypto_web3_ton`: Crypto / Web3 / TON
2. `apollo.people.search` (FREE) — finds decision-makers (Founder, Co-Founder,
   CEO, CMO, Head of Growth, VP Growth, Head of Marketing, Performance Marketing)
   per discovered company domain without spending credits.
3. `apollo.people.bulk_enrich` ($0.026 per matched person = $0.26 per 10-person batch)
   — enriches deduped, agency-filtered LPRs in strict batches of <=10 to obtain
   verified work emails, LinkedIn URLs, titles, and geo.

Strict guards:
- Every paid call is gated by `allow_paid`, `BUDGET_PAID_ALLOWED`, and
  `budget_guard_fn` (graceful degradation with `skipped_budget=True`).
- Rejects agencies, consultancies, recruiting/staffing firms, and non-LPR roles.
- Enforces Private-DM-Only Sacred Invariant: `*bot`, channel, group, and
  brand/support aliases NEVER enter `username`, `telegram_username`, or
  `tg_username`.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import contextlib
from datetime import date, timedelta
import hashlib
import inspect
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Any
from urllib.parse import urlparse

try:
    from leadgen.supply_side import (
        is_invalid_product_name,
        is_platform_or_social_url,
        is_rejected_buyer_category,
        is_supply_side,
        is_whale_rejected_category,
    )
    from leadgen.treg_client import call_with_cost as treg_call_with_cost, check_treg_ready
except ImportError:  # pragma: no cover - direct script execution fallback
    from supply_side import (  # type: ignore[no-redef]
        is_invalid_product_name,
        is_platform_or_social_url,
        is_rejected_buyer_category,
        is_supply_side,
        is_whale_rejected_category,
    )
    from treg_client import call_with_cost as treg_call_with_cost, check_treg_ready  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

LEAD_SOURCE = "treg_apollo"
SEGMENT = "whale"

ENDPOINT_COMPANIES_SEARCH = "apollo.companies.search"
ENDPOINT_PEOPLE_SEARCH = "apollo.people.search"
ENDPOINT_PEOPLE_BULK_ENRICH = "apollo.people.bulk_enrich"

COST_COMPANIES_SEARCH_USD = 0.026
COST_PEOPLE_SEARCH_USD = 0.0
COST_BULK_ENRICH_PER_PERSON_USD = 0.026
BULK_ENRICH_BATCH_SIZE = 10
COST_BULK_ENRICH_BATCH_USD = round(COST_BULK_ENRICH_PER_PERSON_USD * BULK_ENRICH_BATCH_SIZE, 6)
DEFAULT_MAX_PEOPLE_PER_COMPANY = 2
SEEN_DAYS = 90
DEFAULT_LIVE_RUN_SAFETY_CAP_USD = 0.50
DEFAULT_APOLLO_DAILY_CAP_USD = 3.50


def _resolve_apollo_daily_cap_usd(
    cfg: Mapping[str, Any] | None = None,
    override: float | None = None,
) -> float:
    if override is not None:
        return max(0.0, float(override))
    env_raw = os.getenv("APOLLO_DAILY_CAP_USD", "").strip()
    if env_raw:
        try:
            return max(0.0, float(env_raw))
        except ValueError:
            pass
    if isinstance(cfg, Mapping):
        for sect_key, val_key in (("treg_apollo", "daily_cap_usd"), ("enrichment", "apollo_daily_cap_usd")):
            sect = cfg.get(sect_key)
            if isinstance(sect, Mapping) and sect.get(val_key) is not None:
                try:
                    return max(0.0, float(sect[val_key]))
                except (TypeError, ValueError):
                    pass
    return DEFAULT_APOLLO_DAILY_CAP_USD

TARGET_LPR_TITLES: tuple[str, ...] = (
    "Founder",
    "Co-Founder",
    "CEO",
    "CMO",
    "Head of Growth",
    "VP Growth",
    "Head of Marketing",
    "Performance Marketing",
)

TARGET_LPR_SENIORITIES: tuple[str, ...] = (
    "owner",
    "founder",
    "c_suite",
    "vp",
    "head",
    "director",
)

DEFAULT_VERTICALS: tuple[str, ...] = (
    "d2c_ecom",
    "consumer_ai_apps",
    "gcc_mena",
    "prop_fintech_igaming",
    "crypto_web3_ton",
)

VERTICAL_CONFIGS: dict[str, dict[str, Any]] = {
    "d2c_ecom": {
        "label": "D2C / E-com Whales",
        "category": "E-com / D2C",
        "technology_uids": (
            "shopify_plus",
            "klaviyo",
            "triple_whale",
            "tiktok_pixel",
        ),
        "revenue_min": 6_000_000,  # $500k+/mo proxy ($6M+/yr annual revenue)
        "employee_ranges": ("11,20", "21,50", "51,100", "101,200", "201,500"),
        "locations": (),
        "keyword_tags": (
            "e-commerce",
            "direct to consumer",
            "d2c",
            "skincare",
            "supplements",
            "cosmetics",
            "wellness",
            "tiktok shop",
        ),
    },
    "consumer_ai_apps": {
        "label": "Consumer AI & Mobile Apps",
        "category": "SaaS / AI app",
        "technology_uids": (
            "revenuecat",
            "applovin",
            "appsflyer",
            "adjust",
        ),
        "revenue_min": None,
        "employee_ranges": ("11,20", "21,50", "51,100", "101,200", "201,500"),
        "locations": (),
        "keyword_tags": (
            "mobile app",
            "ios",
            "android",
            "consumer ai",
            "artificial intelligence",
            "subscription app",
            "ai app",
        ),
    },
    "gcc_mena": {
        "label": "GCC / MENA Brands",
        "category": "GCC / MENA Brand",
        "technology_uids": (
            "shopify_plus",
            "shopify",
            "klaviyo",
            "tiktok_pixel",
            "appsflyer",
        ),
        "revenue_min": None,
        "employee_ranges": ("11,20", "21,50", "51,100", "101,200", "201,500"),
        "locations": (
            "United Arab Emirates",
            "Saudi Arabia",
            "Qatar",
            "Kuwait",
            "Bahrain",
        ),
        "keyword_tags": (
            "e-commerce",
            "consumer brand",
            "d2c",
            "beauty",
            "cosmetics",
            "perfume",
            "mobile app",
            "fintech",
            "clinic",
        ),
    },
    "prop_fintech_igaming": {
        "label": "Prop Trading / Fintech / iGaming",
        "category": "Prop Trading / Fintech / iGaming",
        "technology_uids": (
            "appsflyer",
            "adjust",
            "mixpanel",
            "segment",
            "stripe",
        ),
        "revenue_min": None,
        "employee_ranges": ("11,20", "21,50", "51,100", "101,200", "201,500"),
        "locations": (),
        "keyword_tags": (
            "prop trading",
            "proprietary trading",
            "funded trading",
            "fintech",
            "trading platform",
            "forex",
            "igaming",
        ),
    },
    "crypto_web3_ton": {
        "label": "Crypto / Web3 / TON",
        "category": "Crypto / Web3",
        "technology_uids": (
            "cloudflare",
            "mixpanel",
            "segment",
            "amplitude",
        ),
        "revenue_min": None,
        "employee_ranges": ("11,20", "21,50", "51,100", "101,200", "201,500"),
        "locations": (),
        "keyword_tags": (
            "crypto",
            "web3",
            "ton",
            "blockchain",
            "defi",
            "crypto exchange",
            "crypto wallet",
        ),
    },
}

_VERTICAL_ALIASES: dict[str, str] = {
    "d2c_ecom": "d2c_ecom",
    "d2c": "d2c_ecom",
    "ecom": "d2c_ecom",
    "ecommerce": "d2c_ecom",
    "d2c_whales": "d2c_ecom",
    "shopify_plus": "d2c_ecom",
    "shopify": "d2c_ecom",
    "consumer_ai_apps": "consumer_ai_apps",
    "consumer_ai": "consumer_ai_apps",
    "mobile_apps": "consumer_ai_apps",
    "ai_apps": "consumer_ai_apps",
    "apps": "consumer_ai_apps",
    "consumer_apps": "consumer_ai_apps",
    "gcc_mena": "gcc_mena",
    "gcc": "gcc_mena",
    "mena": "gcc_mena",
    "uae": "gcc_mena",
    "saudi": "gcc_mena",
    "prop_fintech_igaming": "prop_fintech_igaming",
    "prop_trading": "prop_fintech_igaming",
    "prop_fintech": "prop_fintech_igaming",
    "prop": "prop_fintech_igaming",
    "fintech": "prop_fintech_igaming",
    "igaming": "prop_fintech_igaming",
    "crypto_web3_ton": "crypto_web3_ton",
    "crypto": "crypto_web3_ton",
    "web3": "crypto_web3_ton",
    "ton": "crypto_web3_ton",
    "crypto_web3": "crypto_web3_ton",
    "defi": "crypto_web3_ton",
}

_TECH_CANONICAL_NAMES: dict[str, str] = {
    "shopify_plus": "Shopify Plus",
    "shopify": "Shopify",
    "klaviyo": "Klaviyo",
    "triple_whale": "Triple Whale",
    "triplewhale": "Triple Whale",
    "tiktok_pixel": "TikTok Pixel",
    "tiktok_ads": "TikTok Pixel",
    "revenuecat": "RevenueCat",
    "applovin": "AppLovin",
    "appsflyer": "AppsFlyer",
    "adjust": "Adjust",
    "mixpanel": "Mixpanel",
    "segment": "Segment",
    "amplitude": "Amplitude",
    "stripe": "Stripe",
    "cloudflare": "Cloudflare",
    "meta_pixel": "Meta Pixel",
    "facebook_pixel": "Meta Pixel",
    "recharge": "Recharge",
    "gorgias": "Gorgias",
    "attentive": "Attentive",
    "braze": "Braze",
    "onesignal": "OneSignal",
    "branch": "Branch",
}

_COUNTRY_TO_ISO2: dict[str, str] = {
    "united arab emirates": "AE",
    "uae": "AE",
    "dubai": "AE",
    "abu dhabi": "AE",
    "saudi arabia": "SA",
    "ksa": "SA",
    "riyadh": "SA",
    "jeddah": "SA",
    "qatar": "QA",
    "doha": "QA",
    "kuwait": "KW",
    "bahrain": "BH",
    "oman": "OM",
    "egypt": "EG",
    "jordan": "JO",
    "united states": "US",
    "united states of america": "US",
    "usa": "US",
    "us": "US",
    "united kingdom": "GB",
    "uk": "GB",
    "great britain": "GB",
    "england": "GB",
    "canada": "CA",
    "australia": "AU",
    "germany": "DE",
    "france": "FR",
    "netherlands": "NL",
    "spain": "ES",
    "italy": "IT",
    "switzerland": "CH",
    "sweden": "SE",
    "ireland": "IE",
    "singapore": "SG",
    "hong kong": "HK",
    "israel": "IL",
    "cyprus": "CY",
    "malta": "MT",
    "estonia": "EE",
    "poland": "PL",
    "czech republic": "CZ",
    "czechia": "CZ",
    "turkey": "TR",
    "india": "IN",
    "brazil": "BR",
    "mexico": "MX",
    "japan": "JP",
    "south korea": "KR",
}

_REJECTED_APOLLO_INDUSTRIES: frozenset[str] = frozenset(
    {
        "marketing and advertising",
        "marketing & advertising",
        "advertising services",
        "public relations and communications",
        "public relations and communications services",
        "public relations",
        "staffing and recruiting",
        "staffing & recruiting",
        "human resources",
        "human resources services",
        "executive search",
        "executive search services",
        "management consulting",
        "business consulting and services",
        "outsourcing/offshoring",
        "outsourcing and offshoring consulting",
        "market research",
        "events services",
        "translation and localization",
        "design services",
        "graphic design",
        "media production",
        "online audio and video media",
        "law practice",
        "legal services",
        "accounting",
        "real estate",
        "construction",
        "civil engineering",
        "higher education",
        "non-profit organization management",
        "government administration",
    }
)

_AGENCY_COMPANY_NAME_RE = re.compile(
    r"\b(?:"
    r"agenc(?:y|ies)|consultanc(?:y|ies)|consulting|consultants?|"
    r"recruit(?:ing|ment|ers?)|staffing|headhunt(?:ing|ers?)|"
    r"talent\s+(?:acquisition|partners?|solutions?|search|group|agency)|"
    r"executive\s+search|outsourc(?:ing|ed)|offshor(?:ing|e)|"
    r"smma|media\s+buying|pr\s+firm|lead\s*gen(?:eration)?|"
    r"dev\s*shop|software\s+house|creative\s+studio|digital\s+studio|"
    r"marketing\s+(?:studio|partners?|group|solutions?|collective|house)|"
    r"growth\s+(?:partners?|collective|advisors?|advisory)|"
    r"advisory\s+(?:firm|group|partners?)"
    r")\b",
    re.I,
)

_AGENCY_DESCRIPTION_RE = re.compile(
    r"(?<!no )(?<!without )(?<!without an )(?<!replace )(?<!replaces )(?<!replacing )"
    r"\b(?:"
    r"(?:full[- ]service|digital|creative|marketing|growth|performance|paid\s+social|paid\s+media|"
    r"ugc|influencer|pr|seo|ppc|smm|web3|crypto|shopify|ecommerce|e-commerce|branding|advertising|"
    r"lead\s+generation|content|video|social\s+media|recruiting|recruitment|staffing|talent|hr|"
    r"outsourcing|software\s+development|web\s+development|app\s+development)\s+"
    r"(?:agenc(?:y|ies)|consultanc(?:y|ies)|firm|firms|company|shop|studio|partners?)|"
    r"management\s+consult(?:ing|ancy)|business\s+consult(?:ing|ancy)|it\s+consult(?:ing|ancy)|"
    r"executive\s+search\s+firm|headhunting\s+firm|staffing\s+and\s+recruiting|"
    r"talent\s+recruitment|recruiting\s+firm|recruitment\s+firm|staffing\s+firm|"
    r"we\s+are\s+(?:a|an)\s+(?:[\w\-]+\s+){0,3}(?:agency|consultancy|recruiting\s+firm|staffing\s+firm|dev\s+shop)|"
    r"we\s+help\s+(?:brands|ecommerce|e-commerce|d2c|saas|web3|crypto|companies|founders|clients|stores)\s+"
    r"(?:scale|grow|acquire|hire|recruit|generate\s+leads|run\s+ads|boost\s+roas)|"
    r"fractional\s+(?:cmo|growth|marketing)|b2b\s+lead\s+generation\s+(?:agency|service)|"
    r"client\s+acquisition\s+agency|media\s+buying\s+agency|shopify\s+plus\s+agency"
    r")\b",
    re.I,
)

_FORMER_OR_NON_LPR_TITLE_RE = re.compile(
    r"\b(?:"
    r"former|ex[\s\-]+|previously|retired|"
    r"(?:executive|personal|virtual|administrative)\s+assistant|"
    r"assistant\s+to|intern\b|internship|trainee|apprentice|student|"
    r"recruiter|talent\s+acquisition|human\s+resources|\bhr\b|"
    r"customer\s+(?:support|service|success)|accountant|bookkeeper|paralegal|"
    r"software\s+engineer|backend\s+engineer|frontend\s+engineer|devops|qa\s+engineer|"
    r"sales\s+development|sdr\b|bdr\b|coordinator|specialist|analyst|associate"
    r")\b",
    re.I,
)

_LPR_TIER1_RE = re.compile(
    r"\b(?:"
    r"co[\s\-]?founders?|founders?|ceo|chief\s+executive\s+officer|"
    r"(?<!product\s)(?<!process\s)(?<!program\s)(?<!project\s)(?<!system\s)"
    r"(?<!platform\s)(?<!technical\s)(?<!data\s)(?<!account\s)owner"
    r")\b",
    re.I,
)

_LPR_TIER2_RE = re.compile(
    r"\b(?:"
    r"cmo|chief\s+marketing\s+officer|"
    r"cgo|chief\s+growth\s+officer|"
    r"head\s+of\s+(?:growth|marketing|performance(?:\s+marketing)?|user\s+acquisition|ua|"
    r"paid\s+(?:social|media|acquisition)|digital\s+marketing|acquisition|brand|demand\s+gen\w*)|"
    r"(?:vp|vice\s+president)(?:\s+of|,)?\s+(?:growth|marketing|performance(?:\s+marketing)?|"
    r"user\s+acquisition|ua|paid\s+(?:social|media|acquisition)|digital\s+marketing|acquisition)|"
    r"(?:director|lead)\s+of\s+(?:growth|marketing|performance(?:\s+marketing)?|user\s+acquisition|paid\s+social)|"
    r"(?:growth|marketing|performance\s+marketing|user\s+acquisition|paid\s+social)\s+(?:director|lead|head)|"
    r"performance\s+marketing\s+manager"
    r")\b",
    re.I,
)

_LPR_TIER3_RE = re.compile(r"\bperformance\s+marketing\b", re.I)

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_PERSONAL_TG_HANDLE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_TG_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:(s)/)?([A-Za-z0-9_+]+)(?:[/?#].*)?$",
    re.I,
)

_NON_PERSONAL_TG_SUFFIXES: tuple[str, ...] = (
    "_bot",
    "bot",
    "_official",
    "official",
    "_channel",
    "channel",
    "_news",
    "_announcements",
    "_announcement",
    "_community",
    "_group",
    "_chat",
    "_support",
    "_helpdesk",
    "_updates",
    "_alerts",
    "_hq",
    "_media",
    "_club",
    "_network",
)

_NOISE_TG_HANDLES: frozenset[str] = frozenset(
    {
        "joinchat",
        "share",
        "addstickers",
        "addemoji",
        "addlist",
        "proxy",
        "socks",
        "iv",
        "boost",
        "login",
        "contact",
        "business",
        "wallet",
        "stars",
        "premium",
        "telegram",
        "botfather",
        "news",
        "support",
        "admin",
        "info",
        "channel",
        "official",
        "community",
    }
)

_TRACKING_SUBDOMAINS: frozenset[str] = frozenset(
    {"www", "shop", "store", "app", "get", "try", "go", "lp", "web", "m", "my", "blog"}
)
_MULTI_PART_TLDS: frozenset[str] = frozenset(
    {
        "co.uk",
        "org.uk",
        "com.au",
        "com.br",
        "co.za",
        "co.nz",
        "com.sg",
        "co.il",
        "co.jp",
        "co.kr",
        "com.tr",
        "com.mx",
        "co.in",
        "com.ae",
        "com.sa",
    }
)


def _default_state_dir() -> Path:
    custom = os.getenv("LEADGEN_STATE_DIR", "").strip()
    if custom:
        return Path(custom)
    return Path("data/leadgen_state")


def _paid_env_allowed() -> bool:
    raw = os.getenv("BUDGET_PAID_ALLOWED", "").strip().lower()
    return raw not in {"0", "false", "no"}


def resolve_verticals(verticals: Sequence[str] | None) -> list[str]:
    """Resolve user/config vertical names or aliases to canonical locked vertical keys."""
    if verticals is None:
        return list(DEFAULT_VERTICALS)
    resolved: list[str] = []
    for raw in verticals:
        for piece in str(raw or "").split(","):
            norm = re.sub(r"[^a-z0-9]+", "_", piece.strip().lower()).strip("_")
            if not norm:
                continue
            canon = _VERTICAL_ALIASES.get(norm)
            if canon and canon not in resolved:
                resolved.append(canon)
    return resolved


def normalize_domain(raw: str | None) -> str:
    """Extract clean root company domain from a URL or bare host string."""
    s = str(raw or "").strip()
    if not s or " " in s or s.startswith("@"):
        return ""
    parsed = urlparse(s if "://" in s else f"https://{s}")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or "." not in host:
        return ""
    parts = [p for p in host.split(".") if p]
    if len(parts) < 2:
        return ""
    suffix_len = 2 if ".".join(parts[-2:]) in _MULTI_PART_TLDS else 1
    while len(parts) > suffix_len + 1 and parts[0] in _TRACKING_SUBDOMAINS:
        parts = parts[1:]
    dom = ".".join(parts)
    if is_platform_or_social_url(dom):
        return ""
    return dom


def normalize_website(raw: str | None, domain: str = "") -> str:
    dom = domain or normalize_domain(raw)
    if not dom:
        return ""
    return f"https://{dom}"


def normalize_linkedin_url(raw: str | None) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    m = re.search(
        r"(?:https?://)?(?:[\w\-]+\.)?linkedin\.com/(in|company)/([A-Za-z0-9_\-%.]+)",
        s,
        re.I,
    )
    if not m:
        return ""
    kind = m.group(1).lower()
    slug = m.group(2).strip("/").rstrip(".")
    if not slug:
        return ""
    return f"https://www.linkedin.com/{kind}/{slug}"


def normalize_twitter_url(raw: str | None) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    m = re.search(r"(?:https?://)?(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})(?:[/?#]|$)", s, re.I)
    if not m:
        return ""
    handle = m.group(1)
    if handle.lower() in {"home", "search", "explore", "i", "share", "intent", "hashtag"}:
        return ""
    return f"https://x.com/{handle}"


def normalize_email(raw: str | None) -> str:
    s = str(raw or "").strip().lower()
    if not s or not _EMAIL_RE.fullmatch(s):
        return ""
    local, dom = s.split("@", 1)
    if local in {"noreply", "no-reply", "donotreply", "mailer-daemon", "postmaster"}:
        return ""
    if local.startswith("email_not_unlocked") or dom in {"domain.com", "example.com", "example.org"}:
        return ""
    return s


def sanitize_personal_tg_username(raw: Any) -> str:
    """Return a clean personal Telegram username or '' — NEVER `*bot`, channels, or groups."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if "t.me/+" in text.lower() or "joinchat" in text.lower():
        return ""
    url_m = _TG_URL_RE.match(text)
    if url_m:
        if url_m.group(1):  # t.me/s/<channel> is always a public broadcast channel
            return ""
        handle = url_m.group(2)
    else:
        if "://" in text or "/" in text or " " in text:
            return ""
        handle = text.lstrip("@").strip()
    if not handle or handle.startswith("+"):
        return ""
    if not _PERSONAL_TG_HANDLE_RE.fullmatch(handle):
        return ""
    low = handle.lower()
    if low in _NOISE_TG_HANDLES:
        return ""
    if any(low.endswith(suf) for suf in _NON_PERSONAL_TG_SUFFIXES):
        return ""
    return handle


def extract_tech_stack(org: Mapping[str, Any]) -> list[str]:
    """Extract normalized, deduplicated technology names from an Apollo org payload."""
    seen_low: set[str] = set()
    out: list[str] = []

    def _push(raw_name: Any) -> None:
        val = str(raw_name or "").strip()
        if not val:
            return
        norm_key = re.sub(r"[^a-z0-9]+", "_", val.lower()).strip("_")
        label = _TECH_CANONICAL_NAMES.get(norm_key, val)
        low = label.lower()
        if low not in seen_low:
            seen_low.add(low)
            out.append(label)

    for key in ("technology_names", "tech_stack", "technologies"):
        raw_val = org.get(key)
        if isinstance(raw_val, list):
            for item in raw_val:
                if isinstance(item, Mapping):
                    _push(item.get("name") or item.get("uid"))
                else:
                    _push(item)
        elif isinstance(raw_val, str) and raw_val.strip():
            for part in raw_val.split(","):
                _push(part)

    curr = org.get("current_technologies")
    if isinstance(curr, list):
        for item in curr:
            if isinstance(item, Mapping):
                _push(item.get("name") or item.get("uid"))
            else:
                _push(item)
    return out


def normalize_geo(person: Mapping[str, Any], org: Mapping[str, Any]) -> str:
    """Return canonical ISO-2 geo code when known, else clean country/location string."""
    candidates = [
        person.get("country"),
        org.get("country"),
        person.get("state"),
        org.get("state"),
        person.get("city"),
        org.get("city"),
        org.get("geo"),
        person.get("geo"),
    ]
    for raw in candidates:
        s = str(raw or "").strip()
        if not s:
            continue
        low = s.lower()
        if len(s) == 2 and s.isalpha():
            return s.upper()
        if low in _COUNTRY_TO_ISO2:
            return _COUNTRY_TO_ISO2[low]
        for k, code in _COUNTRY_TO_ISO2.items():
            if len(k) >= 4 and re.search(rf"\b{re.escape(k)}\b", low):
                return code
        return s
    return ""


def score_lpr_title(title: str | None) -> tuple[int, str]:
    """Score a job title for SoftUGC LPR fit; returns (rank, role) where rank==0 rejects."""
    cleaned = " ".join(str(title or "").strip().split())
    if not cleaned:
        return 0, ""
    if _FORMER_OR_NON_LPR_TITLE_RE.search(cleaned):
        return 0, ""
    if _LPR_TIER1_RE.search(cleaned):
        return 3, "Founder"
    if _LPR_TIER2_RE.search(cleaned):
        return 2, "Marketing"
    if _LPR_TIER3_RE.search(cleaned):
        return 1, "Marketing"
    return 0, ""


def is_agency_or_recruiting_company(
    org: Mapping[str, Any],
    person: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Return `(True, reason)` for agencies, consultancies, recruiting firms, and supply-side shops."""
    name = " ".join(str(org.get("name") or org.get("organization_name") or "").strip().split())
    industry_vals: list[str] = []
    if org.get("industry"):
        industry_vals.append(str(org.get("industry")))
    if isinstance(org.get("industries"), list):
        industry_vals.extend(str(x) for x in org["industries"] if x)
    if isinstance(org.get("secondary_industries"), list):
        industry_vals.extend(str(x) for x in org["secondary_industries"] if x)

    for ind in industry_vals:
        ind_low = " ".join(ind.strip().lower().split())
        if ind_low in _REJECTED_APOLLO_INDUSTRIES:
            return True, f"rejected_industry:{ind_low}"
        if any(
            tok in ind_low
            for tok in ("staffing", "recruiting", "recruitment", "advertising", "public relations", "consulting", "outsourcing")
        ):
            return True, f"rejected_industry:{ind_low}"

    if name and _AGENCY_COMPANY_NAME_RE.search(name):
        return True, f"agency_company_name:{name}"

    keywords_list = org.get("keywords")
    kw_str = (
        " ".join(str(k) for k in keywords_list if k)
        if isinstance(keywords_list, list)
        else str(keywords_list or "")
    )
    desc_blob = " ".join(
        " ".join(
            str(x).strip()
            for x in (
                org.get("short_description"),
                org.get("seo_description"),
                org.get("description"),
                kw_str,
            )
            if str(x or "").strip()
        ).split()
    )
    if desc_blob and _AGENCY_DESCRIPTION_RE.search(desc_blob):
        return True, "agency_description"

    supply_blob = " ".join(
        str(x).strip()
        for x in (
            name,
            desc_blob,
            (person or {}).get("headline") if isinstance(person, Mapping) else "",
        )
        if str(x or "").strip()
    )
    if supply_blob and is_supply_side(supply_blob):
        return True, "supply_side_match"

    if is_rejected_buyer_category(org.get("industry")) or is_whale_rejected_category(org.get("industry")):
        return True, f"whale_rejected_category:{org.get('industry')}"

    if isinstance(person, Mapping):
        p_headline = " ".join(
            str(x).strip()
            for x in (person.get("title"), person.get("headline"))
            if str(x or "").strip()
        )
        if p_headline and _AGENCY_DESCRIPTION_RE.search(p_headline):
            return True, "person_agency_headline"

    return False, ""


def build_company_search_payload(
    vertical: str,
    *,
    page: int = 1,
    per_page: int = 25,
) -> dict[str, Any]:
    """Build Apollo `POST /mixed_companies/search` payload for one locked vertical."""
    cfg = VERTICAL_CONFIGS[vertical]
    payload: dict[str, Any] = {
        "page": max(1, int(page)),
        "per_page": min(100, max(1, int(per_page))),
    }
    if cfg.get("technology_uids"):
        payload["currently_using_any_of_technology_uids"] = list(cfg["technology_uids"])
    if cfg.get("employee_ranges"):
        payload["organization_num_employees_ranges"] = list(cfg["employee_ranges"])
    if cfg.get("locations"):
        payload["organization_locations"] = list(cfg["locations"])
    if cfg.get("revenue_min"):
        payload["revenue_range"] = {"min": int(cfg["revenue_min"])}
    if cfg.get("keyword_tags"):
        payload["q_organization_keyword_tags"] = list(cfg["keyword_tags"])
    return payload


def build_people_search_payload(
    company_domain: str,
    *,
    org_id: str = "",
    page: int = 1,
    per_page: int = 10,
) -> dict[str, Any]:
    """Build FREE Apollo `POST /mixed_people/api_search` payload for target LPR titles."""
    payload: dict[str, Any] = {
        "person_titles": list(TARGET_LPR_TITLES),
        "person_seniorities": list(TARGET_LPR_SENIORITIES),
        "page": max(1, int(page)),
        "per_page": min(100, max(1, int(per_page))),
    }
    if company_domain:
        payload["q_organization_domains_list"] = [company_domain]
    elif org_id:
        payload["organization_ids"] = [org_id]
    return payload


def build_bulk_enrich_payload(candidates: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Build Apollo `POST /people/bulk_match` payload for up to 10 people."""
    if len(candidates) > BULK_ENRICH_BATCH_SIZE:
        raise ValueError(
            f"apollo.people.bulk_enrich accepts at most {BULK_ENRICH_BATCH_SIZE} details per call, got {len(candidates)}"
        )
    details: list[dict[str, Any]] = []
    for cand in candidates:
        item: dict[str, Any] = {}
        pid = str(cand.get("apollo_person_id") or "").strip()
        if pid:
            item["id"] = pid
        first_name = str(cand.get("first_name") or "").strip()
        if first_name:
            item["first_name"] = first_name
        last_name = str(cand.get("last_name") or "").strip()
        if last_name and "*" not in last_name:
            item["last_name"] = last_name
        dom = str(cand.get("company_domain") or "").strip()
        if dom:
            item["domain"] = dom
        comp = str(cand.get("company") or "").strip()
        if comp:
            item["organization_name"] = comp
        li = normalize_linkedin_url(cand.get("linkedin_url"))
        if li:
            item["linkedin_url"] = li
        details.append(item)
    return {"details": details}


def _check_budget_guard(
    budget_guard_fn: Callable[..., Any] | None,
    provider: str,
    est_cost: float,
    *,
    endpoint: str = "",
) -> bool:
    if budget_guard_fn is None:
        return True
    try:
        sig = inspect.signature(budget_guard_fn)
        params = list(sig.parameters.values())
        pos_params = [
            p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        pnames = {p.name for p in params}

        if has_var_pos or len(pos_params) >= 3:
            res = budget_guard_fn(provider, endpoint, float(est_cost))
        elif len(pos_params) == 2:
            if "endpoint" in pnames and "provider" not in pnames:
                res = budget_guard_fn(endpoint, float(est_cost))
            else:
                res = budget_guard_fn(provider, float(est_cost))
        elif len(pos_params) == 1:
            p0 = pos_params[0].name.lower()
            if "provider" in p0:
                res = budget_guard_fn(provider)
            elif "endpoint" in p0:
                res = budget_guard_fn(endpoint)
            else:
                res = budget_guard_fn(float(est_cost))
        elif has_var_kw:
            res = budget_guard_fn(provider=provider, endpoint=endpoint, estimated_cost=float(est_cost))
        elif pnames:
            kw: dict[str, Any] = {}
            if "provider" in pnames:
                kw["provider"] = provider
            if "endpoint" in pnames:
                kw["endpoint"] = endpoint
            if "estimated_cost" in pnames:
                kw["estimated_cost"] = float(est_cost)
            elif "cost_usd" in pnames:
                kw["cost_usd"] = float(est_cost)
            res = budget_guard_fn(**kw)
        else:
            res = budget_guard_fn()
    except Exception as exc:
        logger.debug("treg_apollo budget_guard_fn failed: %s", exc)
        return False
    if isinstance(res, tuple):
        return bool(res[0]) if res else False
    return bool(res)


def _record_cost_event(
    cost_record_fn: Callable[..., Any] | None,
    *,
    provider: str,
    endpoint: str,
    lead_key: str,
    cost_usd: float,
    hit: bool,
) -> None:
    if cost_record_fn is None:
        return
    try:
        cost_record_fn(
            provider=provider,
            endpoint=endpoint,
            lead_key=lead_key,
            cost_usd=float(cost_usd),
            hit=bool(hit),
        )
    except TypeError:
        try:
            cost_record_fn(provider, endpoint, lead_key, float(cost_usd), bool(hit))
        except Exception as exc:
            logger.debug("treg_apollo cost_record_fn fallback failed: %s", exc)
    except Exception as exc:
        logger.debug("treg_apollo cost_record_fn failed: %s", exc)


def _extract_treg_result(raw: Any) -> tuple[int | None, dict[str, Any] | None, float | None]:
    """Normalize `treg_client.call_with_cost`, `call_status`, or dict mock outputs."""
    if raw is None:
        return None, None, None
    if isinstance(raw, tuple):
        if len(raw) >= 3:
            status = int(raw[0]) if raw[0] is not None else None
            body = raw[1] if isinstance(raw[1], Mapping) else None
            cost = float(raw[2]) if raw[2] is not None else None
            return status, (dict(body) if body is not None else None), cost
        if len(raw) == 2:
            status = int(raw[0]) if raw[0] is not None else None
            body = raw[1] if isinstance(raw[1], Mapping) else None
            return status, (dict(body) if body is not None else None), None
        return None, None, None
    if isinstance(raw, Mapping):
        data = dict(raw)
        meta = data.get("_treg")
        explicit_cost: float | None = None
        status: int | None = 200
        if isinstance(meta, Mapping):
            raw_micro = meta.get("charged_micro")
            if raw_micro is not None:
                try:
                    micro_val = int(raw_micro)
                    if micro_val >= 0:
                        explicit_cost = round(micro_val / 1_000_000.0, 6)
                except (TypeError, ValueError):
                    pass
            if meta.get("http_status") is not None:
                try:
                    status = int(meta["http_status"])
                except (TypeError, ValueError):
                    status = None
            if status is not None and status >= 400:
                return status, None, explicit_cost
            inner = data.get("result")
            if isinstance(inner, Mapping):
                return status, dict(inner), explicit_cost
        if "cost_usd" in data and explicit_cost is None:
            try:
                c_val = float(data["cost_usd"])
                if c_val >= 0:
                    explicit_cost = round(c_val, 6)
            except (TypeError, ValueError):
                pass
        return status, data, explicit_cost
    return None, None, None


def _invoke_treg(
    endpoint: str,
    *,
    method: str = "POST",
    data: dict[str, Any] | None = None,
    query: dict[str, str] | None = None,
    treg_fn: Callable[..., Any] | None = None,
    timeout: int = 60,
) -> tuple[int | None, dict[str, Any] | None, float | None]:
    """Call `treg` endpoint via injected `treg_fn` or `treg_client.call_with_cost`."""
    try:
        if treg_fn is None:
            status, body, settled = treg_call_with_cost(
                endpoint,
                method=method,
                data=data,
                query=query,
                timeout=timeout,
            )
            return status, body, (float(settled) if status is not None else None)

        sig = inspect.signature(treg_fn)
        params = list(sig.parameters.values())
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        pnames = {p.name for p in params}
        pos_params = [
            p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]

        if has_var_kw:
            kw: dict[str, Any] = {"method": method, "data": data}
            if query:
                kw["query"] = query
            raw = treg_fn(endpoint, **kw)
        else:
            kw = {}
            if "method" in pnames:
                kw["method"] = method
            if "data" in pnames:
                kw["data"] = data
            elif "payload" in pnames:
                kw["payload"] = data
            elif "body" in pnames:
                kw["body"] = data
            if "query" in pnames and query is not None:
                kw["query"] = query
            if "timeout" in pnames:
                kw["timeout"] = timeout

            if kw:
                raw = treg_fn(endpoint, **kw)
            elif has_var_pos or len(pos_params) >= 3:
                raw = treg_fn(endpoint, method, data)
            elif len(pos_params) == 2:
                raw = treg_fn(endpoint, data)
            else:
                raw = treg_fn(endpoint)
    except Exception as exc:
        logger.warning("treg_apollo call %s failed: %s", endpoint, exc)
        return None, None, None

    return _extract_treg_result(raw)


def _extract_list_field(body: Mapping[str, Any] | None, keys: tuple[str, ...]) -> list[Any]:
    if not isinstance(body, Mapping):
        return []
    containers: list[Mapping[str, Any]] = [body]
    for sub_key in ("result", "output", "data"):
        sub = body.get(sub_key)
        if isinstance(sub, Mapping):
            containers.append(sub)
    for container in containers:
        for key in keys:
            val = container.get(key)
            if isinstance(val, list):
                return val
    return []


def _interleave_buckets(buckets: Sequence[Sequence[dict[str, Any]]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    max_len = max((len(b) for b in buckets), default=0)
    for idx in range(max_len):
        for bucket in buckets:
            if idx < len(bucket):
                out.append(bucket[idx])
    return out


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    ) as tmp_fh:
        tmp_name = tmp_fh.name
        tmp_fh.write(text)
    os.replace(tmp_name, path)


def _load_seen(seen_path: Path) -> tuple[dict[str, str], int]:
    if not seen_path.is_file():
        return {}, 0
    try:
        raw = json.loads(seen_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, 0
    today = date.today()
    cutoff = today - timedelta(days=SEEN_DAYS)
    out: dict[str, str] = {}
    cursor = 0

    if isinstance(raw, list):
        for item in raw:
            key = str(item or "").strip().lower()
            if key:
                out[key] = today.isoformat()
        return out, 0

    if isinstance(raw, Mapping):
        try:
            cursor = max(0, int(raw.get("cursor") or 0))
        except (TypeError, ValueError):
            cursor = 0
        mapping = raw.get("seen") if isinstance(raw.get("seen"), Mapping) else raw
        for k, v in mapping.items():
            if k == "cursor" and not isinstance(raw.get("seen"), Mapping):
                continue
            key = str(k or "").strip().lower()
            if not key:
                continue
            day_str = str(v or "").strip()[:10]
            try:
                seen_day = date.fromisoformat(day_str)
            except ValueError:
                out[key] = today.isoformat()
                continue
            if seen_day >= cutoff:
                out[key] = seen_day.isoformat()
    return out, cursor


def _save_seen(seen_path: Path, seen_map: Mapping[str, str], *, cursor: int = 0) -> None:
    payload = {
        "seen": dict(sorted(seen_map.items())),
        "cursor": max(0, int(cursor)),
    }
    _atomic_write_text(seen_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _person_dedup_keys(
    *,
    apollo_person_id: str = "",
    email: str = "",
    linkedin_url: str = "",
    name: str = "",
    company_domain: str = "",
) -> list[str]:
    keys: list[str] = []
    if apollo_person_id:
        keys.append(f"apollo_person:{apollo_person_id.strip().lower()}")
    if email:
        keys.append(f"email:{email.strip().lower()}")
    if linkedin_url:
        li_norm = normalize_linkedin_url(linkedin_url).lower()
        if li_norm:
            keys.append(f"linkedin:{li_norm}")
    clean_name = re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")
    if clean_name and "*" not in (name or "") and company_domain:
        keys.append(f"person_dom:{clean_name}@{company_domain.strip().lower()}")
    return keys


def _normalize_company_record(org: Mapping[str, Any], vertical: str) -> dict[str, Any] | None:
    """Validate, agency-filter, and normalize a single Apollo company record."""
    rejected, _reason = is_agency_or_recruiting_company(org)
    if rejected:
        return None

    raw_name = " ".join(str(org.get("name") or "").strip().split())
    raw_domain = str(
        org.get("primary_domain")
        or org.get("domain")
        or org.get("website_url")
        or org.get("website")
        or ""
    ).strip()
    company_domain = normalize_domain(raw_domain)
    org_id = str(org.get("id") or "").strip()

    if not raw_name and company_domain:
        raw_name = company_domain.split(".", 1)[0].capitalize()
    if is_invalid_product_name(raw_name):
        return None
    if not company_domain and not org_id:
        return None

    website = normalize_website(org.get("website_url") or org.get("website"), company_domain)
    tech_stack = extract_tech_stack(org)
    return {
        "apollo_org_id": org_id,
        "vertical": vertical,
        "category": VERTICAL_CONFIGS[vertical]["category"],
        "company": raw_name,
        "company_domain": company_domain,
        "website": website,
        "tech_stack": tech_stack,
        "country": str(org.get("country") or "").strip(),
        "state": str(org.get("state") or "").strip(),
        "city": str(org.get("city") or "").strip(),
        "geo": normalize_geo({}, org),
        "industry": str(org.get("industry") or "").strip(),
        "short_description": str(
            org.get("short_description") or org.get("seo_description") or org.get("description") or ""
        ).strip(),
        "company_linkedin_url": normalize_linkedin_url(org.get("linkedin_url")),
        "company_twitter_url": normalize_twitter_url(org.get("twitter_url")),
        "estimated_num_employees": org.get("estimated_num_employees"),
        "annual_revenue": org.get("annual_revenue"),
        "annual_revenue_printed": str(org.get("annual_revenue_printed") or "").strip(),
        "total_funding": org.get("total_funding"),
        "latest_funding_stage": str(org.get("latest_funding_stage") or "").strip(),
        "latest_funding_round_date": str(org.get("latest_funding_round_date") or "").strip(),
        "headcount_growth_6m": org.get("organization_headcount_six_month_growth"),
        "headcount_growth_12m": org.get("organization_headcount_twelve_month_growth"),
        "raw_org": dict(org),
    }


def _select_company_lprs(
    people: Sequence[Any],
    company_rec: Mapping[str, Any],
    *,
    max_per_company: int = DEFAULT_MAX_PEOPLE_PER_COMPANY,
) -> list[dict[str, Any]]:
    """Filter and rank FREE `apollo.people.search` hits to top LPRs per company."""
    scored: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
    raw_org = company_rec.get("raw_org") if isinstance(company_rec.get("raw_org"), Mapping) else {}
    for item in people:
        if not isinstance(item, Mapping):
            continue
        title = " ".join(str(item.get("title") or "").strip().split())
        rank, role = score_lpr_title(title)
        if rank <= 0:
            continue
        p_org = item.get("organization") if isinstance(item.get("organization"), Mapping) else {}
        merged_org = {**raw_org, **{k: v for k, v in p_org.items() if v}}
        rejected, _reason = is_agency_or_recruiting_company(merged_org, item)
        if rejected:
            continue

        pid = str(item.get("id") or "").strip()
        first_name = str(item.get("first_name") or "").strip()
        last_name = str(item.get("last_name") or "").strip()
        if "*" in last_name:
            last_name = ""
        full_name = str(item.get("name") or "").strip()
        if not full_name:
            full_name = " ".join(p for p in (first_name, last_name) if p).strip()
        if not pid and not (first_name and company_rec.get("company_domain")):
            continue

        has_email_flag = 0 if item.get("has_email") is False else 1
        li_url = normalize_linkedin_url(item.get("linkedin_url"))
        cand = {
            "apollo_person_id": pid,
            "first_name": first_name,
            "last_name": last_name,
            "name": full_name,
            "title": title,
            "role": role,
            "title_rank": rank,
            "linkedin_url": li_url,
            "company_rec": dict(company_rec),
            "company": str(company_rec.get("company") or ""),
            "company_domain": str(company_rec.get("company_domain") or ""),
            "raw_search_person": dict(item),
        }
        scored.append(((has_email_flag, rank, 1 if li_url else 0), cand))

    scored.sort(key=lambda pair: pair[0], reverse=True)

    # Prefer diversity: pick highest-ranked Founder/CEO + highest-ranked Growth/Marketing first.
    picked: list[dict[str, Any]] = []
    used_roles: set[str] = set()
    used_ids: set[str] = set()
    for _score, cand in scored:
        if len(picked) >= max_per_company:
            break
        key = (cand["apollo_person_id"] or f"{cand['first_name']}:{cand['title']}").lower()
        if key in used_ids:
            continue
        if cand["role"] not in used_roles:
            picked.append(cand)
            used_roles.add(cand["role"])
            used_ids.add(key)
    for _score, cand in scored:
        if len(picked) >= max_per_company:
            break
        key = (cand["apollo_person_id"] or f"{cand['first_name']}:{cand['title']}").lower()
        if key in used_ids:
            continue
        picked.append(cand)
        used_ids.add(key)
    return picked


def _pair_bulk_matches(
    batch: Sequence[dict[str, Any]],
    matches: Sequence[Any],
) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    """Pair `apollo.people.bulk_enrich` matches to batch candidates by id first, then index."""
    by_id: dict[str, dict[str, Any]] = {}
    for item in matches:
        if isinstance(item, Mapping):
            mid = str(item.get("id") or "").strip()
            if mid:
                by_id[mid] = dict(item)

    paired: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    for idx, cand in enumerate(batch):
        pid = str(cand.get("apollo_person_id") or "").strip()
        matched: dict[str, Any] | None = None
        if pid and pid in by_id:
            matched = by_id[pid]
        elif idx < len(matches) and isinstance(matches[idx], Mapping):
            m_dict = dict(matches[idx])
            m_id = str(m_dict.get("id") or "").strip()
            if not pid or not m_id or m_id == pid:
                matched = m_dict
        paired.append((cand, matched))
    return paired


def build_canonical_lead_row(
    cand: Mapping[str, Any],
    enriched: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Build canonical `crmtg` leadgen JSONL row from a candidate + Apollo bulk_enrich match."""
    comp = cand.get("company_rec") if isinstance(cand.get("company_rec"), Mapping) else {}
    e_org = enriched.get("organization") if isinstance(enriched.get("organization"), Mapping) else {}
    raw_org = comp.get("raw_org") if isinstance(comp.get("raw_org"), Mapping) else {}
    merged_org: dict[str, Any] = {**raw_org, **{k: v for k, v in e_org.items() if v}}

    rejected, _reason = is_agency_or_recruiting_company(merged_org, enriched)
    if rejected:
        return None

    title = " ".join(str(enriched.get("title") or cand.get("title") or "").strip().split())
    rank, role = score_lpr_title(title)
    if rank <= 0:
        return None

    first_name = str(enriched.get("first_name") or cand.get("first_name") or "").strip()
    last_name = str(enriched.get("last_name") or cand.get("last_name") or "").strip()
    if "*" in last_name:
        last_name = ""
    full_name = " ".join(str(enriched.get("name") or "").strip().split())
    if not full_name or "*" in full_name:
        full_name = " ".join(p for p in (first_name, last_name) if p).strip()
    if not full_name:
        return None

    company_name = " ".join(
        str(e_org.get("name") or comp.get("company") or enriched.get("organization_name") or "").strip().split()
    )
    company_domain = (
        normalize_domain(e_org.get("primary_domain") or e_org.get("website_url"))
        or str(comp.get("company_domain") or "").strip()
    )
    if not company_name and company_domain:
        company_name = company_domain.split(".", 1)[0].capitalize()
    if is_invalid_product_name(company_name):
        return None

    website = normalize_website(e_org.get("website_url") or comp.get("website"), company_domain)
    email = normalize_email(enriched.get("email"))
    if not email and isinstance(enriched.get("personal_emails"), list):
        for pe in enriched["personal_emails"]:
            email = normalize_email(pe)
            if email:
                break
    email_status = str(enriched.get("email_status") or "").strip().lower()

    linkedin_url = (
        normalize_linkedin_url(enriched.get("linkedin_url"))
        or normalize_linkedin_url(cand.get("linkedin_url"))
    )
    company_linkedin_url = (
        normalize_linkedin_url(e_org.get("linkedin_url"))
        or str(comp.get("company_linkedin_url") or "")
    )
    twitter_url = (
        normalize_twitter_url(enriched.get("twitter_url"))
        or normalize_twitter_url(e_org.get("twitter_url"))
        or str(comp.get("company_twitter_url") or "")
    )

    # Sacred Invariant: NEVER put *bot, public channels, or group aliases into username fields.
    raw_tg = (
        enriched.get("telegram_username")
        or enriched.get("tg_username")
        or enriched.get("username")
        or enriched.get("telegram")
        or ""
    )
    personal_tg = sanitize_personal_tg_username(raw_tg)

    phone = ""
    if isinstance(enriched.get("phone_numbers"), list):
        for ph in enriched["phone_numbers"]:
            if isinstance(ph, Mapping):
                num = str(ph.get("sanitized_number") or ph.get("raw_number") or "").strip()
                if num:
                    phone = num
                    break
            elif isinstance(ph, str) and ph.strip():
                phone = ph.strip()
                break
    if not phone:
        phone = str(enriched.get("sanitized_phone") or enriched.get("phone") or "").strip()

    tech_stack = extract_tech_stack(merged_org)
    if not tech_stack and isinstance(comp.get("tech_stack"), list):
        tech_stack = [str(t) for t in comp["tech_stack"] if str(t).strip()]

    geo = normalize_geo(enriched, merged_org) or str(comp.get("geo") or "")
    country = str(enriched.get("country") or merged_org.get("country") or comp.get("country") or "").strip()
    city = str(enriched.get("city") or merged_org.get("city") or comp.get("city") or "").strip()
    vertical = str(comp.get("vertical") or "d2c_ecom")
    category = str(comp.get("category") or VERTICAL_CONFIGS.get(vertical, {}).get("category") or "E-com / D2C")

    if not any((email, linkedin_url, website, personal_tg)):
        return None

    desc = str(
        e_org.get("short_description")
        or e_org.get("seo_description")
        or comp.get("short_description")
        or ""
    ).strip()
    tech_note = f"Tech: {', '.join(tech_stack[:6])}" if tech_stack else ""
    bio_parts = [f"{title} at {company_name}"]
    if tech_note:
        bio_parts.append(tech_note)
    if desc:
        bio_parts.append(desc)
    bio = " | ".join(bio_parts)[:500]
    what_they_do = desc or (f"{category} brand ({', '.join(tech_stack[:4])})" if tech_stack else category)

    links: list[str] = []
    for link_val in (website, linkedin_url, twitter_url, company_linkedin_url):
        if link_val and link_val not in links:
            links.append(link_val)

    contact_channels: list[str] = []
    if email:
        contact_channels.append("email")
    if linkedin_url:
        contact_channels.append("linkedin")
    if personal_tg:
        contact_channels.append("telegram")
    if website:
        contact_channels.append("site")
    if twitter_url:
        contact_channels.append("x")

    apollo_person_id = str(enriched.get("id") or cand.get("apollo_person_id") or "").strip()
    dedup_seed = (email or apollo_person_id or linkedin_url or f"{full_name}@{company_domain}").lower()
    dedup_id = (
        int.from_bytes(hashlib.blake2b(dedup_seed.encode("utf-8"), digest_size=4).digest(), "big")
        & 0x7FFFFFFF
    ) or 1

    row: dict[str, Any] = {
        "dedup_id": dedup_id,
        "lead_source": LEAD_SOURCE,
        "source": LEAD_SOURCE,
        "segment": SEGMENT,
        "vertical": vertical,
        "category": category,
        "name": full_name,
        "title": title,
        "role": role,
        "company": company_name,
        "project": company_name,
        "website": website,
        "project_url": website,
        "site": website,
        "company_domain": company_domain,
        "email": email,
        "work_email": email,
        "email_status": email_status,
        "linkedin_url": linkedin_url,
        "founder_linkedin": linkedin_url,
        "company_linkedin_url": company_linkedin_url,
        "twitter_url": twitter_url,
        "phone": phone,
        "username": personal_tg,
        "telegram_username": personal_tg,
        "tg_username": personal_tg,
        "provider": "telegram" if personal_tg else ("email" if email else ""),
        "tech_stack": tech_stack,
        "geo": geo,
        "country": country,
        "city": city,
        "language": "en",
        "bio": bio,
        "what_they_do": what_they_do[:500],
        "links": links,
        "contact_channels": contact_channels,
        "source_url": linkedin_url or website,
        "extra": {
            "apollo_person_id": apollo_person_id,
            "apollo_org_id": str(e_org.get("id") or comp.get("apollo_org_id") or ""),
            "vertical": vertical,
            "tech_stack": tech_stack,
            "email_status": email_status,
            "industry": str(merged_org.get("industry") or comp.get("industry") or ""),
            "estimated_num_employees": merged_org.get("estimated_num_employees") or comp.get("estimated_num_employees"),
            "annual_revenue": merged_org.get("annual_revenue") or comp.get("annual_revenue"),
            "annual_revenue_printed": str(
                merged_org.get("annual_revenue_printed") or comp.get("annual_revenue_printed") or ""
            ),
            "total_funding": merged_org.get("total_funding") or comp.get("total_funding"),
            "latest_funding_stage": str(
                merged_org.get("latest_funding_stage") or comp.get("latest_funding_stage") or ""
            ),
            "headcount_growth_6m": merged_org.get("organization_headcount_six_month_growth")
            if merged_org.get("organization_headcount_six_month_growth") is not None
            else comp.get("headcount_growth_6m"),
            "headcount_growth_12m": merged_org.get("organization_headcount_twelve_month_growth")
            if merged_org.get("organization_headcount_twelve_month_growth") is not None
            else comp.get("headcount_growth_12m"),
        },
    }
    if twitter_url:
        row["founder_x"] = twitter_url
    return row


def collect_treg_apollo_leads(
    output_path: Path,
    seen_path: Path,
    *,
    limit: int = 40,
    verticals: list[str] | None = None,
    allow_paid: bool = True,
    treg_fn=None,
    budget_guard_fn=None,
    cost_record_fn=None,
    conn: sqlite3.Connection | None = None,
    cfg: Mapping[str, Any] | None = None,
    apollo_daily_cap_usd: float | None = None,
) -> dict[str, Any]:
    """Discover B2B whale leads via pay-per-call treg Apollo search + bulk_enrich."""
    out_file = Path(output_path)
    seen_file = Path(seen_path)
    bounded_limit = max(0, int(limit))
    eff_verticals = resolve_verticals(verticals)

    if not allow_paid or not _paid_env_allowed():
        _atomic_write_text(out_file, "")
        return {
            "collected": 0,
            "companies_found": 0,
            "people_enriched": 0,
            "cost_usd": 0.0,
            "skipped_budget": True,
            "output_path": str(out_file),
        }

    if bounded_limit <= 0 or not eff_verticals:
        _atomic_write_text(out_file, "")
        return {
            "collected": 0,
            "companies_found": 0,
            "people_enriched": 0,
            "cost_usd": 0.0,
            "skipped_budget": False,
            "output_path": str(out_file),
        }

    if treg_fn is None and not check_treg_ready():
        _atomic_write_text(out_file, "")
        return {
            "collected": 0,
            "companies_found": 0,
            "people_enriched": 0,
            "cost_usd": 0.0,
            "skipped_budget": False,
            "output_path": str(out_file),
        }

    seen_map, cursor = _load_seen(seen_file)
    page = (cursor % 50) + 1
    today_iso = date.today().isoformat()

    total_cost_usd = 0.0
    companies_found = 0
    people_enriched = 0
    skipped_budget = False

    live_cap = float(os.getenv("TREG_APOLLO_MAX_RUN_USD", str(DEFAULT_LIVE_RUN_SAFETY_CAP_USD)) or DEFAULT_LIVE_RUN_SAFETY_CAP_USD)
    eff_apollo_daily_cap = _resolve_apollo_daily_cap_usd(cfg=cfg, override=apollo_daily_cap_usd)
    initial_db_apollo_spent = 0.0
    if conn is not None:
        try:
            from leadgen.budget_guard import get_daily_endpoint_prefix_spend

            initial_db_apollo_spent = get_daily_endpoint_prefix_spend(conn, "apollo.")
        except Exception:
            initial_db_apollo_spent = 0.0

    def _apollo_spent_today() -> float:
        db_spent = 0.0
        if conn is not None:
            try:
                from leadgen.budget_guard import get_daily_endpoint_prefix_spend

                db_spent = get_daily_endpoint_prefix_spend(conn, "apollo.")
            except Exception:
                db_spent = 0.0
        return max(db_spent, initial_db_apollo_spent + total_cost_usd)

    def _allow_paid_call(endpoint: str, est_cost: float) -> bool:
        if eff_apollo_daily_cap > 0 and (_apollo_spent_today() + float(est_cost)) > eff_apollo_daily_cap + 1e-9:
            return False
        if budget_guard_fn is not None:
            return _check_budget_guard(budget_guard_fn, "treg", est_cost, endpoint=endpoint)
        if treg_fn is None and live_cap > 0 and (total_cost_usd + est_cost) > live_cap + 1e-9:
            return False
        return True

    # Stage 1: apollo.companies.search ($0.026/page) across selected locked verticals
    per_page_companies = min(100, max(25, bounded_limit))
    vertical_buckets: list[list[dict[str, Any]]] = []
    seen_org_keys: set[str] = set()

    for vertical in eff_verticals:
        if not _allow_paid_call(ENDPOINT_COMPANIES_SEARCH, COST_COMPANIES_SEARCH_USD):
            skipped_budget = True
            break

        comp_payload = build_company_search_payload(vertical, page=page, per_page=per_page_companies)
        status, body, explicit_cost = _invoke_treg(
            ENDPOINT_COMPANIES_SEARCH,
            method="POST",
            data=comp_payload,
            treg_fn=treg_fn,
        )
        if status == 402:
            skipped_budget = True
            break

        raw_orgs = _extract_list_field(body, ("organizations", "accounts", "companies", "results", "items"))
        call_cost = (
            round(float(explicit_cost), 6)
            if explicit_cost is not None
            else (COST_COMPANIES_SEARCH_USD if (status is not None and status < 400 and raw_orgs) else 0.0)
        )
        if call_cost > 0 or (status is not None and status < 400):
            _record_cost_event(
                cost_record_fn,
                provider="treg",
                endpoint=ENDPOINT_COMPANIES_SEARCH,
                lead_key=f"vertical:{vertical}:p{page}",
                cost_usd=call_cost,
                hit=bool(raw_orgs),
            )
            total_cost_usd = round(total_cost_usd + call_cost, 6)

        bucket: list[dict[str, Any]] = []
        for org in raw_orgs:
            if not isinstance(org, Mapping):
                continue
            comp_rec = _normalize_company_record(org, vertical)
            if comp_rec is None:
                continue
            org_key = (comp_rec["company_domain"] or comp_rec["apollo_org_id"]).lower()
            if not org_key or org_key in seen_org_keys:
                continue
            seen_org_keys.add(org_key)
            bucket.append(comp_rec)
            companies_found += 1
        if bucket:
            vertical_buckets.append(bucket)

    # Stage 2: apollo.people.search (FREE) per discovered company, interleaved across verticals
    ordered_companies = _interleave_buckets(vertical_buckets)
    candidate_pool_cap = min(bounded_limit * 2, bounded_limit + 20)
    candidates: list[dict[str, Any]] = []
    batch_cand_keys: set[str] = set()

    for comp_rec in ordered_companies:
        if len(candidates) >= candidate_pool_cap:
            break
        ppl_payload = build_people_search_payload(
            str(comp_rec.get("company_domain") or ""),
            org_id=str(comp_rec.get("apollo_org_id") or ""),
            page=1,
            per_page=10,
        )
        status, body, _explicit_cost = _invoke_treg(
            ENDPOINT_PEOPLE_SEARCH,
            method="POST",
            data=ppl_payload,
            treg_fn=treg_fn,
        )
        if status is None or status >= 400:
            continue
        raw_people = _extract_list_field(body, ("people", "contacts", "results", "items"))
        selected = _select_company_lprs(
            raw_people,
            comp_rec,
            max_per_company=DEFAULT_MAX_PEOPLE_PER_COMPANY,
        )
        for cand in selected:
            if len(candidates) >= candidate_pool_cap:
                break
            dkeys = _person_dedup_keys(
                apollo_person_id=str(cand.get("apollo_person_id") or ""),
                linkedin_url=str(cand.get("linkedin_url") or ""),
                name=str(cand.get("name") or ""),
                company_domain=str(cand.get("company_domain") or ""),
            )
            if dkeys and any(k in seen_map or k in batch_cand_keys for k in dkeys):
                continue
            batch_cand_keys.update(dkeys)
            candidates.append(cand)

    # Stage 3: apollo.people.bulk_enrich ($0.026 per matched person, up to 10 people = $0.26/batch)
    emitted: list[dict[str, Any]] = []
    batch_emitted_keys: set[str] = set()
    cand_idx = 0
    batch_num = 0

    while cand_idx < len(candidates) and len(emitted) < bounded_limit:
        remaining = bounded_limit - len(emitted)
        chunk_len = min(BULK_ENRICH_BATCH_SIZE, remaining)
        batch = candidates[cand_idx : cand_idx + chunk_len]
        cand_idx += len(batch)
        if not batch:
            break

        batch_est_cost = round(len(batch) * COST_BULK_ENRICH_PER_PERSON_USD, 6)
        if not _allow_paid_call(ENDPOINT_PEOPLE_BULK_ENRICH, batch_est_cost):
            skipped_budget = True
            break

        batch_num += 1
        enrich_payload = build_bulk_enrich_payload(batch)
        status, body, explicit_cost = _invoke_treg(
            ENDPOINT_PEOPLE_BULK_ENRICH,
            method="POST",
            data=enrich_payload,
            treg_fn=treg_fn,
        )
        if status == 402:
            skipped_budget = True
            break

        raw_matches = _extract_list_field(body, ("matches", "people", "results", "items"))
        paired = _pair_bulk_matches(batch, raw_matches)
        matched_count = sum(1 for _c, m in paired if isinstance(m, Mapping) and m)
        people_enriched += matched_count

        call_cost = (
            round(float(explicit_cost), 6)
            if explicit_cost is not None
            else (
                round(matched_count * COST_BULK_ENRICH_PER_PERSON_USD, 6)
                if (status is not None and status < 400 and matched_count > 0)
                else 0.0
            )
        )
        if call_cost > 0 or (status is not None and status < 400):
            _record_cost_event(
                cost_record_fn,
                provider="treg",
                endpoint=ENDPOINT_PEOPLE_BULK_ENRICH,
                lead_key=f"batch:{batch_num}:{len(batch)}",
                cost_usd=call_cost,
                hit=bool(matched_count),
            )
            total_cost_usd = round(total_cost_usd + call_cost, 6)

        for cand, match in paired:
            if len(emitted) >= bounded_limit:
                break
            if not isinstance(match, Mapping) or not match:
                continue
            row = build_canonical_lead_row(cand, match)
            if row is None:
                continue
            row_keys = _person_dedup_keys(
                apollo_person_id=str((row.get("extra") or {}).get("apollo_person_id") or ""),
                email=str(row.get("email") or ""),
                linkedin_url=str(row.get("linkedin_url") or ""),
                name=str(row.get("name") or ""),
                company_domain=str(row.get("company_domain") or ""),
            )
            if row_keys and any(k in seen_map or k in batch_emitted_keys for k in row_keys):
                continue
            batch_emitted_keys.update(row_keys)
            for k in row_keys:
                seen_map[k] = today_iso
            emitted.append(row)

    jsonl_payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in emitted)
    if jsonl_payload:
        jsonl_payload += "\n"
    _atomic_write_text(out_file, jsonl_payload)
    next_cursor = cursor + 1 if companies_found > 0 else cursor
    _save_seen(seen_file, seen_map, cursor=next_cursor)

    return {
        "collected": len(emitted),
        "companies_found": companies_found,
        "people_enriched": people_enriched,
        "cost_usd": round(total_cost_usd, 6),
        "skipped_budget": skipped_budget,
        "output_path": str(out_file),
    }


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for treg Apollo B2B whale & tech-stack discovery."""
    state_dir = _default_state_dir()
    parser = argparse.ArgumentParser(
        description="Discover B2B whale leads via pay-per-call treg Apollo search + bulk_enrich.",
    )
    parser.add_argument(
        "--output",
        default=str(state_dir / "treg_apollo_leads.jsonl"),
        help="Destination JSONL path for discovered Apollo whale leads.",
    )
    parser.add_argument(
        "--seen",
        default=str(state_dir / "treg_apollo_seen.json"),
        help="Path to atomic seen-state JSON file.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=40,
        help="Maximum number of enriched LPR leads to emit per run.",
    )
    parser.add_argument(
        "--verticals",
        nargs="+",
        default=None,
        help="Optional verticals (comma- or space-separated): d2c_ecom, consumer_ai_apps, gcc_mena, prop_fintech_igaming, crypto_web3_ton.",
    )
    parser.add_argument(
        "--no-paid",
        action="store_true",
        help="Disable paid Apollo calls (graceful skip with skipped_budget=True).",
    )
    parser.add_argument(
        "--db",
        default=os.getenv("CRMTG_DB_PATH", "").strip(),
        help="Optional SQLite CRM DB path to wire live budget_guard spend caps and ledger.",
    )
    args = parser.parse_args(argv)

    budget_guard_fn = None
    cost_record_fn = None

    if args.db and os.path.isfile(args.db):
        from leadgen.budget_guard import check_and_reserve_budget, record_enrichment_spend

        cfg: Mapping[str, Any] | None = None
        try:
            from app.leadgen_settings import load_leadgen_config

            cfg = load_leadgen_config()
        except Exception:
            cfg = None

        with contextlib.closing(sqlite3.connect(args.db, timeout=10.0)) as conn:

            def _cli_budget_guard(provider: str = "treg", endpoint: str = "", estimated_cost: float = 0.0) -> bool:
                ok, _reason = check_and_reserve_budget(
                    conn,
                    provider=provider,
                    estimated_cost=estimated_cost,
                    cfg=cfg,
                )
                return ok

            def _cli_cost_record(
                *,
                provider: str,
                endpoint: str,
                lead_key: str,
                cost_usd: float,
                hit: bool,
            ) -> None:
                record_enrichment_spend(
                    conn,
                    provider=provider,
                    endpoint=endpoint,
                    lead_key=lead_key,
                    cost_usd=cost_usd,
                    hit=hit,
                )

            summary = collect_treg_apollo_leads(
                output_path=Path(args.output),
                seen_path=Path(args.seen),
                limit=max(0, int(args.limit)),
                verticals=list(args.verticals) if args.verticals else None,
                allow_paid=not bool(args.no_paid),
                budget_guard_fn=_cli_budget_guard,
                cost_record_fn=_cli_cost_record,
                conn=conn,
                cfg=cfg,
            )
    else:
        summary = collect_treg_apollo_leads(
            output_path=Path(args.output),
            seen_path=Path(args.seen),
            limit=max(0, int(args.limit)),
            verticals=list(args.verticals) if args.verticals else None,
            allow_paid=not bool(args.no_paid),
            budget_guard_fn=budget_guard_fn,
            cost_record_fn=cost_record_fn,
        )

    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
