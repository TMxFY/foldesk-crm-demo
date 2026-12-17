#!/usr/bin/env python3
"""$0 B2C News & Launch Founder Radar (`b2c_news_founders.py`).

Polls free RSS feeds and public TG startup/app news channels, extracts B2C
consumer founders/products via Relay Fast LLM, and resolves strictly verified
active (<= 7d) Telegram accounts without matching random namesakes.
"""
from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from html import unescape
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

import requests

try:
    from telethon import TelegramClient
    from telethon.errors import FloodWaitError
    from telethon.tl.functions.contacts import SearchRequest
    from telethon.tl.functions.users import GetFullUserRequest
    from telethon.tl.types import User
except ImportError:  # pragma: no cover - optional in pure unit tests
    TelegramClient = None  # type: ignore
    FloodWaitError = Exception  # type: ignore
    SearchRequest = None  # type: ignore
    GetFullUserRequest = None  # type: ignore
    User = object  # type: ignore

try:
    from relay_route import (
        chain,
        completions_url,
        endpoint as relay_endpoint,
        extract_gateway_error,
        is_billing_or_quota_error,
        is_kie_configured,
        note_failure,
        resolve_model,
    )
except ImportError:
    try:
        from leadgen.relay_route import (
            chain,
            completions_url,
            endpoint as relay_endpoint,
            extract_gateway_error,
            is_billing_or_quota_error,
            is_kie_configured,
            note_failure,
            resolve_model,
        )
    except ImportError:
        from scripts.relay_route import (
            chain,
            completions_url,
            endpoint as relay_endpoint,
            extract_gateway_error,
            is_billing_or_quota_error,
            is_kie_configured,
            note_failure,
            resolve_model,
        )

try:
    from tg_scrape_posters import extract_user_last_seen, is_user_active_within_days
except ImportError:
    try:
        from leadgen.tg_scrape_posters import extract_user_last_seen, is_user_active_within_days
    except ImportError:
        def extract_user_last_seen(user: Any) -> dict[str, Any]:
            return {"last_seen_bucket": "unknown", "was_online_ts": None}

        def is_user_active_within_days(status_info: Mapping[str, Any] | None, max_days: int = 7) -> bool:
            return True

DEFAULT_RSS_FEEDS: tuple[str, ...] = (
    "https://techcrunch.com/category/apps/feed/",
    "https://techcrunch.com/category/startups/feed/",
    "https://www.producthunt.com/feed",
    "https://sifted.eu/feed",
    "https://www.eu-startups.com/feed/",
)

DEFAULT_TG_NEWS_CHANNELS: tuple[str, ...] = (
    "startupoftheday",
    "productradar_ru",
    "apple_developer_news",
    "themobile",
    "startup_news_tg",
)

TIMEOUT = 10.0
UA = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}

_CYR_TO_LAT: dict[str, str] = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    "і": "i", "ї": "yi", "є": "ye", "ґ": "g",
}

_GENERIC_PROJECT_TOKENS = frozenset(
    {
        "app", "apps", "ai", "tech", "labs", "lab", "group", "studio", "team",
        "official", "news", "media", "channel", "hq", "inc", "llc", "io", "com",
        "project", "platform", "startup", "club", "hub",
    }
)

_ROLE_SIGNAL_RE = re.compile(
    r"\b(?:founder|co-?founder|ceo|cmo|owner|creator|building|основатель|сооснователь|фаундер)\b",
    re.IGNORECASE,
)
_TME_LINK_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})\b",
    re.IGNORECASE,
)
_AT_HANDLE_RE = re.compile(r"(?:^|[\s(,;|\[])@([A-Za-z][A-Za-z0-9_]{3,31})\b(?!\.)")
_SKIP_HANDLE_WORDS = frozenset(
    {"joinchat", "addstickers", "share", "proxy", "socks", "telegram", "support", "channel"}
)

