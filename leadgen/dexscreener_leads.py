#!/usr/bin/env python3
"""$0 DEXScreener Boosts & Paid Ads whale lead discovery module.

Discovers Crypto/Web3/TON/DeFi projects actively spending marketing budget on
DEXScreener Boosts & Paid Ads using the public 60 req/min API:
1. ``https://api.dexscreener.com/token-boosts/top/v1``
2. ``https://api.dexscreener.com/token-boosts/latest/v1``
3. ``https://api.dexscreener.com/tokens/v1/{chainId}/{tokenAddresses}``

Filters out rug-pulls, low-liquidity / low-volume tokens, ghost tokens missing
website+socials, and meme spam without a real product or team. Emits canonical
``crmtg`` leadgen JSONL rows matching ``leadgen/tma_apps.py`` with strict
Sacred Rule isolation: ``*bot`` handles and public group/channel links NEVER
enter ``username``, ``telegram_username``, or ``tg_username``; group/channel
links are placed into ``telegram_group`` / ``telegram_channel`` so Layer-0
``tg_group_admins`` can resolve real founders.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from datetime import date, timedelta
import hashlib
import inspect
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import requests

try:
    from leadgen.supply_side import PLATFORM_AGGREGATOR_HOSTS
    from leadgen.tg_channel_graph import SKIP_SITE_HOSTS, is_bot_handle
    from leadgen.tg_to_gsheet import email_of_text
except ImportError:  # pragma: no cover - direct script execution fallback
    from supply_side import PLATFORM_AGGREGATOR_HOSTS  # type: ignore[no-redef]
    from tg_channel_graph import SKIP_SITE_HOSTS, is_bot_handle  # type: ignore[no-redef]
    from tg_to_gsheet import email_of_text  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

DEXSCREENER_BOOSTS_LATEST_URL = "https://api.dexscreener.com/token-boosts/latest/v1"
DEXSCREENER_BOOSTS_TOP_URL = "https://api.dexscreener.com/token-boosts/top/v1"
DEXSCREENER_TOKENS_URL_TEMPLATE = (
    "https://api.dexscreener.com/tokens/v1/{chain_id}/{token_addresses}"
)

SEEN_DAYS = 90
MAX_TOKENS_PER_BATCH = 30
DEFAULT_HTTP_TIMEOUT_SEC = 12.0
DEFAULT_MIN_LIQUIDITY_USD = 25000.0
DEFAULT_MIN_VOLUME_24H_USD = 15000.0
DEFAULT_RATE_LIMIT_INTERVAL_SEC = 1.05
RUG_PRICE_COLLAPSE_H24_PCT = -85.0

_STATIC_ASSET_EXTS: tuple[str, ...] = (
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".svg",
    ".gif",
    ".ico",
    ".mp4",
    ".mov",
    ".webm",
    ".pdf",
    ".css",
    ".js",
)

_DEX_NON_PROJECT_WEBSITE_HOSTS: frozenset[str] = frozenset(
    {
        *SKIP_SITE_HOSTS,
        *PLATFORM_AGGREGATOR_HOSTS,
        "dexscreener.com",
        "cdn.dexscreener.com",
        "dextools.io",
        "birdeye.so",
        "geckoterminal.com",
        "coingecko.com",
        "coinmarketcap.com",
        "defined.fi",
        "gmgn.ai",
        "bullx.io",
        "photon-sol.tinyastro.io",
        "pump.fun",
        "moonshot.cc",
        "four.meme",
        "sunpump.meme",
        "gra.fun",
        "etherscan.io",
        "solscan.io",
        "bscscan.com",
        "basescan.org",
        "arbiscan.io",
        "optimistic.etherscan.io",
        "polygonscan.com",
        "snowtrace.io",
        "tonviewer.com",
        "tonscan.org",
        "suiscan.xyz",
        "t.me",
        "telegram.me",
        "telegram.dog",
        "x.com",
        "twitter.com",
        "mobile.twitter.com",
        "discord.gg",
        "discord.com",
        "instagram.com",
        "tiktok.com",
        "youtube.com",
        "youtu.be",
        "facebook.com",
        "fb.com",
        "linkedin.com",
        "reddit.com",
        "medium.com",
        "linktr.ee",
        "bio.link",
        "beacons.ai",
        "github.com",
    }
)

_TG_NOISE_HANDLES: frozenset[str] = frozenset(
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
        "durov",
        "faq",
        "privacy",
        "botfather",
        "news",
        "support",
        "admin",
        "info",
        "channel",
        "m",
        "k",
        "a",
        "z",
    }
)

_NON_PERSONAL_TG_SUFFIXES: tuple[str, ...] = (
    "_official",
    "official",
    "_channel",
    "channel",
    "_news",
    "news",
    "_announcements",
    "_announcement",
    "_community",
    "community",
    "_group",
    "group",
    "_chat",
    "chat",
    "_support",
    "support",
    "_helpdesk",
    "_updates",
    "_alerts",
    "_portal",
    "portal",
    "_coin",
    "_token",
    "_swap",
    "_dex",
    "_finance",
    "_protocol",
    "_labs",
    "_dao",
    "_network",
    "_hq",
    "_app",
    "bot",
    "_bot",
)

_X_RESERVED_PATHS: frozenset[str] = frozenset(
    {
        "home",
        "explore",
        "search",
        "intent",
        "share",
        "i",
        "hashtag",
        "settings",
        "notifications",
        "messages",
        "compose",
        "login",
        "signup",
        "tos",
        "privacy",
        "status",
    }
)

_TG_HANDLE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_TG_INVITE_HASH_RE = re.compile(r"^[A-Za-z0-9_-]{6,}$")
_X_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>()\[\]\"']+", re.IGNORECASE)
_TG_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/([^\s\"'<>\]\)]+)",
    re.IGNORECASE,
)
_X_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/([^\s\"'<>\]\)]+)",
    re.IGNORECASE,
)
_EXPLICIT_FOUNDER_TG_RE = re.compile(
    r"\b(?:founder|co[- ]?founder|ceo|owner|bd|bizdev|partnerships?|marketing\s+lead|growth\s+lead|personal)\s+"
    r"(?:tg|telegram|dm|pm|contact)\s*[:\-–—]?\s*"
    r"(?:@|(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/)"
    r"([A-Za-z][A-Za-z0-9_]{3,31})\b",
    re.IGNORECASE,
)

# Explicit meme/scam/spam indicators (always reject unless clearly NOT pure meme).
_HARD_MEME_RE = re.compile(
    r"\b(?:"
    r"memecoin|meme\s+coin|meme\s+token|pure\s+meme|just\s+a\s+meme|autobot\s+of\s+memes|"
    r"shitcoin|no\s+utility|zero\s+utility|community\s+takeover|"
    r"1000x|100x\s+gem|to\s+the\s+moon|rugproof|rug[- ]?proof|"
    r"pump\.?fun|tap[- ]?to[- ]?earn|tap[- ]?to[- ]?mine|tap2earn|clicker\s+game|"
    r"airdrop\s+farm|referral\s+farm|online\s+casino|crypto\s+gambling|spin[- ]?to[- ]?earn"
    r")\b",
    re.IGNORECASE,
)

_SOFT_MEME_RE = re.compile(
    r"\b(?:"
    r"meme|memes|pepe|doge|shiba|shib|wojak|floki|bonk|wif|inu|catcoin|dogcoin|"
    r"cat\s+token|dog\s+token|frog\s+token|frog\s+coin|fartcoin|buttcoin|joke\s+token|"
    r"cult\s+coin|vibe\s+coin|troll\s+coin|degen|wagmi|ngmi|moonshot|skibidi|retardio|"
    r"chill\s+guy|hawktuah|gooner|elon\s+musk|maga\s+coin|trump\s+coin|biden\s+coin|"
    r"cto|fair\s+launch|stealth\s+launch|wen\s+lambo|ape\s+in"
    r")\b",
    re.IGNORECASE,
)

_PRODUCT_OR_TEAM_RE = re.compile(
    r"\b(?:"
    r"protocol|defi|dex|amm|swap|wallet|sdk|api|infrastructure|infra|web3|dapp|"
    r"layer[- ]?2|rollup|zk[- ]?rollup|bridge|cross[- ]?chain|omnichain|blockchain|"
    r"lending|borrowing|perpetuals?|perps|derivatives|options|orderbook|liquidity|"
    r"staking|restaking|liquid\s+staking|yield|vault|vaults|aggregator|finance|"
    r"payments?|fintech|checkout|merchant|card|neobank|stablecoin|treasury|"
    r"launchpad|analytics|terminal|dashboard|portfolio|indexer|oracle|depin|compute|"
    r"ai\s+agent|ai\s+platform|consumer\s+ai|copilot|saas|marketplace|exchange|custody|"
    r"rwa|real[- ]?world\s+asset|trading\s+platform|smart\s+contract|tokenization|"
    r"audited|audit|certik|hacken|openzeppelin|founded\s+by|built\s+by|team|founders?|"
    r"backed\s+by|studio|mini\s+app|mobile\s+app|ecosystem|platform|software|engine|network"
    r")\b",
    re.IGNORECASE,
)


def _default_state_dir() -> Path:
    env_dir = str(os.environ.get("CRMTG_LEADGEN_STATE_DIR") or "").strip()
    if env_dir:
        return Path(env_dir)
    return Path(__file__).resolve().parent.parent / "data" / "leadgen_state"


def _to_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if num != num:  # NaN guard
        return default
    return num


def _to_optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num:
        return None
    return num


def _call_with_supported_kwargs(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return fn(*args, **kwargs)
        filtered = {k: v for k, v in kwargs.items() if k in params}
        return fn(*args, **filtered)
    except (TypeError, ValueError):
        return fn(*args)


def _clean_project_website(raw_url: Any) -> str:
    raw = str(raw_url or "").strip().rstrip(".,;:!?)\"'>]")
    if not raw or " " in raw:
        return ""
    if not re.match(r"^https?://", raw, re.IGNORECASE):
        if "." in raw and "/" not in raw.split(".")[0]:
            raw = "https://" + raw
        else:
            return ""
    try:
        parsed = urlparse(raw)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower().removeprefix("www.").rstrip(".")
    if not host or "." not in host:
        return ""
    if host in _DEX_NON_PROJECT_WEBSITE_HOSTS or any(
        host.endswith("." + skip) for skip in _DEX_NON_PROJECT_WEBSITE_HOSTS
    ):
        return ""
    if (parsed.path or "").lower().endswith(_STATIC_ASSET_EXTS):
        return ""
    return raw


def _extract_x_handle_from_url(raw_url: Any) -> str:
    raw = str(raw_url or "").strip().rstrip(".,;:!?)\"'>]")
    if not raw:
        return ""
    m = _X_URL_RE.search(raw)
    if not m:
        return ""
    path = m.group(1).split("?", 1)[0].split("#", 1)[0].strip("/")
    if not path:
        return ""
    first = path.split("/", 1)[0].lstrip("@").strip()
    if not first or first.lower() in _X_RESERVED_PATHS:
        return ""
    if not _X_HANDLE_RE.fullmatch(first):
        return ""
    return first


def _parse_telegram_url(raw_url: Any) -> tuple[str, str, str]:
    """Parse a Telegram URL into ``(kind, normalized_link, bare_handle)``.

    ``kind`` is one of ``""``, ``"bot"``, ``"invite"``, ``"public"``.
    """
    raw = str(raw_url or "").strip().rstrip(".,;:!?)\"'>]")
    if not raw:
        return "", "", ""
    low = raw.lower()
    if low.startswith("tg://resolve"):
        m = re.search(r"domain=([A-Za-z][A-Za-z0-9_]{2,31})", raw, re.IGNORECASE)
        if not m:
            return "", "", ""
        handle = m.group(1)
        if is_bot_handle(handle) or "startapp=" in low or "start=" in low:
            return "bot", "", handle
        if handle.lower() in _TG_NOISE_HANDLES or not _TG_HANDLE_RE.fullmatch(handle):
            return "", "", ""
        return "public", f"https://t.me/{handle}", handle

    m = _TG_URL_RE.search(raw)
    if not m:
        return "", "", ""

    captured = m.group(1).strip().rstrip(".,;:!?)\"'>]")
    path_and_query, _, _frag = captured.partition("#")
    path_only, _, query_str = path_and_query.partition("?")
    qs = parse_qs(query_str, keep_blank_values=True) if query_str else {}
    segments = [seg for seg in path_only.strip("/").split("/") if seg]
    if not segments:
        return "", "", ""

    first = segments[0]
    first_low = first.lower()

    if first.startswith("+"):
        invite_hash = first[1:]
        if _TG_INVITE_HASH_RE.fullmatch(invite_hash) and re.search(r"[A-Za-z]", invite_hash):
            return "invite", f"https://t.me/+{invite_hash}", ""
        return "", "", ""

    if first_low == "joinchat":
        if len(segments) >= 2:
            invite_hash = segments[1]
            if _TG_INVITE_HASH_RE.fullmatch(invite_hash) and re.search(r"[A-Za-z]", invite_hash):
                return "invite", f"https://t.me/joinchat/{invite_hash}", ""
        return "", "", ""

    if first_low == "s":
        if len(segments) < 2:
            return "", "", ""
        handle = segments[1].lstrip("@")
    elif first_low in _TG_NOISE_HANDLES:
        return "", "", ""
    else:
        handle = first.lstrip("@")

    handle_low = handle.lower()
    if is_bot_handle(handle) or any(k in qs for k in ("startapp", "start", "startgroup")):
        return "bot", "", handle
    if handle_low in _TG_NOISE_HANDLES or not _TG_HANDLE_RE.fullmatch(handle):
        return "", "", ""
    return "public", f"https://t.me/{handle}", handle


def _is_verified_personal_tg_handle(
    raw_handle: Any,
    *,
    blocked_handles: frozenset[str] = frozenset(),
) -> bool:
    handle = str(raw_handle or "").strip().lstrip("@")
    if not handle or not _TG_HANDLE_RE.fullmatch(handle):
        return False
    low = handle.lower()
    if low in _TG_NOISE_HANDLES or low in blocked_handles:
        return False
    if is_bot_handle(handle):
        return False
    if any(low.endswith(sfx) for sfx in _NON_PERSONAL_TG_SUFFIXES):
        return False
    return True


def _iter_profile_link_entries(
    token_profile: Mapping[str, Any] | None,
    pair_info: Mapping[str, Any] | None,
) -> list[tuple[str, str, str]]:
    """Collect ``(kind_hint, label, url)`` tuples from token profile & pair info."""
    entries: list[tuple[str, str, str]] = []

    def _push(raw_item: Any, default_kind: str = "") -> None:
        if isinstance(raw_item, str):
            val = raw_item.strip()
            if val:
                entries.append((default_kind, "", val))
        elif isinstance(raw_item, Mapping):
            url = str(raw_item.get("url") or raw_item.get("href") or raw_item.get("link") or "").strip()
            if not url:
                return
            kind = str(raw_item.get("type") or default_kind).strip().lower()
            label = str(raw_item.get("label") or raw_item.get("name") or "").strip().lower()
            entries.append((kind, label, url))

    if isinstance(token_profile, Mapping):
        for item in token_profile.get("links") or ():
            _push(item)
        for item in token_profile.get("websites") or ():
            _push(item, default_kind="website")
        for item in token_profile.get("socials") or ():
            _push(item)

    if isinstance(pair_info, Mapping):
        info = pair_info.get("info")
        if isinstance(info, Mapping):
            for item in info.get("websites") or ():
                _push(item, default_kind="website")
            for item in info.get("socials") or ():
                _push(item)
        for item in pair_info.get("links") or ():
            _push(item)

    return entries


def extract_project_contacts(
    token_profile: Mapping[str, Any] | None,
    pair_info: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract website, X handle, and Telegram channel/group links from DEXScreener payloads.

    Enforces Sacred Rule isolation:
    - ``*bot`` handles are isolated into ``bot_handles`` and NEVER enter
      ``username``, ``tg_link``, ``tg_channel``, ``telegram_group``, or ``telegram_channel``.
    - Public Telegram channels and community group links NEVER enter ``username``;
      they populate ``tg_link``, ``tg_channel``, ``telegram_group``, and ``telegram_channel``
      so ``tg_group_admins`` can resolve real founders.
    - ``username`` is populated ONLY when an explicitly labeled personal founder/BD
      Telegram DM handle passes strict personal-handle validation.
    """
    profile = token_profile if isinstance(token_profile, Mapping) else {}
    pair = pair_info if isinstance(pair_info, Mapping) else {}

    website = ""
    x_handle = ""
    tg_link = ""
    tg_channel = ""
    tg_invite_link = ""
    bot_handles: list[str] = []
    seen_bots: set[str] = set()
    all_tg_group_handles: set[str] = set()
    explicit_personal_candidates: list[str] = []
    extra_links: list[str] = []
    seen_links: set[str] = set()

    def _add_link(url: str) -> None:
        cleaned = url.strip()
        if not cleaned:
            return
        key = cleaned.lower()
        if key not in seen_links:
            seen_links.add(key)
            extra_links.append(cleaned)

    def _record_bot(handle: str) -> None:
        h = handle.strip().lstrip("@")
        if h and h.lower() not in seen_bots:
            seen_bots.add(h.lower())
            bot_handles.append(h)

    def _process_url(kind_hint: str, label: str, raw_url: str) -> None:
        nonlocal website, x_handle, tg_link, tg_channel, tg_invite_link

        low = raw_url.lower()
        is_tg_url = (
            kind_hint in {"telegram", "tg"}
            or "t.me/" in low
            or "telegram.me/" in low
            or "telegram.dog/" in low
            or low.startswith("tg://resolve")
        )
        if is_tg_url:
            tg_kind, norm_link, bare_handle = _parse_telegram_url(raw_url)
            if tg_kind == "bot":
                _record_bot(bare_handle)
                return
            if tg_kind == "invite":
                if not tg_invite_link:
                    tg_invite_link = norm_link
                _add_link(norm_link)
                return
            if tg_kind == "public":
                # Explicit founder DM link only if explicitly tagged as personal founder DM
                is_explicit_dm_tag = kind_hint in {"founder_tg", "founder_dm", "personal_dm"} or any(
                    tok in label for tok in ("founder dm", "ceo dm", "personal dm", "founder tg", "bd dm")
                )
                if is_explicit_dm_tag:
                    explicit_personal_candidates.append(bare_handle)
                else:
                    all_tg_group_handles.add(bare_handle.lower())
                    if not tg_channel:
                        tg_channel = bare_handle
                        tg_link = norm_link
                    _add_link(norm_link)
            return

        is_x_url = kind_hint in {"twitter", "x"} or "x.com/" in low or "twitter.com/" in low
        if is_x_url:
            xh = _extract_x_handle_from_url(raw_url)
            if xh:
                if not x_handle:
                    x_handle = xh
                _add_link(f"https://x.com/{xh}")
            return

        cleaned_site = _clean_project_website(raw_url)
        if cleaned_site:
            if not website:
                website = cleaned_site
            _add_link(cleaned_site)

    for kind_hint, label, url in _iter_profile_link_entries(profile, pair):
        _process_url(kind_hint, label, url)

    # Also scan profile description for URLs, email, and explicitly labeled founder TG DMs.
    description = str(profile.get("description") or "").strip()
    if description:
        for url_match in _URL_IN_TEXT_RE.findall(description):
            _process_url("", "", url_match)
        for m in _EXPLICIT_FOUNDER_TG_RE.finditer(description):
            explicit_personal_candidates.append(m.group(1))

    # Fallback: if no public handle was found, use invite link as tg_link / telegram_group
    if not tg_link and tg_invite_link:
        tg_link = tg_invite_link

    # Build project-slug blocklist so brand handles are never treated as personal usernames.
    base_token = pair.get("baseToken") if isinstance(pair.get("baseToken"), Mapping) else {}
    blocked_handles: set[str] = set(all_tg_group_handles)
    if tg_channel:
        blocked_handles.add(tg_channel.lower())
    for raw_slug in (base_token.get("symbol"), base_token.get("name")):
        slug = re.sub(r"[^a-z0-9_]", "", str(raw_slug or "").lower())
        if slug:
            blocked_handles.add(slug)

    username = ""
    for cand_handle in explicit_personal_candidates:
        if _is_verified_personal_tg_handle(cand_handle, blocked_handles=frozenset(blocked_handles)):
            username = cand_handle.lstrip("@")
            break

    twitter_url = f"https://x.com/{x_handle}" if x_handle else ""
    telegram_group = tg_link
    telegram_channel = f"https://t.me/{tg_channel}" if tg_channel else tg_link

    email = ""
    if description:
        found_email = email_of_text(description)
        if found_email:
            email = found_email

    # Rebuild deterministic ordered links without any bot links.
    ordered_links: list[str] = []
    seen_out: set[str] = set()
    for link_cand in (website, telegram_group, twitter_url, *extra_links):
        val = str(link_cand or "").strip()
        if not val:
            continue
        tg_kind, _, _ = _parse_telegram_url(val)
        if tg_kind == "bot":
            continue
        lk = val.lower()
        if lk not in seen_out:
            seen_out.add(lk)
            ordered_links.append(val)

    return {
        "website": website,
        "x_handle": x_handle,
        "twitter_url": twitter_url,
        "tg_link": tg_link,
        "tg_channel": tg_channel,
        "telegram_group": telegram_group,
        "telegram_channel": telegram_channel,
        "username": username,
        "email": email,
        "bot_handles": bot_handles,
        "links": ordered_links,
    }


