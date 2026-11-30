#!/usr/bin/env python3
"""$0 discovery of freshly funded Web3/Crypto/AI startups (7-30 days).

Combines three zero-subscription data feeds with graceful degradation:
1. RootData Free API (`POST https://api.rootdata.com/open/get_fac`) when
   `ROOTDATA_API_KEY` is configured in the environment (gracefully skipped
   without error when absent).
2. DefiLlama Raises public feed (`GET https://api.llama.fi/raises`) with
   automatic handling of DefiLlama's million-USD amounts, Unix timestamps,
   and graceful fallback on HTTP 402/4xx/5xx.
3. CoinGecko Trending (`GET https://api.coingecko.com/api/v3/search/trending`,
   with optional bounded `/api/v3/coins/{id}` metadata enrichment) so the vein
   consistently produces real active Web3/TON/AI/DeFi/Trading projects even at
   $0 with no API keys.

Filters out grants, bounties, hackathons, unpriced/undisclosed rounds, raises
below `min_raise_usd`, stale announcements older than `max_age_days`, agencies,
consultancies, VC funds, and mega-cap/meme noise. Prioritizes Consumer Web3,
TON, AI, DeFi, Gaming, and Trading projects and outputs canonical `crmtg`
leadgen JSONL (`lead_source="rootdata_funded"`, `segment="whale"`).

Sacred Invariant: `*bot` handles, Telegram channels, and community groups NEVER
enter `username`, `telegram_username`, or `tg_username`; non-bot project
channels are stored in `telegram_channel` / `telegram_group` for downstream
founder/admin resolution.
"""
from __future__ import annotations

import argparse
import calendar
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
import hashlib
import inspect
import json
import logging
import math
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any
from urllib.parse import quote, urlparse

import requests

try:
    from leadgen.supply_side import (
        PLATFORM_AGGREGATOR_HOSTS,
        is_invalid_product_name,
        is_platform_or_social_url,
        is_supply_side,
    )
except ImportError:  # pragma: no cover - direct script execution fallback
    from supply_side import (  # type: ignore[no-redef]
        PLATFORM_AGGREGATOR_HOSTS,
        is_invalid_product_name,
        is_platform_or_social_url,
        is_supply_side,
    )

try:
    from leadgen.tg_channel_graph import is_bot_handle
except ImportError:  # pragma: no cover - direct script execution fallback
    try:
        from tg_channel_graph import is_bot_handle  # type: ignore[no-redef]
    except ImportError:
        def is_bot_handle(handle: str) -> bool:  # type: ignore[misc]
            h = str(handle or "").strip().lstrip("@").lower()
            return bool(h) and (h.endswith("bot") or h.endswith("_bot"))

logger = logging.getLogger(__name__)

ROOTDATA_FAC_URL = "https://api.rootdata.com/open/get_fac"
DEFILLAMA_RAISES_URL = "https://api.llama.fi/raises"
COINGECKO_TRENDING_URL = "https://api.coingecko.com/api/v3/search/trending"
COINGECKO_COIN_DETAIL_URL_TMPL = (
    "https://api.coingecko.com/api/v3/coins/{coin_id}"
    "?localization=false&tickers=false&market_data=false"
    "&community_data=false&developer_data=false&sparkline=false"
)

LEAD_SOURCE = "rootdata_funded"
SEEN_DAYS = 90
DEFAULT_HTTP_TIMEOUT_SEC = 12.0
DEFAULT_MAX_COINGECKO_DETAIL_FETCHES = 8
_USER_AGENT = "Mozilla/5.0 (compatible; SoftUGC-RootDataVein/1.0)"

# News/media/tracker websites that must not be treated as a startup's own website.
_NEWS_AND_TRACKER_HOSTS: frozenset[str] = frozenset(
    {
        "rootdata.com",
        "defillama.com",
        "llama.fi",
        "coingecko.com",
        "coinmarketcap.com",
        "cryptorank.io",
        "crunchbase.com",
        "pitchbook.com",
        "tracxn.com",
        "dealroom.co",
        "theblock.co",
        "coindesk.com",
        "cointelegraph.com",
        "decrypt.co",
        "blockworks.co",
        "thedefiant.io",
        "dlnews.com",
        "techcrunch.com",
        "bloomberg.com",
        "reuters.com",
        "forbes.com",
        "fortune.com",
        "wsj.com",
        "ft.com",
        "prnewswire.com",
        "globenewswire.com",
        "businesswire.com",
        "chainwire.org",
        "accesswire.com",
        "chaincatcher.com",
        "foresightnews.pro",
        "odaily.news",
        "panewslab.com",
        "wublock.substack.com",
        "icodrops.com",
        "messari.io",
        "tokenterminal.com",
        "dune.com",
    }
)

# Media/aggregator X handles that should not be mistaken for a project's own X handle
# when parsing an announcement tweet URL.
_NEWS_X_HANDLES: frozenset[str] = frozenset(
    {
        "home",
        "search",
        "explore",
        "i",
        "intent",
        "share",
        "hashtag",
        "settings",
        "notifications",
        "messages",
        "compose",
        "login",
        "signup",
        "tos",
        "privacy",
        "theblock__",
        "coindesk",
        "cointelegraph",
        "decryptmedia",
        "wublockchain",
        "blockworks_",
        "defiantnews",
        "thedefiant",
        "techcrunch",
        "bloomberg",
        "reuters",
        "forbes",
        "dlnewsinfo",
        "rootdatalabs",
        "rootdata_",
        "rootdata",
        "cryptorank_io",
        "icodrops",
        "defillama",
        "coingecko",
        "coinmarketcap",
        "chaincatcher_",
        "foresight_news",
        "odaily_news",
        "panews",
        "tier10k",
        "dbnews",
        "crunchbase",
        "prnewswire",
        "globenewswire",
        "businesswire",
        "chainwire",
    }
)

_NOISE_TG_HANDLES: frozenset[str] = frozenset(
    {
        "joinchat",
        "share",
        "addstickers",
        "addemoji",
        "addlist",
        "addtheme",
        "proxy",
        "socks",
        "iv",
        "boost",
        "s",
        "c",
        "login",
        "contact",
        "business",
        "wallet",
        "stars",
        "premium",
        "fragment",
        "telegram",
        "news",
        "support",
        "admin",
        "info",
        "channel",
        "botfather",
    }
)

_NON_PERSONAL_TG_SUFFIXES: tuple[str, ...] = (
    "_official",
    "official",
    "_channel",
    "channel",
    "_news",
    "_announcements",
    "_announcement",
    "_community",
    "community",
    "_group",
    "_chat",
    "_support",
    "_helpdesk",
    "_updates",
    "_alerts",
    "_dao",
    "_protocol",
    "_finance",
    "_labs",
    "_network",
    "_hq",
    "_global",
    "bot",
    "_bot",
)

# Legacy L1s, major fiat/wrapped stablecoins, and pure meme tokens to exclude from
# CoinGecko trending so we only surface real startup/protocol buyers.
_COINGECKO_SKIP_IDS: frozenset[str] = frozenset(
    {
        "bitcoin",
        "ethereum",
        "tether",
        "usd-coin",
        "solana",
        "ripple",
        "binancecoin",
        "cardano",
        "dogecoin",
        "tron",
        "wrapped-bitcoin",
        "staked-ether",
        "wrapped-steth",
        "wrapped-eeth",
        "dai",
        "first-digital-usd",
        "usds",
        "ethena-usde",
        "chainlink",
        "avalanche-2",
        "polkadot",
        "litecoin",
        "bitcoin-cash",
        "stellar",
        "monero",
        "ethereum-classic",
        "hedera-hashgraph",
        "shiba-inu",
        "pepe",
        "floki",
        "bonk",
        "dogwifcoin",
        "official-trump",
        "fartcoin",
        "popcat",
        "mog-coin",
        "brett",
        "book-of-meme",
        "pudgy-penguins",
        "cat-in-a-dogs-world",
        "neiro-3",
        "goatseus-maximus",
        "peanut-the-squirrel",
        "spx6900",
    }
)

_COINGECKO_MEME_OR_WRAPPED_RE = re.compile(
    r"(?:"
    r"\b(?:memecoin|meme\s+coin|meme\s+token|doge\w*|shiba|pepe\w*|wojak|wif\b|bonk\b|floki|"
    r"fartcoin|cumrocket|safemoon|elon\w*|inu\b|catcoin|dogcoin)\b"
    r"|^(?:wrapped|bridged|staked|liquid\s+staked)\s+"
    r")",
    re.I,
)