NEWS_EXTRACT_PROMPT = """You extract B2C / prosumer founder & product launches from startup/app news items for SoftUGC.

KEEP (is_b2c: true) ONLY if the launched/funded company is a consumer or prosumer B2C product that can grow with short-form viral video (TikTok / Reels / Shorts):
- Consumer mobile apps (iOS/Android), consumer AI apps/bots, fitness/health/wellness/beauty/D2C e-commerce brands, edtech/language/study apps, B2C fintech/wallets/prop-trading platforms.
SKIP (is_b2c: false): pure B2B enterprise SaaS, developer infrastructure/APIs/SDKs, agencies/consultancies, robotics/industrial hardware, biotech/deep-tech labs without a consumer app/brand.

For EACH input item in the EXACT SAME ORDER return:
{
  "is_b2c": bool,
  "project": "clean brand/product name",
  "project_url": "https://... if mentioned or empty string",
  "category": "SaaS / AI app | E-com / D2C | Платёжки / финтех | Проп трейдинг | Медиа / контент | Сервис / агентство",
  "founder_names": ["Full Name", ...],
  "tg_handles_in_text": ["@handle", ...],
  "news_hook": "short factual hook <= 90 chars",
  "why_b2c": "short reason <= 70 chars"
}
Respond with STRICT JSON array only (no markdown, same length as input)."""


def transliterate_cyr_to_lat(text: str) -> str:
    """Transliterate Cyrillic characters into normalized lowercase ASCII tokens."""
    out_chars: list[str] = []
    for ch in str(text or "").lower():
        if ch in _CYR_TO_LAT:
            out_chars.append(_CYR_TO_LAT[ch])
        elif ch.isascii() and (ch.isalnum() or ch.isspace()):
            out_chars.append(ch)
        else:
            out_chars.append(" ")
    cleaned = "".join(out_chars)
    return " ".join(cleaned.split())


def _norm_person_token(tok: str) -> str:
    t = transliterate_cyr_to_lat(tok).replace(" ", "")
    t = re.sub(r"(?:iy|yi|ii|yy|y|i)$", "i", t)
    t = t.replace("ks", "x").replace("ye", "e")
    return t