def is_rug_or_junk_token(
    token_profile: Mapping[str, Any] | None,
    pair_info: Mapping[str, Any] | None,
    contacts: Mapping[str, Any] | None = None,
    *,
    min_liquidity_usd: float = DEFAULT_MIN_LIQUIDITY_USD,
    min_volume_24h_usd: float = DEFAULT_MIN_VOLUME_24H_USD,
) -> tuple[bool, str]:
    """Evaluate rug-pull, dead-market, missing-contact, and meme-spam filters.

    Returns ``(True, reason)`` when a token must be rejected, or ``(False, "")``
    when it qualifies as a real Crypto/Web3/TON/DeFi project.
    """
    profile = token_profile if isinstance(token_profile, Mapping) else {}
    pair = pair_info if isinstance(pair_info, Mapping) else {}
    resolved_contacts = (
        contacts
        if isinstance(contacts, Mapping)
        else extract_project_contacts(profile, pair)
    )

    if not pair:
        return True, "missing_pair_data"

    liq_obj = pair.get("liquidity") if isinstance(pair.get("liquidity"), Mapping) else {}
    vol_obj = pair.get("volume") if isinstance(pair.get("volume"), Mapping) else {}
    liquidity_usd = _to_float(liq_obj.get("usd"), 0.0)
    volume_24h_usd = _to_float(vol_obj.get("h24"), 0.0)

    if liquidity_usd < float(min_liquidity_usd):
        return True, "low_liquidity"
    if volume_24h_usd < float(min_volume_24h_usd):
        return True, "low_volume_24h"

    # Reject severe 24h rug collapses and zero-sell honeypots when fields exist.
    price_change = pair.get("priceChange") if isinstance(pair.get("priceChange"), Mapping) else {}
    h24_change = _to_optional_float(price_change.get("h24"))
    if h24_change is not None and h24_change <= RUG_PRICE_COLLAPSE_H24_PCT:
        return True, "rug_price_collapse"

    txns = pair.get("txns") if isinstance(pair.get("txns"), Mapping) else {}
    txns_h24 = txns.get("h24") if isinstance(txns.get("h24"), Mapping) else {}
    buys_24h = int(_to_float(txns_h24.get("buys"), 0.0))
    sells_24h = int(_to_float(txns_h24.get("sells"), 0.0))
    if buys_24h >= 20 and sells_24h == 0:
        return True, "honeypot_zero_sells"

    has_website = bool(str(resolved_contacts.get("website") or "").strip())
    has_social = bool(
        str(resolved_contacts.get("x_handle") or "").strip()
        or str(resolved_contacts.get("tg_link") or "").strip()
        or str(resolved_contacts.get("username") or "").strip()
    )
    if not has_website and not has_social:
        return True, "missing_website_and_socials"
    if not has_website:
        return True, "missing_website"
    if not has_social:
        return True, "missing_socials"

    base_token = pair.get("baseToken") if isinstance(pair.get("baseToken"), Mapping) else {}
    token_name = str(base_token.get("name") or profile.get("name") or "").strip()
    token_symbol = str(base_token.get("symbol") or "").strip()
    description = str(profile.get("description") or "").strip()
    token_address = str(profile.get("tokenAddress") or base_token.get("address") or "").strip()
    dex_id = str(pair.get("dexId") or "").strip().lower()
    website = str(resolved_contacts.get("website") or "").strip()

    combined_text = " ".join(part for part in (token_name, token_symbol, description) if part)
    has_product_signal = bool(
        _PRODUCT_OR_TEAM_RE.search(combined_text)
        or _PRODUCT_OR_TEAM_RE.search(website.replace(".", " ").replace("-", " "))
    )

    if _HARD_MEME_RE.search(combined_text):
        return True, "meme_spam"

    if _SOFT_MEME_RE.search(combined_text) and not has_product_signal:
        return True, "meme_spam_no_product"

    if token_address.lower().endswith("pump") and not has_product_signal:
        return True, "pumpfun_meme_no_product"

    if dex_id in {"pumpfun", "pumpswap"} and not has_product_signal:
        return True, "pumpfun_dex_no_product"

    return False, ""