# Round names that represent grants, bounties, hackathons, donations, or unpriced rounds.
_GRANT_ROUND_RE = re.compile(
    r"(?:"
    r"\bgrants?\b|\bbount(?:y|ies)\b|\bhackathon\b|\bprize\b|\bawards?\b|\bdonations?\b|"
    r"\brpgf\b|\bretro(?:active)?\s+(?:public\s+goods|funding)\b|\bquadratic\s+funding\b|"
    r"\bnon[- ]?dilutive\b|\bsubsid(?:y|ies)\b|\bfellowship\b|\bscholarship\b|"
    r"\btreasury\s+allocation\b|\bdao\s+allocation\b|\bfoundation\s+support\b"
    r")",
    re.I,
)

_GRANT_DESC_ONLY_RE = re.compile(
    r"\b(?:received|awarded|secured|won)\s+(?:a\s+|an\s+)?(?:\$[\d.,]+[kmb]?\s+)?(?:ecosystem\s+|foundation\s+|developer\s+|research\s+)?grant\b",
    re.I,
)

_UNPRICED_ROUND_RE = re.compile(
    r"^(?:undisclosed|unpriced|unknown|n/?a|tbd|none|null|-)$",
    re.I,
)

# Web3-specific non-ICP service shops, agencies, audit firms, VC funds, and media.
_WEB3_AGENCY_OR_SERVICE_RE = re.compile(
    r"(?:"
    r"\b(?:web3|crypto|blockchain|defi|nft|growth|marketing|pr|communications|creative|branding|design|influencer|kol|ugc|content|talent|recruiting|staffing|advisory|consulting|digital|advertising)\s+"
    r"(?:agency|agencies|firm|firms|consultancy|consultancies|studio|studios|shop|boutique|partners|advisors?)\b"
    r"|\b(?:we\s+are|is)\s+(?:a|an)\s+(?:[\w-]+\s+){0,3}(?:agency|consultancy|consulting\s+firm|audit\s+firm|vc\s+fund|venture\s+fund)\b"
    r"|\b(?:smart\s+contract|blockchain|web3|crypto|security)\s+(?:audit|auditing)\s+(?:firm|company|agency|service|provider)s?\b"
    r"|\b(?:law\s+firm|legal\s+advisory|accounting\s+firm|tax\s+advisory|recruiting\s+firm|headhunting)\b"
    r"|\b(?:venture\s+capital\s+fund|vc\s+fund|crypto\s+fund|hedge\s+fund|investment\s+fund|asset\s+management\s+firm|fund\s+of\s+funds)\b"
    r"|\b(?:crypto\s+news|news\s+outlet|media\s+outlet|news\s+portal|research\s+firm|market\s+maker\s+agency)\b"
    r"|\b(?:dev\s+shop|software\s+outsourcing|outstaffing|white[- ]?label\s+agency|full[- ]?service\s+agency)\b"
    r")",
    re.I,
)

_AGENCY_COMPANY_SUFFIX_RE = re.compile(
    r"\b(?:agency|agencies|consultancy|consulting|advisors?|advisory|ventures?\s+fund|capital\s+fund)\s*$",
    re.I,
)

_WEB3_AGENCY_CATEGORY_RE = re.compile(
    r"(?:"
    r"\bagenc(?:y|ies)\b|\bconsult(?:ing|ancy)\b|\badvisory\b|\bvc\b|\bventure\s+capital\b|"
    r"\bmedia\b|\bnews\b|\bpublic\s+relations\b|\blegal\b|\brecruiting\b|\baudit(?:ing)?\b|"
    r"\bservice\s+provider\b|\baccelerator\b|\bincubator\b|\bdao\s+service\b"
    r")",
    re.I,
)

# Prioritized SoftUGC Web3/Crypto/AI verticals.
_VERTICAL_RULES: tuple[tuple[str, str, int, re.Pattern[str]], ...] = (
    (
        "TON / Consumer Web3",
        "Crypto / Web3",
        35,
        re.compile(
            r"\b(?:ton\b|toncoin|telegram|mini\s*app|tma\b|socialfi|consumer\s+(?:web3|crypto|app)|"
            r"superapp|mobile\s+wallet|smart\s+wallet|consumer\s+wallet|neobank|crypto\s+card|"
            r"consumer\s+payments?|payfi|creator\s+economy|loyalty\s+app)\b",
            re.I,
        ),
    ),
    (
        "AI",
        "SaaS / AI app",
        30,
        re.compile(
            r"\b(?:ai\b|artificial\s+intelligence|ai\s+agents?|agentic|llm\b|generative\s+ai|"
            r"machine\s+learning|voice\s+ai|video\s+ai|ai\s+copilot|decentralized\s+ai|desci\s+ai|"
            r"autonomous\s+agent|consumer\s+ai)\b",
            re.I,
        ),
    ),
    (
        "Trading",
        "DeFi / DEX",
        28,
        re.compile(
            r"\b(?:trading|perp(?:s|etual)?|dex\b|exchange|cex\b|derivatives?|options?\s+trading|"
            r"prediction\s+market|copy\s+trading|prop\s+trading|orderbook|aggregator|terminal|"
            r"broker(?:age)?|leverage|futures?)\b",
            re.I,
        ),
    ),
    (
        "DeFi",
        "DeFi / DEX",
        22,
        re.compile(
            r"\b(?:defi|decentralized\s+finance|lending|borrowing|liquidity|yield|staking|restaking|"
            r"stablecoin|rwa\b|real[- ]world\s+assets?|fintech|payments?|protocol|vaults?|money\s+market|"
            r"cross[- ]chain|bridge|swap)\b",
            re.I,
        ),
    ),
    (
        "Web3 Gaming",
        "Crypto / Web3",
        18,
        re.compile(
            r"\b(?:gaming|game\b|games\b|esports?|metaverse|interactive\s+entertainment|onchain\s+game|"
            r"web3\s+gam\w*|gamefi|playable)\b",
            re.I,
        ),
    ),
)

_AMOUNT_STR_RE = re.compile(
    r"^\s*(?:~|approx\.?|about|over|up\s+to|\+)?\s*(?:us\$|\$|usd)?\s*"
    r"([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)\s*"
    r"(b|bn|billion|m|mn|million|k|thousand)?\s*(?:usd)?\+?\s*$",
    re.I,
)
_X_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/([A-Za-z0-9_]{1,15})(?:[/?#].*)?$",
    re.I,
)
_TG_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?([A-Za-z][A-Za-z0-9_]{2,31})(?:[/?#].*)?$",
    re.I,
)
_PERSONAL_TG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_YYYY_MM_RE = re.compile(r"^(\d{4})-(\d{1,2})$")
_YYYY_MM_DD_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})")