def _single_token_matches(a: str, b: str) -> bool:
    na = _norm_person_token(a)
    nb = _norm_person_token(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if min(len(na), len(nb)) >= 4 and (na.startswith(nb) or nb.startswith(na)):
        return True
    return False


def _root_domain(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"https://{raw}"
    host = (urlparse(raw).hostname or "").lower().removeprefix("www.")
    return host


def matches_founder_identity(
    founder_name: str,
    project_name: str,
    project_url: str,
    user_first_name: str,
    user_last_name: str,
    user_bio: str,
    username: str = "",
) -> bool:
    """Strictly verify both full name match AND project/domain/founder-role evidence."""
    f_tokens = [t for t in transliterate_cyr_to_lat(founder_name).split() if len(t) >= 2]
    if len(f_tokens) < 2:
        return False
    u_full = f"{user_first_name or ''} {user_last_name or ''}".strip()
    u_tokens = [t for t in transliterate_cyr_to_lat(u_full).split() if len(t) >= 2]
    if len(u_tokens) < 2:
        return False

    first_ok = any(_single_token_matches(f_tokens[0], ut) for ut in u_tokens)
    last_ok = any(_single_token_matches(f_tokens[-1], ut) for ut in u_tokens)
    if not (first_ok and last_ok):
        return False

    evidence_blob = " ".join(x for x in (user_bio or "", username or "") if x).lower()
    if not evidence_blob.strip():
        return False

    dom = _root_domain(project_url)
    if dom:
        dom_label = dom.split(".")[0]
        if dom in evidence_blob or (len(dom_label) >= 4 and dom_label in evidence_blob):
            return True

    proj_tokens = [
        t
        for t in transliterate_cyr_to_lat(project_name).split()
        if len(t) >= 4 and t not in _GENERIC_PROJECT_TOKENS
    ]
    if any(pt in evidence_blob for pt in proj_tokens):
        return True

    if _ROLE_SIGNAL_RE.search(evidence_blob):
        return True

    return False


def _strip_html(raw: str) -> str:
    txt = re.sub(r"<[^>]+>", " ", str(raw or ""))
    return " ".join(unescape(txt).split()).strip()


def parse_rss_or_atom_xml(xml_text: str, *, feed_url: str = "") -> list[dict[str, str]]:
    """Parse RSS 2.0 or Atom XML text into normalized article dicts."""
    if not str(xml_text or "").strip():
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    items: list[dict[str, str]] = []
    rss_items = root.findall(".//item")
    if rss_items:
        for el in rss_items:
            title = _strip_html(el.findtext("title") or "")
            link = (el.findtext("link") or "").strip()
            desc = _strip_html(
                el.findtext("description")
                or el.findtext("{http://purl.org/rss/1.0/modules/content/}encoded")
                or ""
            )
            pub = (el.findtext("pubDate") or el.findtext("{http://purl.org/dc/elements/1.1/}date") or "").strip()
            if title and link:
                items.append(
                    {
                        "title": title[:220],
                        "url": link,
                        "summary": desc[:600],
                        "published": pub,
                        "feed_url": feed_url,
                        "origin": "rss",
                    }
                )
        return items

    atom_ns = "{http://www.w3.org/2005/Atom}"
    for entry in root.findall(f".//{atom_ns}entry") or root.findall(".//entry"):
        title = _strip_html(entry.findtext(f"{atom_ns}title") or entry.findtext("title") or "")
        link = ""
        for link_el in entry.findall(f"{atom_ns}link") + entry.findall("link"):
            rel = (link_el.attrib.get("rel") or "alternate").lower()
            href = (link_el.attrib.get("href") or "").strip()
            if href and rel in ("alternate", ""):
                link = href
                break
            if href and not link:
                link = href
        summary = _strip_html(
            entry.findtext(f"{atom_ns}summary")
            or entry.findtext(f"{atom_ns}content")
            or entry.findtext("summary")
            or entry.findtext("content")
            or ""
        )
        pub = (entry.findtext(f"{atom_ns}updated") or entry.findtext(f"{atom_ns}published") or "").strip()
        if title and link:
            items.append(
                {
                    "title": title[:220],
                    "url": link,
                    "summary": summary[:600],
                    "published": pub,
                    "feed_url": feed_url,
                    "origin": "rss",
                }
            )
    return items


def fetch_rss_news_items(
    feeds: Sequence[str] = DEFAULT_RSS_FEEDS,
    *,
    seen_urls: set[str] | None = None,
    max_items: int = 30,
    timeout: float = TIMEOUT,
    http_get=None,
) -> list[dict[str, str]]:
    """Fetch unseen RSS/Atom articles across configured feeds without paid APIs."""
    getter = http_get or requests.get
    seen = set(seen_urls or ())
    collected: list[dict[str, str]] = []
    cap = max(1, int(max_items))

    for feed_url in feeds or ():
        if len(collected) >= cap:
            break
        try:
            resp = getter(feed_url, headers=UA, timeout=float(timeout))
            if getattr(resp, "status_code", 0) != 200:
                continue
            parsed = parse_rss_or_atom_xml(getattr(resp, "text", "") or "", feed_url=feed_url)
        except Exception as exc:
            print(f"[b2c_news_founders] feed skipped ({feed_url}): {exc}", file=sys.stderr)
            continue

        for item in parsed:
            u = item.get("url") or ""
            if not u or u in seen:
                continue
            seen.add(u)
            collected.append(item)
            if len(collected) >= cap:
                break
    return collected


def _call_news_llm(batch: list[Mapping[str, Any]], model: str) -> list[dict[str, Any]]:
    api_key, eff_base = relay_endpoint()
    if not api_key and not is_kie_configured():
        api_key = (os.getenv("RELAYFAST_API_KEY") or os.getenv("LLM_API_KEY") or "").strip()
        if not eff_base:
            eff_base = (os.getenv("LLM_BASE_URL") or "https://relay.fast/v1").rstrip("/")
    req_model = resolve_model(model, eff_base) if is_kie_configured() else model
    if not api_key:
        raise RuntimeError("LLM API key not configured for b2c_news_founders")
    slim = [
        {
            "n": idx,
            "title": str(item.get("title") or "")[:200],
            "url": str(item.get("url") or "")[:220],
            "summary": str(item.get("summary") or "")[:500],
        }
        for idx, item in enumerate(batch)
    ]
    resp = requests.post(
        completions_url(req_model, eff_base),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "SoftUGC-NewsRadar/1.0",
        },
        json={
            "model": req_model,
            "messages": [
                {"role": "system", "content": NEWS_EXTRACT_PROMPT},
                {"role": "user", "content": json.dumps(slim, ensure_ascii=False)},
            ],
            "temperature": 0,
        },
        timeout=(5.0, 35.0),
    )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict):
        gw_err = extract_gateway_error(data)
        if gw_err is not None:
            syn = requests.Response()
            syn.status_code = gw_err[0]
            syn._content = json.dumps(data).encode("utf-8")
            raise requests.HTTPError(f"{gw_err[0]}: {gw_err[1][:180]}", response=syn)
    choices = (data or {}).get("choices") or []
    msg = choices[0].get("message") if choices else None
    raw_c = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(raw_c, str) or not raw_c.strip():
        raise ValueError("empty news extractor LLM response")
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_c.strip(), flags=re.MULTILINE).strip()
    m = re.search(r"\[.*\]", cleaned, flags=re.DOTALL)
    if not m:
        raise ValueError(f"no JSON array in news extractor response: {cleaned[:180]}")
    parsed = json.loads(m.group(0))
    if not isinstance(parsed, list):
        raise ValueError("news extractor response is not a list")
    return parsed