def _is_allowed_http_url(url: str) -> bool:
    parsed = urlparse(str(url or "").strip())
    return (parsed.scheme or "").lower() in ("http", "https") and bool(parsed.netloc)


def _http_get_json(
    url: str,
    *,
    http_get_fn: Callable[..., Any] | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
) -> tuple[int, Any]:
    """Fetch JSON safely, returning ``(status_code, parsed_json_or_None)``."""
    if not _is_allowed_http_url(url):
        logger.warning("dexscreener rejected non-HTTP(S) URL: %r", url)
        return 0, None
    try:
        if http_get_fn is not None:
            resp = _call_with_supported_kwargs(
                http_get_fn,
                url,
                timeout=float(timeout),
                headers={"Accept": "application/json", "User-Agent": "SoftUGC-DEXScreener/1.0"},
            )
        else:
            resp = requests.get(
                url,
                headers={"Accept": "application/json", "User-Agent": "SoftUGC-DEXScreener/1.0"},
                timeout=float(timeout),
            )
    except Exception as exc:
        logger.debug("dexscreener HTTP GET failed for %s: %s", url, exc)
        return 0, None

    if resp is None:
        return 0, None

    if isinstance(resp, (list, dict)):
        return 200, resp

    if isinstance(resp, str):
        try:
            return 200, json.loads(resp)
        except ValueError:
            return 0, None

    if isinstance(resp, tuple) and len(resp) >= 2:
        try:
            status = int(resp[0] or 0)
        except (TypeError, ValueError):
            return 0, None
        payload = resp[1]
        if isinstance(payload, (list, dict)):
            return status, payload
        if isinstance(payload, str):
            try:
                return status, json.loads(payload)
            except ValueError:
                return status, None
        return status, None

    status = int(getattr(resp, "status_code", 200) or 0)
    if status >= 400 or status == 0:
        return status, None
    json_method = getattr(resp, "json", None)
    if callable(json_method):
        try:
            return status, json_method()
        except Exception as exc:
            logger.debug("dexscreener JSON decode failed for %s: %s", url, exc)
            return status, None
    raw_text = str(getattr(resp, "text", "") or "")
    if raw_text:
        try:
            return status, json.loads(raw_text)
        except ValueError:
            return status, None
    return status, None