def _default_state_dir() -> Path:
    env_dir = os.environ.get("LEADGEN_STATE_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path(__file__).resolve().parents[1] / "data" / "leadgen_state"


def _call_with_supported_kwargs(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Invoke callable passing only kwargs present in its signature (unless **kwargs exists)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(*args, **filtered)


def _unwrap_json_response(resp: Any) -> tuple[int, Any]:
    """Normalize HTTP client or mock return values into `(status_code, decoded_json)`."""
    if resp is None:
        return 0, None
    if isinstance(resp, tuple) and len(resp) >= 2:
        try:
            status = int(resp[0] or 0)
        except (TypeError, ValueError):
            return 0, None
        body = resp[1]
        if isinstance(body, (dict, list)):
            return status, body
        if isinstance(body, (str, bytes)):
            text = body.decode("utf-8", errors="ignore") if isinstance(body, bytes) else body
            try:
                return status, json.loads(text)
            except ValueError:
                return status, None
        return status, None
    if isinstance(resp, Mapping):
        if isinstance(resp.get("status_code"), int) and any(
            k in resp for k in ("json", "body", "text")
        ):
            status = int(resp["status_code"])
            if "json" in resp and isinstance(resp["json"], (dict, list)):
                return status, resp["json"]
            raw_text = resp.get("body") if resp.get("body") is not None else resp.get("text")
            if isinstance(raw_text, (dict, list)):
                return status, raw_text
            if isinstance(raw_text, (str, bytes)):
                text = raw_text.decode("utf-8", errors="ignore") if isinstance(raw_text, bytes) else raw_text
                try:
                    return status, json.loads(text)
                except ValueError:
                    return status, None
            return status, None
        return 200, dict(resp)
    if isinstance(resp, list):
        return 200, resp
    if isinstance(resp, (str, bytes)):
        text = resp.decode("utf-8", errors="ignore") if isinstance(resp, bytes) else resp
        if not text.strip():
            return 0, None
        try:
            return 200, json.loads(text)
        except ValueError:
            return 0, None
    status = int(getattr(resp, "status_code", 200) or 0)
    json_fn = getattr(resp, "json", None)
    if callable(json_fn):
        try:
            return status, json_fn()
        except Exception as exc:
            logger.debug("rootdata_leads response.json() decode failed: %s", exc)
    raw_text = getattr(resp, "text", None)
    if isinstance(raw_text, str) and raw_text.strip():
        try:
            return status, json.loads(raw_text)
        except ValueError:
            return status, None
    return status, None


def _is_allowed_http_url(url: str) -> bool:
    parsed = urlparse(str(url or "").strip())
    return (parsed.scheme or "").lower() in ("http", "https") and bool(parsed.netloc)


def _http_get_json(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    http_get_fn: Callable[..., Any] | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
) -> tuple[int, Any]:
    if not _is_allowed_http_url(url):
        logger.warning("rootdata_leads rejected non-HTTP(S) GET URL: %r", url)
        return 0, None
    req_headers = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    try:
        if http_get_fn is not None:
            resp = _call_with_supported_kwargs(
                http_get_fn,
                url,
                headers=req_headers,
                timeout=float(timeout),
            )
        else:
            resp = requests.get(url, headers=req_headers, timeout=float(timeout))
    except Exception as exc:
        logger.debug("rootdata_leads HTTP GET failed for %s: %s", url, exc)
        return 0, None
    return _unwrap_json_response(resp)


def _http_post_json(
    url: str,
    *,
    payload: Mapping[str, Any],
    headers: Mapping[str, str] | None = None,
    http_post_fn: Callable[..., Any] | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
) -> tuple[int, Any]:
    if not _is_allowed_http_url(url):
        logger.warning("rootdata_leads rejected non-HTTP(S) POST URL: %r", url)
        return 0, None
    req_headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if headers:
        req_headers.update(headers)
    try:
        if http_post_fn is not None:
            resp = _call_with_supported_kwargs(
                http_post_fn,
                url,
                json=dict(payload),
                payload=dict(payload),
                headers=req_headers,
                timeout=float(timeout),
            )
        else:
            resp = requests.post(
                url,
                json=dict(payload),
                headers=req_headers,
                timeout=float(timeout),
            )
    except Exception as exc:
        logger.debug("rootdata_leads HTTP POST failed for %s: %s", url, exc)
        return 0, None
    return _unwrap_json_response(resp)


def parse_amount_usd(raw: Any, *, assume_millions_if_small: bool = False) -> float | None:
    """Parse funding amount or market-cap proxy into positive USD float, or None if unpriced."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val <= 0:
            return None
        if assume_millions_if_small and val <= 5_000.0:
            return round(val * 1_000_000.0, 2)
        return round(val, 2)

    text = str(raw).strip()
    if not text or _UNPRICED_ROUND_RE.fullmatch(text):
        return None
    match = _AMOUNT_STR_RE.match(text)
    if not match:
        return None
    try:
        num = float(match.group(1).replace(",", ""))
    except ValueError:
        return None
    if not math.isfinite(num) or num <= 0:
        return None
    unit = (match.group(2) or "").lower()
    if unit in ("b", "bn", "billion"):
        return round(num * 1_000_000_000.0, 2)
    if unit in ("m", "mn", "million"):
        return round(num * 1_000_000.0, 2)
    if unit in ("k", "thousand"):
        return round(num * 1_000.0, 2)
    if assume_millions_if_small and num <= 5_000.0:
        return round(num * 1_000_000.0, 2)
    return round(num, 2)


def parse_announced_date(
    raw: Any,
    *,
    now_utc: datetime | None = None,
) -> tuple[str, int] | None:
    """Parse Unix timestamp, YYYY-MM-DD, YYYY-MM, or ISO datetime into `(iso_date, age_days)`."""
    if raw is None or isinstance(raw, bool):
        return None
    now_dt = now_utc or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    now_date = now_dt.date()

    parsed_date: date | None = None
    if isinstance(raw, datetime):
        parsed_date = raw.astimezone(timezone.utc).date() if raw.tzinfo else raw.date()
    elif isinstance(raw, date):
        parsed_date = raw
    elif isinstance(raw, (int, float)):
        ts = float(raw)
        if not math.isfinite(ts) or ts <= 0:
            return None
        if ts > 1e11:
            ts /= 1000.0
        if not (1_200_000_000.0 <= ts <= 4_100_000_000.0):
            return None
        parsed_date = datetime.fromtimestamp(ts, tz=timezone.utc).date()
    else:
        text = str(raw).strip()
        if not text:
            return None
        if re.fullmatch(r"\d{9,13}(?:\.\d+)?", text):
            return parse_announced_date(float(text), now_utc=now_dt)

        m_ym = _YYYY_MM_RE.fullmatch(text)
        if m_ym:
            year, month = int(m_ym.group(1)), int(m_ym.group(2))
            if not (2008 <= year <= 2100 and 1 <= month <= 12):
                return None
            last_day = calendar.monthrange(year, month)[1]
            month_end = date(year, month, last_day)
            if (year, month) == (now_date.year, now_date.month):
                return now_date.isoformat(), 0
            if month_end > now_date:
                # Reject far-future months (> 2 days ahead)
                if (month_end - now_date).days > 31:
                    return None
                return now_date.isoformat(), 0
            return month_end.isoformat(), (now_date - month_end).days

        m_ymd = _YYYY_MM_DD_RE.match(text)
        if m_ymd:
            try:
                parsed_date = date(int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3)))
            except ValueError:
                return None
        else:
            for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y"):
                try:
                    parsed_date = datetime.strptime(text, fmt).date()
                    break
                except ValueError:
                    continue

    if parsed_date is None:
        return None
    delta_days = (now_date - parsed_date).days
    if delta_days < -2:
        return None
    return parsed_date.isoformat(), max(0, delta_days)


def _is_news_or_tracker_host(host: str) -> bool:
    h = host.lower().removeprefix("www.").rstrip(".")
    if not h:
        return True
    return any(h == item or h.endswith("." + item) for item in _NEWS_AND_TRACKER_HOSTS)


def normalize_website_url(raw: Any) -> tuple[str, str]:
    """Return `(clean_https_url, root_domain)` for real product websites, else `('', '')`."""
    if isinstance(raw, (list, tuple)):
        for cand in raw:
            url, dom = normalize_website_url(cand)
            if url:
                return url, dom
        return "", ""
    s = str(raw or "").strip()
    if not s or s.startswith("@") or " " in s:
        return "", ""
    low = s.lower()
    if low in {"n/a", "na", "none", "null", "-", "unknown", "tbd"}:
        return "", ""
    if re.match(r"^(?:mailto|tel|javascript|data|tg):", low):
        return "", ""
    if "://" not in s:
        s = f"https://{s}"
    elif not re.match(r"^https?://", low):
        return "", ""
    parsed = urlparse(s)
    host = (parsed.hostname or "").lower().removeprefix("www.").rstrip(".")
    if not host or "." not in host or host.startswith(".") or host.endswith("."):
        return "", ""
    if is_platform_or_social_url(s) or _is_news_or_tracker_host(host):
        return "", ""
    if any(host == agg or host.endswith("." + agg) for agg in PLATFORM_AGGREGATOR_HOSTS):
        return "", ""
    scheme = parsed.scheme.lower() if parsed.scheme.lower() in ("http", "https") else "https"
    path = parsed.path.rstrip("/")
    clean_url = f"{scheme}://{parsed.netloc}{path}"
    return clean_url, host


def normalize_twitter_url(raw: Any, *, allow_bare: bool = False) -> tuple[str, str]:
    """Normalize X/Twitter URL or screen name to `('https://x.com/{handle}', handle_lower)`."""
    text = str(raw or "").strip().strip("/")
    if not text:
        return "", ""
    handle = ""
    match = _X_URL_RE.match(text)
    if match:
        handle = match.group(1)
    elif allow_bare:
        cand = text.lstrip("@").strip()
        if re.fullmatch(r"[A-Za-z0-9_]{2,15}", cand):
            handle = cand
    if not handle:
        return "", ""
    low = handle.lower()
    if low in _NEWS_X_HANDLES or low.startswith("intent") or low.isdigit():
        return "", ""
    return f"https://x.com/{handle}", low


def extract_telegram_channel_url(raw: Any) -> tuple[str, str]:
    """Extract non-bot Telegram channel/group link for `telegram_channel` (NEVER `username`)."""
    text = str(raw or "").strip()
    if not text:
        return "", ""
    handle = ""
    match = _TG_URL_RE.match(text)
    if match:
        handle = match.group(1)
    elif "/" not in text and " " not in text:
        cand = text.lstrip("@").strip()
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", cand):
            handle = cand
    if not handle:
        return "", ""
    low = handle.lower()
    if is_bot_handle(low) or low in _NOISE_TG_HANDLES:
        return "", ""
    return f"https://t.me/{handle}", low


def sanitize_personal_tg_username(raw: Any, *, company_slug: str = "") -> str:
    """Enforce Sacred Rule: return personal human TG handle only; reject bots/channels/groups."""
    text = str(raw or "").strip()
    if not text:
        return ""
    match = _TG_URL_RE.match(text)
    handle = match.group(1) if match else text.lstrip("@").strip()
    if not _PERSONAL_TG_RE.fullmatch(handle):
        return ""
    low = handle.lower()
    if is_bot_handle(low) or low in _NOISE_TG_HANDLES:
        return ""
    if any(low.endswith(sfx) for sfx in _NON_PERSONAL_TG_SUFFIXES):
        return ""
    if company_slug and low.replace("_", "") == company_slug:
        return ""
    return handle


def normalize_investors(*raw_values: Any) -> list[str]:
    """Collect and deduplicate investor names across string, list[str], or list[dict]."""
    out: list[str] = []
    seen: set[str] = set()

    def _add(name: str) -> None:
        cleaned = " ".join(name.split()).strip(" ,;|")
        if not cleaned or cleaned.lower() in {"n/a", "none", "null", "unknown", "undisclosed", "-"}:
            return
        key = cleaned.casefold()
        if key not in seen:
            seen.add(key)
            out.append(cleaned)

    for raw in raw_values:
        if not raw:
            continue
        if isinstance(raw, str):
            for part in re.split(r"[,;|\n]+", raw):
                _add(part)
        elif isinstance(raw, Mapping):
            nm = raw.get("name") or raw.get("investor_name") or raw.get("title") or ""
            if nm:
                _add(str(nm))
        elif isinstance(raw, Sequence):
            for item in raw:
                if isinstance(item, Mapping):
                    nm = item.get("name") or item.get("investor_name") or item.get("title") or ""
                    if nm:
                        _add(str(nm))
                elif isinstance(item, str):
                    _add(item)
    return out


def _company_slug(company: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(company or "").lower())


def _normalize_chains(raw: Any) -> list[str]:
    if not raw:
        return []
    items = [raw] if isinstance(raw, str) else list(raw) if isinstance(raw, Sequence) else []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        val = str(item.get("name") if isinstance(item, Mapping) else item or "").strip()
        if val and val.casefold() not in seen:
            seen.add(val.casefold())
            out.append(val)
    return out


def _classify_vertical(
    company: str,
    description: str,
    categories: Sequence[str],
    chains: Sequence[str],
) -> tuple[str, str, int]:
    """Return `(vertical_label, canonical_crm_category, vertical_bonus_score)`."""
    blob = " ".join(
        [
            company,
            description,
            " ".join(str(c) for c in categories if c),
            " ".join(str(c) for c in chains if c),
        ]
    )
    best_vertical = "Web3"
    best_category = "Crypto / Web3"
    best_bonus = 5
    for v_label, crm_cat, bonus, pattern in _VERTICAL_RULES:
        if pattern.search(blob):
            if bonus > best_bonus:
                best_vertical = v_label
                best_category = crm_cat
                best_bonus = bonus
    return best_vertical, best_category, best_bonus


def evaluate_funded_project(
    record: Mapping[str, Any],
    *,
    max_age_days: int = 30,
    min_raise_usd: float = 500000.0,
    now_utc: datetime | None = None,
) -> tuple[bool, str, int]:
    """Filter and score a normalized funded-project candidate.

    Returns `(accepted, reject_reason, priority_score)`.
    Reject reason categories:
    - `invalid_name`
    - `grant_round`
    - `unpriced`
    - `below_min_raise`
    - `stale_date` (counts toward `skipped_old`)
    - `agency_or_service`
    - `coingecko_skip_asset`
    """
    company = " ".join(str(record.get("company") or "").split()).strip()
    if is_invalid_product_name(company):
        return False, "invalid_name", 0

    source_feed = str(record.get("source_feed") or "").strip().lower()
    round_name = " ".join(str(record.get("round_name") or "").split()).strip()
    description = " ".join(str(record.get("description") or "").split()).strip()
    categories = [str(c).strip() for c in (record.get("categories") or []) if str(c).strip()]
    chains = [str(c).strip() for c in (record.get("chains") or []) if str(c).strip()]

    # 1. Reject CoinGecko legacy mega-caps, stablecoins, wrapped tokens, and meme spam.
    if source_feed == "coingecko_trending":
        cg_id = str(record.get("coingecko_id") or "").strip().lower()
        if cg_id in _COINGECKO_SKIP_IDS:
            return False, "coingecko_skip_asset", 0
        if _COINGECKO_MEME_OR_WRAPPED_RE.search(f"{company} {description} {' '.join(categories)}"):
            return False, "coingecko_skip_asset", 0

    # 2. Reject grants, bounties, hackathons, donations, and non-dilutive awards.
    if round_name and _GRANT_ROUND_RE.search(round_name):
        return False, "grant_round", 0
    if not round_name and description and _GRANT_DESC_ONLY_RE.search(description):
        return False, "grant_round", 0

    # 3. Reject agencies, consultancies, VC funds, audit firms, and supply-side shops.
    cat_blob = " ".join(categories)
    if cat_blob and _WEB3_AGENCY_CATEGORY_RE.search(cat_blob):
        return False, "agency_or_service", 0
    if _AGENCY_COMPANY_SUFFIX_RE.search(company):
        return False, "agency_or_service", 0
    identity_blob = f"{company}\n{description}"
    if is_supply_side(identity_blob) or _WEB3_AGENCY_OR_SERVICE_RE.search(identity_blob):
        return False, "agency_or_service", 0

    # 4. Reject stale or missing announcement dates (> max_age_days).
    date_parsed = parse_announced_date(record.get("announced_date"), now_utc=now_utc)
    if date_parsed is None:
        return False, "stale_date", 0
    _iso_date, age_days = date_parsed
    if age_days > max(0, int(max_age_days)):
        return False, "stale_date", 0

    # 5. Reject unpriced/undisclosed rounds and raises below min_raise_usd.
    amount_usd = parse_amount_usd(record.get("amount_usd"), assume_millions_if_small=False)
    if amount_usd is None or amount_usd <= 0:
        return False, "unpriced", 0
    if round_name and _UNPRICED_ROUND_RE.fullmatch(round_name) and amount_usd <= 0:
        return False, "unpriced", 0
    if amount_usd < float(min_raise_usd):
        return False, "below_min_raise", 0

    # 6. Priority scoring for Consumer Web3 / TON / AI / DeFi / Gaming / Trading whales.
    _vertical, _crm_cat, vertical_bonus = _classify_vertical(
        company, description, categories, chains
    )
    score = vertical_bonus

    # Real VC funding feeds always outrank market-cap trending proxies.
    if source_feed in ("rootdata", "defillama_raises"):
        score += 25
    else:
        score += 5

    # Freshness bonus.
    if age_days <= 7:
        score += 15
    elif age_days <= 14:
        score += 10
    else:
        score += 5

    # Whale raise-size bonus.
    if amount_usd >= 10_000_000.0:
        score += 15
    elif amount_usd >= 3_000_000.0:
        score += 10
    elif amount_usd >= 1_000_000.0:
        score += 6
    else:
        score += 3

    # Contactability bonus.
    has_site = bool(record.get("website"))
    has_x = bool(record.get("twitter_url"))
    has_tg = bool(record.get("telegram_channel"))
    if has_site and has_x:
        score += 10
    elif has_site or has_x:
        score += 5
    if has_tg:
        score += 3

    return True, "", score


def _extract_rootdata_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, Mapping):
        return []
    # Check RootData API-level status when present.
    api_status = payload.get("result") if "result" in payload else payload.get("code")
    if api_status is not None:
        try:
            code_int = int(api_status)
        except (TypeError, ValueError):
            code_int = -1
        if code_int not in (0, 200):
            return []
    data = payload.get("data")
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, Mapping):
        for key in ("items", "list", "records", "results"):
            arr = data.get(key)
            if isinstance(arr, list):
                return [x for x in arr if isinstance(x, dict)]
    for key in ("items", "list", "results"):
        arr = payload.get(key)
        if isinstance(arr, list):
            return [x for x in arr if isinstance(x, dict)]
    return []


def _normalize_rootdata_item(item: Mapping[str, Any]) -> dict[str, Any]:
    company = " ".join(
        str(item.get("name") or item.get("project_name") or item.get("project") or "").split()
    ).strip()
    description = " ".join(
        str(
            item.get("one_liner")
            or item.get("description")
            or item.get("introduce")
            or item.get("brief")
            or item.get("summary")
            or ""
        ).split()
    ).strip()
    round_name = " ".join(
        str(item.get("rounds") or item.get("round") or item.get("round_name") or item.get("stage") or "").split()
    ).strip()

    raw_amount = item.get("amount_usd")
    if raw_amount is None:
        raw_amount = item.get("amount") if item.get("amount") is not None else item.get("raise_amount")
    amount_usd = parse_amount_usd(raw_amount, assume_millions_if_small=False)
    valuation_usd = parse_amount_usd(item.get("valuation"), assume_millions_if_small=False)

    raw_date = (
        item.get("published_time")
        or item.get("announced_date")
        or item.get("date")
        or item.get("time")
        or item.get("publish_time")
    )
    investors = normalize_investors(
        item.get("invests"),
        item.get("investors"),
        item.get("lead_investors"),
        item.get("other_investors"),
    )

    social = item.get("social_media") if isinstance(item.get("social_media"), Mapping) else {}
    website, domain = normalize_website_url(
        [
            item.get("website"),
            item.get("official_website"),
            item.get("project_url"),
            item.get("homepage"),
            social.get("website"),
            item.get("url"),
        ]
    )
    source_url = str(item.get("source_url") or item.get("news_url") or "").strip()
    if not source_url and item.get("project_id"):
        source_url = f"https://www.rootdata.com/Projects/detail/{item['project_id']}"

    twitter_url, x_handle = "", ""
    for x_cand in (
        item.get("X"),
        item.get("twitter_url"),
        item.get("twitter"),
        social.get("X"),
        social.get("twitter"),
        source_url,
    ):
        twitter_url, x_handle = normalize_twitter_url(x_cand, allow_bare=(x_cand is not source_url))
        if twitter_url:
            break

    tg_channel, tg_handle = "", ""
    for tg_cand in (
        item.get("telegram_channel"),
        item.get("telegram_url"),
        item.get("telegram"),
        social.get("telegram"),
    ):
        tg_channel, tg_handle = extract_telegram_channel_url(tg_cand)
        if tg_channel:
            break

    personal_tg = sanitize_personal_tg_username(
        item.get("founder_telegram") or item.get("personal_telegram") or "",
        company_slug=_company_slug(company),
    )

    categories: list[str] = []
    for cat_field in ("tags", "categories", "category", "sector"):
        val = item.get(cat_field)
        if isinstance(val, str) and val.strip():
            categories.append(val.strip())
        elif isinstance(val, Sequence):
            for entry in val:
                s = str(entry.get("name") if isinstance(entry, Mapping) else entry or "").strip()
                if s:
                    categories.append(s)

    chains = _normalize_chains(item.get("chains") or item.get("ecosystem"))

    return {
        "source_feed": "rootdata",
        "company": company,
        "description": description,
        "website": website,
        "company_domain": domain,
        "twitter_url": twitter_url,
        "x_handle": x_handle,
        "telegram_channel": tg_channel,
        "telegram_channel_handle": tg_handle,
        "personal_tg": personal_tg,
        "amount_usd": amount_usd,
        "valuation_usd": valuation_usd,
        "round_name": round_name,
        "investors": investors,
        "announced_date": raw_date,
        "categories": categories,
        "chains": chains,
        "source_url": source_url,
        "rootdata_project_id": str(item.get("project_id") or item.get("id") or "").strip(),
    }


def fetch_rootdata_raises(
    *,
    api_key: str,
    max_age_days: int,
    min_raise_usd: float,
    limit: int,
    now_utc: datetime,
    http_post_fn: Callable[..., Any] | None = None,
) -> tuple[bool, list[dict[str, Any]], str | None]:
    """Fetch recent funding rounds from RootData `/open/get_fac` if API key is present."""
    clean_key = str(api_key or "").strip()
    if not clean_key:
        return False, [], None

    start_dt = now_utc - timedelta(days=max(1, int(max_age_days)))
    payload = {
        "page": 1,
        "page_size": min(100, max(25, int(limit) * 3)),
        "start_time": start_dt.strftime("%Y-%m"),
        "end_time": now_utc.strftime("%Y-%m"),
        "min_amount": int(max(0, float(min_raise_usd))),
    }
    headers = {
        "apikey": clean_key,
        "language": "en",
        "Content-Type": "application/json",
    }
    status, data = _http_post_json(
        ROOTDATA_FAC_URL,
        payload=payload,
        headers=headers,
        http_post_fn=http_post_fn,
    )
    if status < 200 or status >= 300 or data is None:
        return False, [], f"rootdata:http_{status}"
    if isinstance(data, Mapping):
        api_code = data.get("result") if "result" in data else data.get("code")
        if api_code is not None:
            try:
                if int(api_code) not in (0, 200):
                    return False, [], f"rootdata:api_{api_code}"
            except (TypeError, ValueError):
                return False, [], f"rootdata:api_{api_code}"

    raw_items = _extract_rootdata_items(data)
    return True, [_normalize_rootdata_item(it) for it in raw_items], None


def _normalize_defillama_item(item: Mapping[str, Any]) -> dict[str, Any]:
    company = " ".join(str(item.get("name") or item.get("project") or "").split()).strip()
    sector = " ".join(str(item.get("sector") or "").split()).strip()
    cat = " ".join(str(item.get("category") or "").split()).strip()
    cat_group = " ".join(str(item.get("categoryGroup") or "").split()).strip()
    chains = _normalize_chains(item.get("chains"))
    desc = " ".join(str(item.get("description") or "").split()).strip()
    if not desc:
        parts = [p for p in (sector, cat, cat_group) if p]
        if chains:
            parts.append(f"Chains: {', '.join(chains[:4])}")
        desc = " | ".join(dict.fromkeys(parts))

    round_name = " ".join(str(item.get("round") or item.get("round_name") or "").split()).strip()
    if item.get("amount_usd") is not None:
        amount_usd = parse_amount_usd(item.get("amount_usd"), assume_millions_if_small=False)
    else:
        amount_usd = parse_amount_usd(item.get("amount"), assume_millions_if_small=True)
    valuation_usd = parse_amount_usd(item.get("valuation"), assume_millions_if_small=True)

    investors = normalize_investors(
        item.get("leadInvestors"),
        item.get("otherInvestors"),
        item.get("investors"),
    )

    website, domain = normalize_website_url(
        [item.get("website"), item.get("url"), item.get("project_url")]
    )
    source_url = str(item.get("source") or item.get("source_url") or "").strip()

    twitter_url, x_handle = "", ""
    for x_cand in (item.get("twitter_url"), item.get("twitter"), item.get("X"), source_url):
        twitter_url, x_handle = normalize_twitter_url(x_cand, allow_bare=(x_cand is not source_url))
        if twitter_url:
            break

    tg_channel, tg_handle = extract_telegram_channel_url(
        item.get("telegram_channel") or item.get("telegram") or ""
    )
    personal_tg = sanitize_personal_tg_username(
        item.get("founder_telegram") or item.get("personal_telegram") or "",
        company_slug=_company_slug(company),
    )

    categories = [c for c in (cat, cat_group, sector) if c]
    return {
        "source_feed": "defillama_raises",
        "company": company,
        "description": desc,
        "website": website,
        "company_domain": domain,
        "twitter_url": twitter_url,
        "x_handle": x_handle,
        "telegram_channel": tg_channel,
        "telegram_channel_handle": tg_handle,
        "personal_tg": personal_tg,
        "amount_usd": amount_usd,
        "valuation_usd": valuation_usd,
        "round_name": round_name,
        "investors": investors,
        "announced_date": item.get("date") if item.get("date") is not None else item.get("announced_date"),
        "categories": categories,
        "chains": chains,
        "source_url": source_url or "https://defillama.com/raises",
    }


def fetch_defillama_raises(
    *,
    http_get_fn: Callable[..., Any] | None = None,
) -> tuple[bool, list[dict[str, Any]], str | None]:
    """Fetch funding rounds from DefiLlama `/raises` with graceful fallback on 402/4xx/5xx."""
    status, data = _http_get_json(DEFILLAMA_RAISES_URL, http_get_fn=http_get_fn)
    if status < 200 or status >= 300 or data is None:
        return False, [], f"defillama_raises:http_{status}"

    raw_items: list[dict[str, Any]] = []
    if isinstance(data, Mapping) and isinstance(data.get("raises"), list):
        raw_items = [x for x in data["raises"] if isinstance(x, dict)]
    elif isinstance(data, list):
        raw_items = [x for x in data if isinstance(x, dict)]
    else:
        return False, [], "defillama_raises:invalid_payload"

    return True, [_normalize_defillama_item(it) for it in raw_items], None


def _normalize_coingecko_item(
    raw_entry: Mapping[str, Any],
    *,
    now_utc: datetime,
    detail: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    item = raw_entry.get("item") if isinstance(raw_entry.get("item"), Mapping) else raw_entry
    data_block = item.get("data") if isinstance(item.get("data"), Mapping) else {}
    content_block = data_block.get("content") if isinstance(data_block.get("content"), Mapping) else {}

    coin_id = str(item.get("id") or item.get("slug") or "").strip()
    company = " ".join(str(item.get("name") or "").split()).strip()
    symbol = str(item.get("symbol") or "").strip().upper()
    slug = str(item.get("slug") or coin_id).strip()

    desc = " ".join(
        str(
            content_block.get("description")
            or item.get("description")
            or ""
        ).split()
    ).strip()

    detail_links = detail.get("links") if isinstance(detail, Mapping) and isinstance(detail.get("links"), Mapping) else {}
    if not desc and isinstance(detail, Mapping):
        d_desc = detail.get("description")
        if isinstance(d_desc, Mapping):
            raw_en = re.sub(r"<[^>]+>", " ", str(d_desc.get("en") or ""))
            desc = " ".join(raw_en.split()).strip()[:360]
        elif isinstance(d_desc, str):
            desc = " ".join(d_desc.split()).strip()[:360]
    if not desc and company:
        desc = f"Trending Web3 project {company}" + (f" ({symbol})" if symbol else "")

    website, domain = normalize_website_url(
        [
            item.get("website"),
            item.get("homepage"),
            detail_links.get("homepage"),
        ]
    )

    twitter_url, x_handle = "", ""
    for x_cand in (
        item.get("twitter_url"),
        item.get("twitter"),
        item.get("twitter_screen_name"),
        detail_links.get("twitter_screen_name"),
    ):
        twitter_url, x_handle = normalize_twitter_url(x_cand, allow_bare=True)
        if twitter_url:
            break

    tg_channel, tg_handle = "", ""
    for tg_cand in (
        item.get("telegram_channel"),
        item.get("telegram_channel_identifier"),
        detail_links.get("telegram_channel_identifier"),
    ):
        tg_channel, tg_handle = extract_telegram_channel_url(tg_cand)
        if tg_channel:
            break

    personal_tg = sanitize_personal_tg_username(
        item.get("founder_telegram") or item.get("personal_telegram") or "",
        company_slug=_company_slug(company),
    )

    market_cap_usd = parse_amount_usd(data_block.get("market_cap"), assume_millions_if_small=False)
    volume_24h_usd = parse_amount_usd(data_block.get("total_volume"), assume_millions_if_small=False)
    explicit_amount = parse_amount_usd(
        item.get("amount_usd") if item.get("amount_usd") is not None else item.get("amount"),
        assume_millions_if_small=False,
    )
    amount_usd = explicit_amount or market_cap_usd or volume_24h_usd

    categories: list[str] = []
    for src_cats in (item.get("categories"), detail.get("categories") if isinstance(detail, Mapping) else None):
        if isinstance(src_cats, Sequence) and not isinstance(src_cats, str):
            for c in src_cats:
                cs = str(c or "").strip()
                if cs and cs not in categories:
                    categories.append(cs)

    chains: list[str] = []
    for c in categories:
        low = c.lower()
        if "ton ecosystem" in low or low == "ton":
            chains.append("TON")
        elif "solana" in low:
            chains.append("Solana")
        elif "base ecosystem" in low:
            chains.append("Base")
        elif "arbitrum" in low:
            chains.append("Arbitrum")
        elif "ethereum" in low:
            chains.append("Ethereum")
        elif "bnb" in low:
            chains.append("BNB Chain")

    raw_date = item.get("announced_date") or item.get("published_time") or item.get("date")
    if raw_date is None:
        raw_date = now_utc.date().isoformat()

    source_url = f"https://www.coingecko.com/en/coins/{slug}" if slug else "https://www.coingecko.com/"
    return {
        "source_feed": "coingecko_trending",
        "coingecko_id": coin_id,
        "symbol": symbol,
        "market_cap_rank": item.get("market_cap_rank"),
        "market_cap_usd": market_cap_usd,
        "volume_24h_usd": volume_24h_usd,
        "company": company,
        "description": desc,
        "website": website,
        "company_domain": domain,
        "twitter_url": twitter_url,
        "x_handle": x_handle,
        "telegram_channel": tg_channel,
        "telegram_channel_handle": tg_handle,
        "personal_tg": personal_tg,
        "amount_usd": amount_usd,
        "valuation_usd": market_cap_usd,
        "round_name": str(item.get("round_name") or item.get("round") or "CoinGecko Trending").strip(),
        "investors": normalize_investors(item.get("investors")),
        "announced_date": raw_date,
        "categories": categories,
        "chains": list(dict.fromkeys(chains)),
        "source_url": source_url,
    }


def fetch_coingecko_trending(
    *,
    now_utc: datetime,
    max_detail_fetches: int = DEFAULT_MAX_COINGECKO_DETAIL_FETCHES,
    http_get_fn: Callable[..., Any] | None = None,
) -> tuple[bool, list[dict[str, Any]], str | None]:
    """Fetch trending Web3 projects from CoinGecko public search/trending endpoint."""
    status, data = _http_get_json(COINGECKO_TRENDING_URL, http_get_fn=http_get_fn)
    if status < 200 or status >= 300 or data is None:
        return False, [], f"coingecko_trending:http_{status}"

    if isinstance(data, Mapping) and isinstance(data.get("coins"), list):
        raw_coins = [c for c in data["coins"] if isinstance(c, Mapping)]
    elif isinstance(data, list):
        raw_coins = [c for c in data if isinstance(c, Mapping)]
    else:
        return False, [], "coingecko_trending:invalid_payload"

    records: list[dict[str, Any]] = []
    detail_fetches = 0
    rate_limited = False

    for entry in raw_coins:
        cand = _normalize_coingecko_item(entry, now_utc=now_utc)
        cg_id = str(cand.get("coingecko_id") or "").strip().lower()
        if (
            not rate_limited
            and cg_id
            and cg_id not in _COINGECKO_SKIP_IDS
            and not _COINGECKO_MEME_OR_WRAPPED_RE.search(f"{cand['company']} {cand['description']}")
            and (not cand["website"] or not cand["twitter_url"])
            and detail_fetches < max(0, int(max_detail_fetches))
        ):
            detail_url = COINGECKO_COIN_DETAIL_URL_TMPL.format(
                coin_id=quote(cg_id, safe="")
            )
            if http_get_fn is None and detail_fetches > 0:
                time.sleep(0.2)
            d_status, d_payload = _http_get_json(detail_url, http_get_fn=http_get_fn, timeout=8.0)
            detail_fetches += 1
            if d_status in (0, 429):
                rate_limited = True
            elif 200 <= d_status < 300 and isinstance(d_payload, Mapping):
                cand = _normalize_coingecko_item(entry, now_utc=now_utc, detail=d_payload)
        records.append(cand)

    return True, records, None


def _candidate_dedup_keys(cand: Mapping[str, Any]) -> list[str]:
    keys: list[str] = []
    slug = _company_slug(str(cand.get("company") or ""))
    if slug:
        keys.append(f"company:{slug}")
    domain = str(cand.get("company_domain") or "").strip().lower()
    if domain:
        keys.append(f"domain:{domain}")
    x_handle = str(cand.get("x_handle") or "").strip().lower()
    if x_handle:
        keys.append(f"x:{x_handle}")
    rd_id = str(cand.get("rootdata_project_id") or "").strip()
    if rd_id:
        keys.append(f"rootdata:{rd_id}")
    cg_id = str(cand.get("coingecko_id") or "").strip().lower()
    if cg_id:
        keys.append(f"cg:{cg_id}")
    return list(dict.fromkeys(keys))


def _merge_cross_source_candidates(candidates: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge duplicate projects across RootData/DefiLlama/CoinGecko, enriching missing fields."""
    merged: list[dict[str, Any]] = []
    key_to_idx: dict[str, int] = {}

    for cand in candidates:
        keys = _candidate_dedup_keys(cand)
        if not keys:
            continue
        existing_idx = next((key_to_idx[k] for k in keys if k in key_to_idx), None)
        if existing_idx is None:
            idx = len(merged)
            merged.append(dict(cand))
            for k in keys:
                key_to_idx[k] = idx
            continue

        base = merged[existing_idx]
        # Prefer explicit VC funding source over CoinGecko trending proxy.
        base_is_vc = base.get("source_feed") in ("rootdata", "defillama_raises")
        cand_is_vc = cand.get("source_feed") in ("rootdata", "defillama_raises")
        if cand_is_vc and not base_is_vc:
            primary, secondary = dict(cand), base
        else:
            primary, secondary = base, cand

        for field in (
            "website",
            "company_domain",
            "twitter_url",
            "x_handle",
            "telegram_channel",
            "telegram_channel_handle",
            "personal_tg",
            "description",
            "round_name",
            "source_url",
            "valuation_usd",
            "rootdata_project_id",
            "coingecko_id",
        ):
            if not primary.get(field) and secondary.get(field):
                primary[field] = secondary[field]
        if not primary.get("amount_usd") and secondary.get("amount_usd"):
            primary["amount_usd"] = secondary["amount_usd"]
        if not primary.get("announced_date") and secondary.get("announced_date"):
            primary["announced_date"] = secondary["announced_date"]

        primary["investors"] = normalize_investors(
            primary.get("investors"), secondary.get("investors")
        )
        primary["categories"] = list(
            dict.fromkeys(list(primary.get("categories") or []) + list(secondary.get("categories") or []))
        )
        primary["chains"] = list(
            dict.fromkeys(list(primary.get("chains") or []) + list(secondary.get("chains") or []))
        )
        merged[existing_idx] = primary
        for k in _candidate_dedup_keys(primary):
            key_to_idx[k] = existing_idx

    return merged


def _format_usd_short(amount: float) -> str:
    if amount >= 1_000_000_000.0:
        val = f"{amount / 1_000_000_000.0:.2f}".rstrip("0").rstrip(".")
        return f"${val}B"
    if amount >= 1_000_000.0:
        val = f"{amount / 1_000_000.0:.2f}".rstrip("0").rstrip(".")
        return f"${val}M"
    if amount >= 1_000.0:
        val = f"{amount / 1_000.0:.1f}".rstrip("0").rstrip(".")
        return f"${val}K"
    return f"${amount:,.0f}"


def _build_canonical_lead_row(
    cand: Mapping[str, Any],
    *,
    iso_date: str,
    priority_score: int,
) -> dict[str, Any]:
    company = str(cand["company"]).strip()
    slug = _company_slug(company)
    website = str(cand.get("website") or "").strip()
    domain = str(cand.get("company_domain") or "").strip()
    twitter_url = str(cand.get("twitter_url") or "").strip()
    tg_channel = str(cand.get("telegram_channel") or "").strip()
    source_url = str(cand.get("source_url") or "").strip()
    description = str(cand.get("description") or "").strip()
    round_name = str(cand.get("round_name") or "").strip() or "Funding Round"
    investors = list(cand.get("investors") or [])
    chains = list(cand.get("chains") or [])
    categories = list(cand.get("categories") or [])
    amount_usd = float(cand.get("amount_usd") or 0.0)
    valuation_usd = cand.get("valuation_usd")
    source_feed = str(cand.get("source_feed") or "rootdata").strip()

    # Sacred Rule enforcement: bots/channels/groups NEVER enter username fields.
    personal_tg = sanitize_personal_tg_username(
        cand.get("personal_tg") or "",
        company_slug=slug,
    )

    vertical, crm_category, _ = _classify_vertical(company, description, categories, chains)

    if source_feed == "coingecko_trending" and round_name == "CoinGecko Trending":
        funding_parts = [
            f"Trending on CoinGecko ({_format_usd_short(amount_usd)} mcap) on {iso_date}"
        ]
    else:
        funding_parts = [f"Raised {_format_usd_short(amount_usd)} ({round_name}) on {iso_date}"]
    if investors:
        funding_parts.append(f"Investors: {', '.join(investors[:5])}")
    if chains:
        funding_parts.append(f"Chains: {', '.join(chains[:4])}")
    if description:
        funding_parts.append(description)
    bio_summary = " | ".join(funding_parts)[:500]
    final_desc = description or bio_summary

    links: list[str] = []
    seen_links: set[str] = set()
    for link_cand in (website, twitter_url, tg_channel, source_url):
        val = str(link_cand or "").strip()
        if not val:
            continue
        m_tg = _TG_URL_RE.match(val)
        if m_tg and is_bot_handle(m_tg.group(1)):
            continue
        if val.lower() not in seen_links:
            seen_links.add(val.lower())
            links.append(val)

    contact_channels: list[str] = []
    if personal_tg:
        contact_channels.append("telegram")
    if twitter_url:
        contact_channels.append("x")
    if website:
        contact_channels.append("site")

    dedup_seed = (domain or str(cand.get("x_handle") or "") or slug or company).lower()
    dedup_id = (
        int.from_bytes(hashlib.blake2b(dedup_seed.encode("utf-8"), digest_size=4).digest(), "big")
        & 0x7FFFFFFF
    ) or 1

    extra: dict[str, Any] = {
        "amount_usd": round(amount_usd, 2),
        "round_name": round_name,
        "investors": investors,
        "announced_date": iso_date,
        "source_feed": source_feed,
        "vertical": vertical,
        "chains": chains,
        "priority_score": int(priority_score),
    }
    if valuation_usd is not None:
        extra["valuation_usd"] = round(float(valuation_usd), 2)
    if source_feed == "coingecko_trending":
        extra["metric_type"] = "market_cap_proxy"
        if cand.get("coingecko_id"):
            extra["coingecko_id"] = str(cand["coingecko_id"])
        if cand.get("market_cap_rank") is not None:
            extra["market_cap_rank"] = cand["market_cap_rank"]
        if cand.get("volume_24h_usd") is not None:
            extra["volume_24h_usd"] = round(float(cand["volume_24h_usd"]), 2)

    row: dict[str, Any] = {
        "dedup_id": dedup_id,
        "lead_source": LEAD_SOURCE,
        "source": LEAD_SOURCE,
        "segment": "whale",
        "category": crm_category,
        "company": company,
        "project": company,
        "name": company,
        "username": personal_tg,
        "telegram_username": personal_tg,
        "tg_username": personal_tg,
        "provider": "telegram" if personal_tg else "",
        "website": website,
        "project_url": website,
        "site": website,
        "company_domain": domain,
        "twitter_url": twitter_url,
        "telegram_channel": tg_channel,
        "telegram_group": tg_channel,
        "description": final_desc,
        "what_they_do": final_desc,
        "bio": bio_summary,
        "links": links,
        "contact_channels": contact_channels,
        "source_url": source_url,
        "extra": extra,
    }
    if twitter_url:
        row["founder_x"] = twitter_url
    return row


def _load_seen(seen_path: Path, *, today: date) -> dict[str, str]:
    if not seen_path.is_file():
        return {}
    try:
        raw = json.loads(seen_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    cutoff = today - timedelta(days=SEEN_DAYS)
    out: dict[str, str] = {}

    if isinstance(raw, list):
        for item in raw:
            key = str(item or "").strip().lower()
            if key:
                out[key] = today.isoformat()
        return out

    if isinstance(raw, Mapping):
        mapping = raw.get("seen") if isinstance(raw.get("seen"), Mapping) else raw
        for k, v in mapping.items():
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
    ) as tmp:
        tmp.write(text)
        tmp_path = Path(tmp.name)
    os.replace(tmp_path, path)


def _save_seen(seen_path: Path, seen_map: Mapping[str, str], *, today: date) -> None:
    payload = {
        "updated_at": today.isoformat(),
        "seen": dict(sorted(seen_map.items())),
    }
    _atomic_write_text(seen_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def collect_rootdata_leads(
    output_path: Path,
    seen_path: Path,
    *,
    limit: int = 40,
    max_age_days: int = 30,
    min_raise_usd: float = 500000.0,
    http_get_fn: Callable[..., Any] | None = None,
    http_post_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Discover freshly funded Web3/Crypto/AI whale leads across $0 public/free APIs."""
    out_file = Path(output_path)
    seen_file = Path(seen_path)
    bounded_limit = max(0, int(limit))
    eff_max_age = max(0, int(max_age_days))
    eff_min_raise = max(0.0, float(min_raise_usd))

    now_utc = datetime.now(timezone.utc)
    today = now_utc.date()
    today_iso = today.isoformat()

    seen_map = _load_seen(seen_file, today=today)
    sources_used: list[str] = []
    errors: list[str] = []
    raw_candidates: list[dict[str, Any]] = []

    if bounded_limit == 0:
        _atomic_write_text(out_file, "")
        _save_seen(seen_file, seen_map, today=today)
        return {
            "collected": 0,
            "sources_used": sources_used,
            "skipped_seen": 0,
            "skipped_old": 0,
            "skipped_filtered": 0,
            "skipped_amount": 0,
            "output_path": str(out_file),
            "seen_path": str(seen_file),
            "errors": errors,
        }

    # 1. RootData Free API (graceful skip when ROOTDATA_API_KEY is absent).
    rootdata_key = os.environ.get("ROOTDATA_API_KEY", "").strip()
    if rootdata_key:
        rd_ok, rd_items, rd_err = fetch_rootdata_raises(
            api_key=rootdata_key,
            max_age_days=eff_max_age,
            min_raise_usd=eff_min_raise,
            limit=bounded_limit,
            now_utc=now_utc,
            http_post_fn=http_post_fn,
        )
        if rd_ok:
            sources_used.append("rootdata")
            raw_candidates.extend(rd_items)
        elif rd_err:
            errors.append(rd_err)

    # 2. DefiLlama public raises feed ($0, graceful fallback on HTTP 402/4xx/5xx).
    dl_ok, dl_items, dl_err = fetch_defillama_raises(http_get_fn=http_get_fn)
    if dl_ok:
        sources_used.append("defillama_raises")
        raw_candidates.extend(dl_items)
    elif dl_err:
        errors.append(dl_err)

    # Check how many unseen valid leads we already have from primary VC raise feeds.
    pre_merged = _merge_cross_source_candidates(raw_candidates)
    primary_unseen_valid = 0
    for cand in pre_merged:
        ok, _reason, _score = evaluate_funded_project(
            cand,
            max_age_days=eff_max_age,
            min_raise_usd=eff_min_raise,
            now_utc=now_utc,
        )
        if not ok:
            continue
        dkeys = _candidate_dedup_keys(cand)
        if dkeys and not any(k in seen_map for k in dkeys):
            primary_unseen_valid += 1

    # 3. CoinGecko trending fallback/supplement when primary feeds yield < limit.
    if primary_unseen_valid < bounded_limit:
        remaining = bounded_limit - primary_unseen_valid
        cg_ok, cg_items, cg_err = fetch_coingecko_trending(
            now_utc=now_utc,
            max_detail_fetches=min(DEFAULT_MAX_COINGECKO_DETAIL_FETCHES, max(4, remaining)),
            http_get_fn=http_get_fn,
        )
        if cg_ok:
            sources_used.append("coingecko_trending")
            raw_candidates.extend(cg_items)
        elif cg_err:
            errors.append(cg_err)

    merged_candidates = _merge_cross_source_candidates(raw_candidates)

    skipped_old = 0
    skipped_amount = 0
    skipped_filtered = 0
    accepted: list[tuple[int, int, float, str, dict[str, Any], str]] = []

    for cand in merged_candidates:
        ok, reason, score = evaluate_funded_project(
            cand,
            max_age_days=eff_max_age,
            min_raise_usd=eff_min_raise,
            now_utc=now_utc,
        )
        if not ok:
            if reason == "stale_date":
                skipped_old += 1
            elif reason in ("unpriced", "below_min_raise"):
                skipped_amount += 1
            else:
                skipped_filtered += 1
            continue
        parsed_dt = parse_announced_date(cand.get("announced_date"), now_utc=now_utc)
        iso_date, age_days = parsed_dt if parsed_dt is not None else (today_iso, 0)
        amount_val = float(cand.get("amount_usd") or 0.0)
        accepted.append(
            (-score, age_days, -amount_val, str(cand.get("company") or "").lower(), cand, iso_date)
        )

    accepted.sort(key=lambda item: (item[0], item[1], item[2], item[3]))

    emitted: list[dict[str, Any]] = []
    skipped_seen = 0
    batch_seen: set[str] = set()

    for neg_score, _age, _neg_amt, _low_name, cand, iso_date in accepted:
        if len(emitted) >= bounded_limit:
            break
        dkeys = _candidate_dedup_keys(cand)
        if not dkeys:
            continue
        if any(k in seen_map for k in dkeys):
            skipped_seen += 1
            continue
        if any(k in batch_seen for k in dkeys):
            continue

        row = _build_canonical_lead_row(
            cand,
            iso_date=iso_date,
            priority_score=-neg_score,
        )
        # Final Sacred Invariant defensive sweep on username fields.
        slug = _company_slug(row["company"])
        for u_field in ("username", "telegram_username", "tg_username"):
            val = str(row.get(u_field) or "").strip()
            if val and not sanitize_personal_tg_username(val, company_slug=slug):
                row[u_field] = ""

        batch_seen.update(dkeys)
        for k in dkeys:
            seen_map[k] = today_iso
        emitted.append(row)

    jsonl_payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in emitted)
    if jsonl_payload:
        jsonl_payload += "\n"
    _atomic_write_text(out_file, jsonl_payload)
    _save_seen(seen_file, seen_map, today=today)

    return {
        "collected": len(emitted),
        "sources_used": sources_used,
        "skipped_seen": skipped_seen,
        "skipped_old": skipped_old,
        "skipped_filtered": skipped_filtered,
        "skipped_amount": skipped_amount,
        "output_path": str(out_file),
        "seen_path": str(seen_file),
        "errors": errors,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for freshly funded Web3/Crypto/AI discovery."""
    state_dir = _default_state_dir()
    parser = argparse.ArgumentParser(
        description="Discover freshly funded Web3/Crypto/AI startups ($0 RootData + DefiLlama + CoinGecko).",
    )
    parser.add_argument(
        "--output",
        default=str(state_dir / "rootdata_leads.jsonl"),
        help="Destination JSONL path for discovered funded leads.",
    )
    parser.add_argument(
        "--seen",
        default=str(state_dir / "rootdata_seen.json"),
        help="Path to atomic seen-state JSON file (default: rootdata_seen.json).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=40,
        help="Maximum number of leads to emit per run.",
    )
    parser.add_argument(
        "--max-age-days",
        type=int,
        default=30,
        help="Maximum funding announcement age in days (default: 30).",
    )
    parser.add_argument(
        "--min-raise-usd",
        type=float,
        default=500000.0,
        help="Minimum funding amount in USD (default: 500000).",
    )
    args = parser.parse_args(argv)

    summary = collect_rootdata_leads(
        output_path=Path(args.output),
        seen_path=Path(args.seen),
        limit=max(0, int(args.limit)),
        max_age_days=max(0, int(args.max_age_days)),
        min_raise_usd=max(0.0, float(args.min_raise_usd)),
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