def extract_b2c_founders_from_news(
    items: Sequence[Mapping[str, Any]],
    *,
    llm_caller: Callable[[list[Mapping[str, Any]]], list[Mapping[str, Any]]] | None = None,
    batch_size: int = 15,
) -> list[dict[str, Any]]:
    """Use LLM to filter articles down to B2C launches & founder names / TG handles."""
    if not items:
        return []

    def _default_caller(chunk: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
        last_exc: Exception | None = None
        for mdl in chain():
            try:
                res = _call_news_llm(chunk, str(mdl))
                if len(res) != len(chunk):
                    raise ValueError(f"news LLM count mismatch: {len(res)} != {len(chunk)}")
                return res
            except Exception as exc:
                last_exc = exc
                note_failure(str(mdl), exc)
                if is_billing_or_quota_error(exc):
                    break
        if last_exc is not None:
            raise last_exc
        return []

    caller = llm_caller or _default_caller
    out: list[dict[str, Any]] = []
    bsize = max(1, int(batch_size))
    for start in range(0, len(items), bsize):
        chunk = list(items[start : start + bsize])
        try:
            extracted = caller(chunk)
        except Exception as exc:
            print(f"[b2c_news_founders] LLM extract failed cleanly: {exc}", file=sys.stderr)
            continue
        if not isinstance(extracted, list) or len(extracted) != len(chunk):
            continue
        for src_item, ext in zip(chunk, extracted):
            if not isinstance(ext, Mapping) or not ext.get("is_b2c"):
                continue
            handles: list[str] = []
            for raw_h in ext.get("tg_handles_in_text") or []:
                h = str(raw_h or "").strip().lstrip("@")
                if h and h.lower() not in _SKIP_HANDLE_WORDS and not h.lower().endswith("bot"):
                    handles.append(h)
            blob_txt = f"{src_item.get('title', '')}\n{src_item.get('summary', '')}"
            for m in _TME_LINK_RE.finditer(blob_txt):
                h = m.group(1).strip()
                if h and h.lower() not in _SKIP_HANDLE_WORDS and not h.lower().endswith("bot") and h not in handles:
                    handles.append(h)
            for m in _AT_HANDLE_RE.finditer(blob_txt):
                h = m.group(1).strip()
                if h and h.lower() not in _SKIP_HANDLE_WORDS and not h.lower().endswith("bot") and h not in handles:
                    handles.append(h)
            names = [str(n).strip() for n in (ext.get("founder_names") or []) if str(n or "").strip()]
            out.append(
                {
                    "is_b2c": True,
                    "project": str(ext.get("project") or "").strip(),
                    "project_url": str(ext.get("project_url") or "").strip(),
                    "category": str(ext.get("category") or "SaaS / AI app").strip(),
                    "founder_names": names,
                    "tg_handles_in_text": handles,
                    "news_hook": str(ext.get("news_hook") or src_item.get("title") or "").strip(),
                    "why_b2c": str(ext.get("why_b2c") or "").strip(),
                    "news_url": str(src_item.get("url") or "").strip(),
                    "news_title": str(src_item.get("title") or "").strip(),
                    "news_summary": str(src_item.get("summary") or "").strip(),
                }
            )
    return out


def find_tme_handles_on_site(
    project_url: str,
    *,
    timeout: float = 6.0,
    http_get=None,
) -> list[str]:
    """Extract personal-looking `t.me/<handle>` links from a project homepage (best effort)."""
    url = str(project_url or "").strip()
    if not url.startswith(("http://", "https://")):
        return []
    getter = http_get or requests.get
    try:
        resp = getter(url, headers=UA, timeout=float(timeout))
        if getattr(resp, "status_code", 0) != 200:
            return []
        body = str(getattr(resp, "text", "") or "")
    except Exception:
        return []
    handles: list[str] = []
    seen: set[str] = set()
    for m in _TME_LINK_RE.finditer(body):
        h = m.group(1).strip()
        low = h.lower()
        if low in _SKIP_HANDLE_WORDS or low.endswith("bot") or low in seen:
            continue
        seen.add(low)
        handles.append(h)
    return handles[:6]


def _extract_handles_from_text(text: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for rx in (_TME_LINK_RE, _AT_HANDLE_RE):
        for m in rx.finditer(text or ""):
            h = m.group(1).strip()
            low = h.lower()
            if low in _SKIP_HANDLE_WORDS or low.endswith("bot") or low in seen:
                continue
            seen.add(low)
            out.append(h)
    return out


async def _fetch_tg_news_channel_items(
    client,
    channels: Sequence[str],
    *,
    seen_urls: set[str],
    hours_back: int = 48,
    max_per_channel: int = 12,
) -> list[dict[str, str]]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours_back)))
    items: list[dict[str, str]] = []
    for ch in channels or ():
        clean_ch = str(ch or "").strip().lstrip("@")
        if not clean_ch:
            continue
        try:
            entity = await client.get_entity(clean_ch)
            msgs = await client.get_messages(entity, limit=int(max_per_channel))
        except FloodWaitError as fw:
            print(f"[b2c_news_founders] TG channel FloodWait {fw.seconds}s on {clean_ch}; stopping TG feed read", file=sys.stderr)
            break
        except Exception as exc:
            print(f"[b2c_news_founders] TG channel skip ({clean_ch}): {exc}", file=sys.stderr)
            continue
        for m in msgs or []:
            txt = (getattr(m, "message", None) or "").strip()
            if len(txt) < 40:
                continue
            mdt = getattr(m, "date", None)
            if isinstance(mdt, datetime):
                mdt_utc = mdt if mdt.tzinfo is not None else mdt.replace(tzinfo=timezone.utc)
                if mdt_utc < cutoff:
                    continue
            mid = getattr(m, "id", 0) or 0
            post_url = f"https://t.me/{clean_ch}/{mid}" if mid else f"https://t.me/{clean_ch}"
            if post_url in seen_urls:
                continue
            seen_urls.add(post_url)
            first_line = txt.splitlines()[0].strip()[:200]
            items.append(
                {
                    "title": first_line,
                    "url": post_url,
                    "summary": txt[:700],
                    "published": mdt.isoformat() if isinstance(mdt, datetime) else "",
                    "feed_url": f"tg://{clean_ch}",
                    "origin": "tg_news",
                }
            )
    return items