def _unwrap_list_payload(payload: Any, *candidate_keys: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, Mapping):
        for key in candidate_keys:
            val = payload.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
        if "tokenAddress" in payload or "chainId" in payload or "pairAddress" in payload:
            return [dict(payload)]
    return []


def _extract_boost_amount(profile: Mapping[str, Any], pair_info: Mapping[str, Any] | None = None) -> float:
    candidates: list[float] = [
        _to_float(profile.get("totalAmount"), 0.0),
        _to_float(profile.get("amount"), 0.0),
        _to_float(profile.get("boostAmount"), 0.0),
    ]
    if isinstance(pair_info, Mapping):
        boosts = pair_info.get("boosts")
        if isinstance(boosts, Mapping):
            candidates.append(_to_float(boosts.get("active"), 0.0))
    return max(candidates, default=0.0)


def _merge_boost_profiles(
    top_profiles: Sequence[Mapping[str, Any]],
    latest_profiles: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Merge & deduplicate top + latest DEXScreener boost profiles, ordered by boost spend."""
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    order_idx = 0

    for feed_name, feed_items in (("top", top_profiles), ("latest", latest_profiles)):
        for raw_item in feed_items:
            if not isinstance(raw_item, Mapping):
                continue
            chain_id = str(raw_item.get("chainId") or "").strip().lower()
            token_addr = str(raw_item.get("tokenAddress") or "").strip()
            if not chain_id or not token_addr:
                continue
            key = (chain_id, token_addr.lower())
            boost_amt = _extract_boost_amount(raw_item)
            existing = merged.get(key)
            if existing is None:
                item_copy = dict(raw_item)
                item_copy["chainId"] = chain_id
                item_copy["tokenAddress"] = token_addr
                item_copy["_boost_amount"] = boost_amt
                item_copy["_feed_sources"] = [feed_name]
                item_copy["_order"] = order_idx
                order_idx += 1
                merged[key] = item_copy
                continue

            if feed_name not in existing["_feed_sources"]:
                existing["_feed_sources"].append(feed_name)
            existing["_boost_amount"] = max(float(existing.get("_boost_amount") or 0.0), boost_amt)
            if len(str(raw_item.get("description") or "")) > len(str(existing.get("description") or "")):
                existing["description"] = raw_item.get("description")
            if not existing.get("url") and raw_item.get("url"):
                existing["url"] = raw_item.get("url")

            existing_links = list(existing.get("links") or [])
            seen_urls = {
                str(l.get("url") if isinstance(l, Mapping) else l).strip().lower()
                for l in existing_links
                if l
            }
            for link in raw_item.get("links") or ():
                url_str = str(link.get("url") if isinstance(link, Mapping) else link).strip().lower()
                if url_str and url_str not in seen_urls:
                    seen_urls.add(url_str)
                    existing_links.append(link)
            existing["links"] = existing_links

    profiles = list(merged.values())
    profiles.sort(key=lambda item: (-float(item.get("_boost_amount") or 0.0), int(item.get("_order") or 0)))
    return profiles


def _select_best_pairs_by_token(
    pairs: Sequence[Mapping[str, Any]],
    *,
    requested_chain_id: str,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Index DEXScreener pairs by ``(chain_id, token_address_lower)`` picking highest liquidity."""
    best: dict[tuple[str, str], tuple[tuple[float, float], dict[str, Any]]] = {}
    fallback_chain = requested_chain_id.strip().lower()

    for pair in pairs:
        if not isinstance(pair, Mapping):
            continue
        chain_id = str(pair.get("chainId") or fallback_chain).strip().lower()
        base_tok = pair.get("baseToken") if isinstance(pair.get("baseToken"), Mapping) else {}
        addr = str(base_tok.get("address") or "").strip().lower()
        if not chain_id or not addr:
            continue
        liq = _to_float((pair.get("liquidity") or {}).get("usd") if isinstance(pair.get("liquidity"), Mapping) else 0.0)
        vol = _to_float((pair.get("volume") or {}).get("h24") if isinstance(pair.get("volume"), Mapping) else 0.0)
        score = (liq, vol)
        key = (chain_id, addr)
        prev = best.get(key)
        if prev is None or score > prev[0]:
            best[key] = (score, dict(pair))

    return {k: v[1] for k, v in best.items()}


def _load_seen(seen_path: Path) -> dict[str, str]:
    if not seen_path.is_file():
        return {}
    try:
        raw = json.loads(seen_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}

    today = date.today()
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
    ) as tmp_fh:
        tmp_name = tmp_fh.name
        tmp_fh.write(text)
    os.replace(tmp_name, path)