async def _verify_human_handle(
    client,
    handle: str,
    *,
    max_last_seen_days: int = 7,
) -> dict[str, Any] | None:
    clean = str(handle or "").strip().lstrip("@")
    if not clean or clean.lower().endswith("bot") or clean.lower() in _SKIP_HANDLE_WORDS:
        return None
    try:
        ent = await client.get_entity(clean)
    except FloodWaitError:
        raise
    except Exception:
        return None
    if getattr(ent, "bot", False) or getattr(ent, "deleted", False):
        return None
    if getattr(ent, "broadcast", False) or getattr(ent, "megagroup", False) or getattr(ent, "title", None):
        return None
    if TelegramClient is not None and not isinstance(ent, User) and not hasattr(ent, "first_name"):
        return None
    uname = str(getattr(ent, "username", "") or clean).strip().lstrip("@")
    if not uname or uname.lower().endswith("bot"):
        return None
    eff = extract_user_last_seen(ent)
    if max_last_seen_days > 0 and not is_user_active_within_days(eff, max_last_seen_days):
        return None

    bio = ""
    try:
        full = await client(GetFullUserRequest(ent))
        bio = str(getattr(getattr(full, "full_user", None), "about", "") or "").strip()
    except FloodWaitError:
        raise
    except Exception:
        bio = str(getattr(ent, "about", "") or "").strip()

    first = str(getattr(ent, "first_name", "") or "").strip()
    last = str(getattr(ent, "last_name", "") or "").strip()
    full_name = f"{first} {last}".strip() or uname
    return {
        "id": int(getattr(ent, "id", 0) or 0),
        "telegram_user_id": int(getattr(ent, "id", 0) or 0),
        "username": uname,
        "first_name": first,
        "last_name": last,
        "name": full_name,
        "bio": bio,
        "premium": bool(getattr(ent, "premium", False)),
        "verified": bool(getattr(ent, "verified", False)),
        "last_seen_bucket": eff.get("last_seen_bucket", "unknown"),
        "was_online_ts": eff.get("was_online_ts"),
    }