def _save_seen(seen_path: Path, seen_map: Mapping[str, str]) -> None:
    payload = {
        "seen": dict(sorted(seen_map.items())),
        "updated_at": date.today().isoformat(),
    }
    _atomic_write_text(seen_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _token_dedup_key(chain_id: str, token_address: str) -> str:
    return f"dex:{chain_id.strip().lower()}:{token_address.strip().lower()}"


def _candidate_dedup_keys(
    chain_id: str,
    token_address: str,
    contacts: Mapping[str, Any],
) -> list[str]:
    keys: list[str] = [_token_dedup_key(chain_id, token_address)]
    site = str(contacts.get("website") or "").strip()
    if site:
        try:
            host = (urlparse(site).hostname or "").lower().removeprefix("www.")
            if host:
                keys.append(f"site:{host}")
        except ValueError:
            logger.debug("Invalid website URL while deriving dedup key: %s", site)
    x_handle = str(contacts.get("x_handle") or "").strip().lower()
    if x_handle:
        keys.append(f"x:{x_handle}")
    tg_channel = str(contacts.get("tg_channel") or "").strip().lower()
    if tg_channel:
        keys.append(f"tg:{tg_channel}")
    return list(dict.fromkeys(keys))


def _build_lead_row(
    token_profile: Mapping[str, Any],
    pair_info: Mapping[str, Any],
    contacts: Mapping[str, Any],
) -> dict[str, Any]:
    """Build canonical ``crmtg`` JSONL lead row matching ``leadgen/tma_apps.py`` schema."""
    chain_id = str(pair_info.get("chainId") or token_profile.get("chainId") or "").strip().lower()
    base_token = pair_info.get("baseToken") if isinstance(pair_info.get("baseToken"), Mapping) else {}
    token_address = str(token_profile.get("tokenAddress") or base_token.get("address") or "").strip()
    token_symbol = str(base_token.get("symbol") or "").strip()
    raw_name = str(base_token.get("name") or token_profile.get("name") or "").strip()

    website = str(contacts.get("website") or "").strip()
    company_domain = ""
    if website:
        try:
            company_domain = (urlparse(website).hostname or "").lower().removeprefix("www.")
        except ValueError:
            company_domain = ""

    company = raw_name or (company_domain.split(".")[0].capitalize() if company_domain else token_symbol or token_address[:10])
    description = str(token_profile.get("description") or "").strip()
    bio = description[:500]
    what_they_do = (
        description
        if description
        else f"{company} ({token_symbol}) active DEXScreener boosted project on {chain_id}"
    )

    x_handle = str(contacts.get("x_handle") or "").strip()
    twitter_url = str(contacts.get("twitter_url") or (f"https://x.com/{x_handle}" if x_handle else "")).strip()
    tg_link = str(contacts.get("tg_link") or "").strip()
    tg_channel = str(contacts.get("tg_channel") or "").strip()
    telegram_group = str(contacts.get("telegram_group") or tg_link).strip()
    telegram_channel = str(contacts.get("telegram_channel") or (f"https://t.me/{tg_channel}" if tg_channel else tg_link)).strip()

    # Defense-in-depth Sacred Rule guard on username fields
    raw_username = str(contacts.get("username") or "").strip().lstrip("@")
    blocked_slugs = {tg_channel.lower()} if tg_channel else set()
    final_username = (
        raw_username
        if raw_username and _is_verified_personal_tg_handle(raw_username, blocked_handles=frozenset(blocked_slugs))
        else ""
    )

    liq_obj = pair_info.get("liquidity") if isinstance(pair_info.get("liquidity"), Mapping) else {}
    vol_obj = pair_info.get("volume") if isinstance(pair_info.get("volume"), Mapping) else {}
    price_change = pair_info.get("priceChange") if isinstance(pair_info.get("priceChange"), Mapping) else {}

    liquidity_usd = round(_to_float(liq_obj.get("usd"), 0.0), 2)
    volume_24h_usd = round(_to_float(vol_obj.get("h24"), 0.0), 2)
    boost_amount = round(_extract_boost_amount(token_profile, pair_info), 2)

    dexscreener_url = str(
        pair_info.get("url")
        or token_profile.get("url")
        or f"https://dexscreener.com/{chain_id}/{token_address}"
    ).strip()

    dedup_seed = f"dexscreener:{chain_id}:{token_address.lower()}"
    dedup_id = (
        int.from_bytes(hashlib.blake2b(dedup_seed.encode("utf-8"), digest_size=4).digest(), "big")
        & 0x7FFFFFFF
    ) or 1

    contact_channels: list[str] = []
    if final_username:
        contact_channels.append("telegram")
    if telegram_group:
        contact_channels.append("telegram_group")
    if website:
        contact_channels.append("site")
    if twitter_url:
        contact_channels.append("x")
    email = str(contacts.get("email") or "").strip()
    if email:
        contact_channels.append("email")

    extra: dict[str, Any] = {
        "boost_amount": boost_amount,
        "chain_id": chain_id,
        "liquidity_usd": liquidity_usd,
        "volume_24h_usd": volume_24h_usd,
        "token_address": token_address,
        "token_symbol": token_symbol,
        "pair_address": str(pair_info.get("pairAddress") or "").strip(),
        "dex_id": str(pair_info.get("dexId") or "").strip(),
        "fdv_usd": _to_optional_float(pair_info.get("fdv")),
        "market_cap_usd": _to_optional_float(pair_info.get("marketCap")),
        "price_change_h24": _to_optional_float(price_change.get("h24")),
        "dexscreener_url": dexscreener_url,
    }
    bot_handles = list(contacts.get("bot_handles") or [])
    if bot_handles:
        extra["bot_handles"] = bot_handles

    row: dict[str, Any] = {
        "dedup_id": dedup_id,
        "lead_source": "dexscreener_boosts",
        "source": "dexscreener_boosts",
        "segment": "whale",
        "category": "Crypto / Web3",
        "username": final_username,
        "telegram_username": final_username,
        "tg_username": final_username,
        "provider": "telegram" if final_username else "",
        "name": company,
        "company": company,
        "project": company,
        "bio": bio,
        "description": description,
        "what_they_do": what_they_do,
        "website": website,
        "project_url": website,
        "site": website,
        "company_domain": company_domain,
        "x_handle": x_handle,
        "twitter_url": twitter_url,
        "tg_link": tg_link,
        "tg_channel": tg_channel,
        "telegram_group": telegram_group,
        "telegram_channel": telegram_channel,
        "links": list(contacts.get("links") or []),
        "contact_channels": contact_channels,
        "source_url": dexscreener_url,
        "extra": extra,
    }
    if email:
        row["work_email"] = email
    return row


def collect_dexscreener_leads(
    output_path: Path | str,
    seen_path: Path | str,
    *,
    limit: int = 40,
    min_liquidity_usd: float = DEFAULT_MIN_LIQUIDITY_USD,
    min_volume_24h_usd: float = DEFAULT_MIN_VOLUME_24H_USD,
    http_get_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Collect, filter, deduplicate, and atomically persist DEXScreener boosted whale leads.

    Uses 100% `$0` DEXScreener public API endpoints (`top` + `latest` boosts,
    batched `/tokens/v1/{chainId}/{tokenAddresses}` lookups up to 30/call).
    """
    out_file = Path(output_path)
    seen_file = Path(seen_path)
    bounded_limit = max(0, int(limit))
    seen_map = _load_seen(seen_file)
    today_iso = date.today().isoformat()
    use_rate_limit = http_get_fn is None
    last_request_ts = 0.0

    def _fetch(url: str) -> tuple[int, Any]:
        nonlocal last_request_ts
        if use_rate_limit and last_request_ts > 0.0:
            elapsed = time.monotonic() - last_request_ts
            if elapsed < DEFAULT_RATE_LIMIT_INTERVAL_SEC:
                time.sleep(DEFAULT_RATE_LIMIT_INTERVAL_SEC - elapsed)
        status, payload = _http_get_json(url, http_get_fn=http_get_fn)
        if use_rate_limit:
            last_request_ts = time.monotonic()
        return status, payload

    if bounded_limit == 0:
        _atomic_write_text(out_file, "")
        _save_seen(seen_file, seen_map)
        return {
            "collected": 0,
            "skipped_rug": 0,
            "skipped_seen": 0,
            "output_path": str(out_file),
        }

    top_status, top_payload = _fetch(DEXSCREENER_BOOSTS_TOP_URL)
    latest_status, latest_payload = _fetch(DEXSCREENER_BOOSTS_LATEST_URL)

    top_profiles = _unwrap_list_payload(top_payload, "tokens", "items", "data") if top_status == 200 else []
    latest_profiles = _unwrap_list_payload(latest_payload, "tokens", "items", "data") if latest_status == 200 else []
    candidates = _merge_boost_profiles(top_profiles, latest_profiles)

    skipped_seen = 0
    skipped_rug = 0
    unseen_candidates: list[dict[str, Any]] = []
    for cand in candidates:
        chain_id = str(cand.get("chainId") or "").strip().lower()
        token_addr = str(cand.get("tokenAddress") or "").strip()
        if not chain_id or not token_addr:
            continue
        t_key = _token_dedup_key(chain_id, token_addr)
        if t_key in seen_map:
            skipped_seen += 1
            continue
        unseen_candidates.append(cand)

    # Group unseen tokens by chainId for batched /tokens/v1/{chainId}/{addrs} enrichment.
    by_chain: dict[str, list[str]] = {}
    for cand in unseen_candidates:
        cid = str(cand["chainId"])
        addr = str(cand["tokenAddress"])
        chain_addrs = by_chain.setdefault(cid, [])
        if addr not in chain_addrs:
            chain_addrs.append(addr)

    pair_index: dict[tuple[str, str], dict[str, Any]] = {}
    for cid, addrs in by_chain.items():
        for start in range(0, len(addrs), MAX_TOKENS_PER_BATCH):
            batch = addrs[start : start + MAX_TOKENS_PER_BATCH]
            url = DEXSCREENER_TOKENS_URL_TEMPLATE.format(
                chain_id=quote(cid, safe=""),
                token_addresses=",".join(quote(addr, safe="") for addr in batch),
            )
            status, payload = _fetch(url)
            if status != 200 or payload is None:
                continue
            pairs = _unwrap_list_payload(payload, "pairs", "data", "items")
            best_for_batch = _select_best_pairs_by_token(pairs, requested_chain_id=cid)
            pair_index.update(best_for_batch)

    emitted: list[dict[str, Any]] = []
    batch_seen_keys: set[str] = set()

    for cand in unseen_candidates:
        if len(emitted) >= bounded_limit:
            break

        chain_id = str(cand["chainId"]).strip().lower()
        token_addr = str(cand["tokenAddress"]).strip()
        pair_info = pair_index.get((chain_id, token_addr.lower()))
        contacts = extract_project_contacts(cand, pair_info)

        rejected, _reason = is_rug_or_junk_token(
            cand,
            pair_info,
            contacts,
            min_liquidity_usd=min_liquidity_usd,
            min_volume_24h_usd=min_volume_24h_usd,
        )
        if rejected:
            skipped_rug += 1
            continue

        dkeys = _candidate_dedup_keys(chain_id, token_addr, contacts)
        if any(k in seen_map or k in batch_seen_keys for k in dkeys):
            skipped_seen += 1
            continue

        row = _build_lead_row(cand, pair_info or {}, contacts)

        # Final Sacred Rule guard: never allow bot/non-personal handle in username fields.
        for u_field in ("username", "telegram_username", "tg_username"):
            val = str(row.get(u_field) or "").strip()
            if val and (
                is_bot_handle(val)
                or not _is_verified_personal_tg_handle(
                    val,
                    blocked_handles=frozenset({str(row.get("tg_channel") or "").lower()}),
                )
            ):
                row[u_field] = ""

        batch_seen_keys.update(dkeys)
        for k in dkeys:
            seen_map[k] = today_iso
        if row.get("username"):
            u_key = f"tg:{str(row['username']).lower()}"
            batch_seen_keys.add(u_key)
            seen_map[u_key] = today_iso

        emitted.append(row)

    jsonl_payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in emitted)
    if jsonl_payload:
        jsonl_payload += "\n"
    _atomic_write_text(out_file, jsonl_payload)
    _save_seen(seen_file, seen_map)

    return {
        "collected": len(emitted),
        "skipped_rug": skipped_rug,
        "skipped_seen": skipped_seen,
        "output_path": str(out_file),
    }


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for $0 DEXScreener boosts & paid-ads discovery."""
    state_dir = _default_state_dir()
    parser = argparse.ArgumentParser(
        description="Discover Crypto/Web3/TON/DeFi whale leads spending on DEXScreener Boosts.",
    )
    parser.add_argument(
        "--output",
        default=str(state_dir / "dexscreener_leads.jsonl"),
        help="Destination JSONL path for discovered DEXScreener leads.",
    )
    parser.add_argument(
        "--seen",
        default=str(state_dir / "dexscreener_seen.json"),
        help="Path to atomic seen-state JSON file (default: dexscreener_seen.json).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=40,
        help="Maximum number of qualified leads to emit per run.",
    )
    parser.add_argument(
        "--min-liquidity",
        type=float,
        default=DEFAULT_MIN_LIQUIDITY_USD,
        help="Minimum pool liquidity in USD (default: 25000).",
    )
    parser.add_argument(
        "--min-volume",
        type=float,
        default=DEFAULT_MIN_VOLUME_24H_USD,
        help="Minimum 24h volume in USD (default: 15000).",
    )
    args = parser.parse_args(argv)

    summary = collect_dexscreener_leads(
        output_path=Path(args.output),
        seen_path=Path(args.seen),
        limit=max(0, int(args.limit)),
        min_liquidity_usd=float(args.min_liquidity),
        min_volume_24h_usd=float(args.min_volume),
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