async def resolve_verified_founders(
    client,
    candidates: Sequence[Mapping[str, Any]],
    *,
    max_tg_searches: int = 15,
    max_last_seen_days: int = 7,
    search_delay: float = 2.0,
    max_runtime_deadline: float | None = None,
    http_get=None,
) -> list[dict[str, Any]]:
    """Resolve B2C news founders to verified active <=7d human Telegram users."""
    out_rows: list[dict[str, Any]] = []
    seen_user_ids: set[int] = set()
    seen_usernames: set[str] = set()
    searches_used = 0
    flood_stopped = False

    def _emit_row(cand: Mapping[str, Any], umeta: Mapping[str, Any], via: str, evidence: str) -> dict[str, Any] | None:
        uid = int(umeta.get("id") or 0)
        uname = str(umeta.get("username") or "").strip().lstrip("@")
        ulow = uname.lower()
        if not uid or not uname or uid in seen_user_ids or ulow in seen_usernames:
            return None
        seen_user_ids.add(uid)
        seen_usernames.add(ulow)
        proj = str(cand.get("project") or "").strip()
        purl = str(cand.get("project_url") or "").strip()
        hook = str(cand.get("news_hook") or cand.get("news_title") or "").strip()
        nurl = str(cand.get("news_url") or "").strip()
        links = [x for x in (purl, nurl) if x]
        return {
            "source": "b2c_news_founders",
            "lead_source": "b2c_news_founders",
            "id": uid,
            "telegram_user_id": uid,
            "username": uname,
            "name": umeta.get("name") or uname,
            "bio": umeta.get("bio") or "",
            "project": proj,
            "company": proj,
            "project_url": purl,
            "category": str(cand.get("category") or "SaaS / AI app"),
            "role": "Founder",
            "what_they_do": str(cand.get("why_b2c") or hook or proj)[:180],
            "founder_evidence": f"[{via}] {evidence}"[:300],
            "news_url": nurl,
            "sample": hook[:280],
            "links": links,
            "premium": bool(umeta.get("premium")),
            "verified": bool(umeta.get("verified")),
            "last_seen_bucket": umeta.get("last_seen_bucket", "unknown"),
            "was_online_ts": umeta.get("was_online_ts"),
            "icp_match": True,
        }

    for cand in candidates or ():
        if flood_stopped:
            break
        if max_runtime_deadline is not None and time.monotonic() >= max_runtime_deadline:
            break

        resolved = False
        proj = str(cand.get("project") or "").strip()
        purl = str(cand.get("project_url") or "").strip()
        nurl = str(cand.get("news_url") or "").strip()
        hook = str(cand.get("news_hook") or cand.get("news_title") or "").strip()

        # 1. Explicit @handle in news/TG text
        for raw_h in cand.get("tg_handles_in_text") or []:
            try:
                umeta = await _verify_human_handle(client, str(raw_h), max_last_seen_days=max_last_seen_days)
            except FloodWaitError as fw:
                print(f"[b2c_news_founders] FloodWait {fw.seconds}s during handle check; stopping", file=sys.stderr)
                flood_stopped = True
                break
            if umeta is not None:
                row = _emit_row(cand, umeta, "news_handle", f"{proj}: {hook} ({nurl})")
                if row is not None:
                    out_rows.append(row)
                    resolved = True
                    break
        if resolved or flood_stopped:
            continue

        # 2. Explicit t.me/<handle> on official project website
        if purl:
            for site_h in find_tme_handles_on_site(purl, http_get=http_get):
                try:
                    umeta = await _verify_human_handle(client, site_h, max_last_seen_days=max_last_seen_days)
                except FloodWaitError as fw:
                    print(f"[b2c_news_founders] FloodWait {fw.seconds}s during site check; stopping", file=sys.stderr)
                    flood_stopped = True
                    break
                if umeta is not None:
                    row = _emit_row(cand, umeta, "site_tme", f"{proj} ({purl}): {hook}")
                    if row is not None:
                        out_rows.append(row)
                        resolved = True
                        break
        if resolved or flood_stopped:
            continue

        # 3. Paced RO Telethon contacts.SearchRequest on founder_names (strictly verified)
        if SearchRequest is None:
            continue
        for fname in cand.get("founder_names") or []:
            if searches_used >= max(0, int(max_tg_searches)):
                break
            if max_runtime_deadline is not None and time.monotonic() >= max_runtime_deadline:
                break
            clean_fname = " ".join(str(fname or "").split()).strip()
            if len(clean_fname.split()) < 2:
                continue
            searches_used += 1
            try:
                res = await client(SearchRequest(q=clean_fname, limit=5))
            except FloodWaitError as fw:
                print(f"[b2c_news_founders] FloodWait {fw.seconds}s on SearchRequest; stopping", file=sys.stderr)
                flood_stopped = True
                break
            except Exception:
                res = None

            if res is not None:
                for u in getattr(res, "users", []) or []:
                    if getattr(u, "bot", False) or getattr(u, "deleted", False):
                        continue
                    uname = str(getattr(u, "username", "") or "").strip().lstrip("@")
                    if not uname or uname.lower().endswith("bot"):
                        continue
                    eff = extract_user_last_seen(u)
                    if max_last_seen_days > 0 and not is_user_active_within_days(eff, max_last_seen_days):
                        continue
                    first = str(getattr(u, "first_name", "") or "").strip()
                    last = str(getattr(u, "last_name", "") or "").strip()
                    try:
                        full = await client(GetFullUserRequest(u))
                        bio = str(getattr(getattr(full, "full_user", None), "about", "") or "").strip()
                    except FloodWaitError as fw:
                        print(f"[b2c_news_founders] FloodWait {fw.seconds}s on GetFullUser; stopping", file=sys.stderr)
                        flood_stopped = True
                        break
                    except Exception:
                        bio = str(getattr(u, "about", "") or "").strip()

                    if not matches_founder_identity(clean_fname, proj, purl, first, last, bio, uname):
                        continue
                    umeta = {
                        "id": int(getattr(u, "id", 0) or 0),
                        "username": uname,
                        "name": f"{first} {last}".strip() or uname,
                        "bio": bio,
                        "premium": bool(getattr(u, "premium", False)),
                        "verified": bool(getattr(u, "verified", False)),
                        "last_seen_bucket": eff.get("last_seen_bucket", "unknown"),
                        "was_online_ts": eff.get("was_online_ts"),
                    }
                    row = _emit_row(cand, umeta, "tg_search", f"{clean_fname} / {proj}: {hook} ({nurl})")
                    if row is not None:
                        out_rows.append(row)
                        resolved = True
                        break
            if search_delay > 0 and not flood_stopped:
                await asyncio.sleep(float(search_delay))
            if resolved or flood_stopped:
                break

    return out_rows


def _load_seen_state(seen_path: Path) -> dict[str, Any]:
    if not seen_path.is_file():
        return {"urls": [], "last_run_ts": 0.0}
    try:
        obj = json.loads(seen_path.read_text(encoding="utf-8"))
        if isinstance(obj, dict):
            return {
                "urls": [str(u) for u in (obj.get("urls") or []) if str(u).strip()],
                "last_run_ts": float(obj.get("last_run_ts") or 0.0),
            }
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        pass
    return {"urls": [], "last_run_ts": 0.0}


def _save_seen_state(seen_path: Path, seen_urls: Iterable[str], *, now_ts: float) -> None:
    seen_path.parent.mkdir(parents=True, exist_ok=True)
    dedup = list(dict.fromkeys(str(u) for u in seen_urls if str(u).strip()))[-2000:]
    tmp = seen_path.with_name(f".{seen_path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps({"urls": dedup, "last_run_ts": float(now_ts)}, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(seen_path)


async def _async_main(args: argparse.Namespace) -> int:
    seen_path = Path(args.seen)
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    seen_state = _load_seen_state(seen_path)
    seen_set = set(seen_state["urls"])
    deadline = (
        (time.monotonic() + float(args.max_runtime_sec))
        if float(args.max_runtime_sec or 0.0) > 0
        else None
    )

    rss_items = fetch_rss_news_items(seen_urls=seen_set, max_items=int(args.max_items or 30))
    for item in rss_items:
        if item.get("url"):
            seen_set.add(item["url"])

    tg_items: list[dict[str, str]] = []
    api_id = int(os.getenv("TG_API_ID", "0"))
    api_hash = os.getenv("TG_API_HASH", "")
    session_path = str(args.session or os.getenv("TG_SESSION") or "").strip()

    client = None
    if api_id and api_hash and session_path and TelegramClient is not None:
        client = TelegramClient(session_path, api_id, api_hash)
        await client.start()

    try:
        if client is not None and not args.no_tg_channels:
            tg_items = await _fetch_tg_news_channel_items(
                client,
                DEFAULT_TG_NEWS_CHANNELS,
                seen_urls=seen_set,
                hours_back=48,
                max_per_channel=10,
            )
            for item in tg_items:
                if item.get("url"):
                    seen_set.add(item["url"])

        all_items = (rss_items + tg_items)[: int(args.max_items or 30)]
        b2c_candidates = extract_b2c_founders_from_news(all_items)

        resolved_rows: list[dict[str, Any]] = []
        if client is not None and b2c_candidates:
            resolved_rows = await resolve_verified_founders(
                client,
                b2c_candidates,
                max_tg_searches=int(args.max_tg_searches or 15),
                max_last_seen_days=int(args.max_last_seen_days or 7),
                search_delay=float(args.search_delay or 2.0),
                max_runtime_deadline=deadline,
            )
    finally:
        if client is not None:
            await client.disconnect()

    tmp_out = out_path.with_name(f".{out_path.name}.tmp.{os.getpid()}")
    tmp_out.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in resolved_rows)
        + ("\n" if resolved_rows else ""),
        encoding="utf-8",
    )
    tmp_out.replace(out_path)
    _save_seen_state(seen_path, seen_set, now_ts=time.time())
    print(
        f"[b2c_news_founders] items={len(all_items)} b2c_cands={len(b2c_candidates)} resolved={len(resolved_rows)} -> {out_path}",
        file=sys.stderr,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="$0 B2C News & Launch Founder Radar")
    ap.add_argument("--session", default=os.getenv("SCRAPER_TG_SESSION", ""))
    ap.add_argument("--output", required=True)
    ap.add_argument("--seen", default="data/leadgen_state/b2c_news_seen.json")
    ap.add_argument("--max-items", type=int, default=30)
    ap.add_argument("--max-tg-searches", type=int, default=15)
    ap.add_argument("--max-last-seen-days", type=int, default=7)
    ap.add_argument("--search-delay", type=float, default=2.0)
    ap.add_argument("--max-runtime-sec", type=float, default=120.0)
    ap.add_argument("--no-tg-channels", action="store_true")
    args = ap.parse_args(argv)
    return asyncio.run(_async_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
