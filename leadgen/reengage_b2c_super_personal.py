#!/usr/bin/env python3
"""Super-Personalized B2C Re-Engagement Pipeline (Deep TG + Site Enrichment, Dry-Run First).

1. Extracts TG-reachable CRM leads (`--unread-only` targets never-read outbox outreach).
2. Runs live Telethon profile + online recency enrichment via isolated scraper session.
3. Fetches deep website context (HTML lang, title, h1, description, apps, monetization, agency check).
4. Resolves true founder language & verified first name (never uses Russian CRM boilerplate for EN leads).
5. Filters via Gemini Decision 2 (`gemini-decision-2`, $0.10/1M input) down to top `--top-pct` finalists.
6. Authors personalized DM via Claude ONLY on top finalists, with deterministic greeting/name guard.
7. `--dry-run` (default) writes preview JSONL; `--apply` stages PAUSED RU/EN campaigns (never auto-runs).
"""
from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup
import requests

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKTREE_ROOT))

from app.db import connect, utc_now
from app.hygiene import sniper_lead_violation_reason
from app.leads import search_leads
from app.outreach import (
    _whale_icp_guard_reason,
    create_campaign,
    list_campaigns,
    preview_outreach_batch,
)

try:
    from gemini_decision import (
        filter_b2c_leads_batch,
        is_gemini_decision_configured,
    )
except ImportError:
    from leadgen.gemini_decision import (
        filter_b2c_leads_batch,
        is_gemini_decision_configured,
    )

try:
    from tg_b2c_audit import deterministic_b2c_audit_reject_reason
except ImportError:
    from leadgen.tg_b2c_audit import deterministic_b2c_audit_reject_reason

try:
    from tg_enrich_leads import (
        TIMEOUT as SITE_TIMEOUT,
        UA as SITE_UA,
        _CF_CHALLENGE_PHRASES,
        inspect_site_signals,
        is_social,
        norm_url,
    )
except ImportError:
    from leadgen.tg_enrich_leads import (
        TIMEOUT as SITE_TIMEOUT,
        UA as SITE_UA,
        _CF_CHALLENGE_PHRASES,
        inspect_site_signals,
        is_social,
        norm_url,
    )

try:
    from tg_scrape_posters import extract_user_last_seen, is_user_active_within_days
except ImportError:
    from leadgen.tg_scrape_posters import extract_user_last_seen, is_user_active_within_days

try:
    from vps_autonomous_replenish import (
        _with_isolated_tg_client,
        validate_isolated_scraper_session,
    )
except ImportError:
    from leadgen.vps_autonomous_replenish import (
        _with_isolated_tg_client,
        validate_isolated_scraper_session,
    )

try:
    from tg_web_client import probe_tme_handle_web
except ImportError:
    from leadgen.tg_web_client import probe_tme_handle_web

try:
    from relay_route import completions_url, endpoint as relay_endpoint
except ImportError:
    from leadgen.relay_route import completions_url, endpoint as relay_endpoint

REENGAGE_CAMPAIGN_EN = "SoftUGC — Super-Personal Re-engage EN (TG)"
REENGAGE_CAMPAIGN_RU = "SoftUGC — Super-Personal Re-engage RU (TG)"

DEFAULT_TG_CACHE_PATH = Path("data/leadgen_state/reengage_tg_enrich_cache.json")
DEFAULT_SITE_CACHE_PATH = Path("data/leadgen_state/reengage_site_enrich_cache.json")
TG_CACHE_TTL_SEC = 24 * 3600
SITE_CACHE_TTL_SEC = 7 * 24 * 3600

_OFM_MARKER_RE = re.compile(r"\b(?:ofm|onlyfans|fansly|adult)\b", re.IGNORECASE)
_FORBIDDEN_COPY_RE = re.compile(r"(?:creatoros|\bofm\b|onlyfans)", re.IGNORECASE)
_CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")
_URL_IN_TEXT_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"')]+", re.IGNORECASE)
_RU_TLD_HOST_RE = re.compile(r"(?:^|\.)(?:ru|su|рф|xn--p1ai|by)$", re.IGNORECASE)

_CRM_STOP_SECTION_RE = re.compile(
    r"^\s*(?:наш\s+угол|их\s+угол|хук|our\s+angle|their\s+angle|hook)\s*:",
    re.IGNORECASE,
)
_CRM_META_LINE_RE = re.compile(
    r"^\s*(?:источник|кампания|тег|статус|сегмент|язык|история|utm)\s*:",
    re.IGNORECASE,
)

_PERSON_TOKEN_RE = re.compile(r"^[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё'-]{1,19}$")
_NON_PERSON_NAME_WORDS = frozenset(
    {
        "team", "admin", "support", "ceo", "cmo", "cto", "coo", "cfo",
        "founder", "cofounder", "owner", "official", "manager", "sales",
        "marketing", "growth", "info", "contact", "hello", "help", "hey",
        "channel", "media", "studio", "agency", "digital", "brand", "app",
        "apps", "shop", "store", "group", "club", "bot", "user", "deleted",
        "account", "unknown", "project", "company", "business", "ai", "labs",
        "hq", "io", "dev", "tech", "crypto", "trade", "trading", "news",
        "hub", "vip", "pro", "mr", "ms", "mrs", "dr", "sir", "there",
        "everyone", "folks", "guys", "команда", "админ", "поддержка",
        "менеджер", "контакт", "канал", "студия", "агентство", "магазин",
        "проект", "компания", "основатель", "владелец", "бот", "клиент",
    }
)
_NEUTRAL_GREETING_WORDS = frozenset(
    {
        "there", "team", "all", "everyone", "folks", "guys", "founders",
        "коллеги", "друзья", "ребята", "команда", "все", "добрый", "день",
    }
)
_OPENING_GREETING_NAME_RE = re.compile(
    r"^\s*(Hey|Hi|Hello|Привет|Здравствуй(?:те)?|Добрый\s+(?:день|вечер)|Доброе\s+утро)"
    r"(\s*,\s*|\s+)([A-ZА-ЯЁ][a-zа-яё'-]{1,20})([,!\s.—\-])"
)
_NAME_FIRST_GREETING_RE = re.compile(
    r"^\s*([A-ZА-ЯЁ][a-zа-яё'-]{1,20}),\s*(привет|здравствуй(?:те)?|добрый\s+(?:день|вечер)|hey|hi|hello)\b",
    re.IGNORECASE,
)

_CYR_TO_LAT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "",
    "ы": "i", "ь": "", "э": "e", "ю": "iu", "я": "ia",
}


def strip_internal_crm_annotations(text: str | None) -> str:
    """Remove internal CRM outreach notes ('Наш угол:', 'Источник:') from founder text."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    kept: list[str] = []
    for line in raw.splitlines():
        if _CRM_STOP_SECTION_RE.match(line):
            break
        if _CRM_META_LINE_RE.match(line):
            continue
        cleaned = line.strip()
        if cleaned:
            kept.append(cleaned)
    return "\n".join(kept).strip()


def _transliterate_to_latin(word: str) -> str:
    out: list[str] = []
    for ch in word.lower():
        if ch in _CYR_TO_LAT:
            out.append(_CYR_TO_LAT[ch])
        elif ch == "y":
            out.append("i")
        elif "a" <= ch <= "z":
            out.append(ch)
    return "".join(out)


def _names_match(name_a: str, name_b: str) -> bool:
    a = _transliterate_to_latin(name_a)
    b = _transliterate_to_latin(name_b)
    if not a or not b:
        return False
    if a == b or a.startswith(b) or b.startswith(a):
        return True
    # Common translit variants (Dmitrii/Dmitry, Wajdan/Vazhdan, Sarah/Sara, Tyler/Tayler)
    if len(a) >= 3 and len(b) >= 3 and a[:3] == b[:3]:
        return True
    if a.lstrip("wv") == b.lstrip("wv") and len(a.lstrip("wv")) >= 4:
        return True
    return False


def _company_stem_tokens(row: Mapping[str, Any]) -> set[str]:
    tokens: set[str] = set()
    for field in ("company", "project"):
        val = str(row.get(field) or "").strip().lower()
        for part in re.findall(r"[a-zа-яё0-9]+", val):
            if len(part) >= 2:
                tokens.add(part)
        joined = re.sub(r"[^a-zа-яё0-9]+", "", val)
        if len(joined) >= 2:
            tokens.add(joined)
    for uf in ("url", "project_url"):
        u = str(row.get(uf) or "").strip()
        if u:
            host = (urlparse(u if "://" in u else f"https://{u}").hostname or "").lower().removeprefix("www.")
            stem = host.split(".")[0] if host else ""
            if stem:
                tokens.add(stem)
    return tokens


def resolve_verified_first_name(row: Mapping[str, Any]) -> str:
    """Return a validated human first name (prefers live TG `first_name`), or '' if unsafe."""
    uname = str(row.get("username") or "").strip().lstrip("@").lower()
    brand_tokens = _company_stem_tokens(row)

    candidates: list[tuple[str, bool]] = []
    tg_fn = str(row.get("tg_first_name") or "").strip()
    if tg_fn:
        candidates.append((tg_fn, True))
    crm_name = str(row.get("name") or "").strip()
    if crm_name:
        candidates.append((crm_name, False))

    for raw_val, from_tg in candidates:
        first_tok = raw_val.split()[0].strip(".,!?:;()[]{}\"'|/@")
        if not first_tok or not _PERSON_TOKEN_RE.match(first_tok):
            continue
        low = first_tok.lower()
        if low in _NON_PERSON_NAME_WORDS or low in brand_tokens:
            continue
        has_full_name = len(raw_val.split()) >= 2 or bool(from_tg and str(row.get("tg_last_name") or "").strip())
        # Reject when name simply duplicates the TG handle without a separate last name
        if uname and raw_val.strip().lower() == uname and not has_full_name:
            continue
        if uname and low == uname and not has_full_name:
            continue
        if first_tok.islower() or first_tok.isupper():
            return first_tok[0].upper() + first_tok[1:].lower()
        return first_tok
    return ""


def detect_reengage_language(row: Mapping[str, Any]) -> str:
    """Detect RU vs EN from live TG profile, live site HTML lang/copy, and clean founder bio."""
    # 1. Live Telegram identity/bio/personal channel
    for field in ("tg_first_name", "tg_last_name", "tg_bio", "tg_personal_channel_title", "tg_personal_channel_about"):
        val = str(row.get(field) or "").strip()
        if val and _CYRILLIC_RE.search(val):
            return "ru"

    # 2. Live website language & Cyrillic copy
    for uf in ("url", "project_url"):
        u = str(row.get(uf) or "").strip()
        if u:
            host = (urlparse(u if "://" in u else f"https://{u}").hostname or "").lower().rstrip(".")
            if host and _RU_TLD_HOST_RE.search(host):
                return "ru"
    html_lang = str(row.get("site_html_lang") or "").strip().lower()
    if html_lang.startswith("ru"):
        return "ru"
    for field in ("site_title", "site_h1", "site_desc"):
        val = str(row.get(field) or "").strip()
        if val and _CYRILLIC_RE.search(val):
            return "ru"

    # 3. Founder bio stripped of internal CRM annotations + human name/company (NOT CRM niche labels)
    clean_bio = strip_internal_crm_annotations(str(row.get("bio_clean") or row.get("note") or row.get("bio") or ""))
    for field_val in (clean_bio, str(row.get("name") or ""), str(row.get("company") or "")):
        if field_val and _CYRILLIC_RE.search(field_val):
            return "ru"

    return "en"


def _load_json_cache(cache_path: Path | None, ttl_sec: int) -> dict[str, dict[str, Any]]:
    if cache_path is None or not cache_path.is_file():
        return {}
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            return {}
        cutoff = time.time() - ttl_sec
        return {
            str(k): dict(v)
            for k, v in raw.items()
            if isinstance(v, Mapping) and float(v.get("cached_at") or 0.0) >= cutoff
        }
    except Exception:
        return {}


def _save_json_cache(cache_path: Path | None, payload: Mapping[str, Mapping[str, Any]]) -> None:
    if cache_path is None:
        return
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_name(f".{cache_path.name}.tmp.{os.getpid()}")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(cache_path)
    except OSError:
        pass


def _extract_product_urls_from_text(*texts: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for txt in texts:
        for m in _URL_IN_TEXT_RE.findall(str(txt or "")):
            u = norm_url(m.rstrip(".,;:!?)]}>"))
            if not u or is_social(u):
                continue
            low = u.lower()
            if low not in seen:
                seen.add(low)
                found.append(u)
    return found


_STATUS_OFFLINE_DT_RE = re.compile(
    r"^Был\(а\)\s+(\d{2})\.(\d{2})\s+(\d{2}):(\d{2})\s+UTC$"
)


def parse_status_text_active_within_days(
    status_text: str | None,
    max_online_days: int = 7,
    *,
    now_utc: datetime | None = None,
) -> tuple[str, bool]:
    """Parse CRM Telegram `status_text` into `(bucket, is_active_within_days)`."""
    raw = str(status_text or "").strip()
    limit_days = int(max_online_days or 0)
    always_ok = limit_days <= 0

    if raw == "В сети":
        return "online", True
    if raw == "Был(а) недавно":
        return "recently", True
    if raw == "Был(а) на этой неделе":
        return "last_week", (True if always_ok else limit_days >= 7)
    if raw == "Был(а) в этом месяце":
        return "last_month", (True if always_ok else limit_days >= 30)

    m = _STATUS_OFFLINE_DT_RE.match(raw)
    if m:
        dd, mm, hh, mi = (int(x) for x in m.groups())
        ref_now = now_utc or datetime.now(timezone.utc)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=timezone.utc)
        dt: datetime | None = None
        for yr in (ref_now.year, ref_now.year - 1):
            try:
                cand = datetime(yr, mm, dd, hh, mi, tzinfo=timezone.utc)
            except ValueError:
                continue
            if cand - ref_now > timedelta(days=2) and yr == ref_now.year:
                continue
            dt = cand
            break
        if dt is None:
            return "offline", always_ok
        delta_days = (ref_now - dt).total_seconds() / 86400.0
        return "offline", (True if always_ok else delta_days <= float(limit_days))

    return "empty", always_ok


def _merge_enriched_profile_text(row: dict[str, Any]) -> None:
    """Recompute clean bio, true founder language, and verified first name after enrichment."""
    bio_clean = strip_internal_crm_annotations(str(row.get("note") or row.get("bio_clean") or ""))
    row["bio_clean"] = bio_clean
    rich_parts = [
        bio_clean,
        str(row.get("tg_bio") or ""),
        str(row.get("tg_personal_channel_title") or ""),
        str(row.get("tg_personal_channel_about") or ""),
        str(row.get("site_title") or ""),
        str(row.get("site_h1") or ""),
        str(row.get("site_desc") or ""),
    ]
    if row.get("has_app_store") or row.get("has_play_store"):
        rich_parts.append("Mobile consumer app on App Store / Google Play")
    merged = " | ".join(p.strip() for p in rich_parts if p and p.strip())[:700]
    if merged:
        row["bio"] = merged
    row["lang"] = detect_reengage_language(row)
    row["verified_first_name"] = resolve_verified_first_name(row)


def enrich_candidates_tme_web(
    candidates: Sequence[Mapping[str, Any]],
    *,
    probe_fn: Callable[[str], Mapping[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Fast parallel `$0` Web probe via `t.me/<handle>` for live name, bio, and bot/dead filtering."""
    items = [dict(r) for r in (candidates or ())]
    stats = {
        "tme_probed": 0,
        "tme_users": 0,
        "tme_dropped_bot_or_channel": 0,
        "tme_dropped_dead": 0,
        "tme_missing_kept_with_uid": 0,
    }
    if not items:
        return [], stats

    fn = probe_fn or (lambda handle: probe_tme_handle_web(handle, timeout=4.0))
    unique_unames = sorted(
        {
            str(r.get("username") or "").strip().lstrip("@")
            for r in items
            if str(r.get("username") or "").strip().lstrip("@")
        }
    )
    results_by_uname: dict[str, dict[str, Any]] = {}
    if unique_unames:
        with ThreadPoolExecutor(max_workers=min(12, len(unique_unames))) as pool:
            for uname, res in zip(unique_unames, pool.map(fn, unique_unames)):
                results_by_uname[uname.lower()] = dict(res or {})

    kept: list[dict[str, Any]] = []
    for row in items:
        uname = str(row.get("username") or "").strip().lstrip("@")
        res = results_by_uname.get(uname.lower()) or {}
        stats["tme_probed"] += 1
        kind = str(res.get("kind") or "unknown").strip().lower()

        if kind in ("bot", "channel"):
            stats["tme_dropped_bot_or_channel"] += 1
            continue

        if kind == "missing":
            raw_uid = row.get("telegram_user_id")
            try:
                uid_ok = raw_uid is not None and int(raw_uid) > 0
            except (TypeError, ValueError):
                uid_ok = False
            if not uid_ok:
                stats["tme_dropped_dead"] += 1
                continue
            row["tme_missing"] = True
            stats["tme_missing_kept_with_uid"] += 1
            kept.append(row)
            continue

        if kind == "user":
            stats["tme_users"] += 1
            tme_title = str(res.get("title") or "").strip()
            tme_bio = str(res.get("bio") or "").strip()
            row["tme_title"] = tme_title
            row["tme_bio"] = tme_bio
            if tme_title and not str(row.get("tg_first_name") or "").strip() and tme_title.lower() != uname.lower():
                parts = tme_title.split()
                if parts:
                    row["tg_first_name"] = parts[0]
                    if len(parts) > 1:
                        row["tg_last_name"] = " ".join(parts[1:])
            if tme_bio and not str(row.get("tg_bio") or "").strip():
                row["tg_bio"] = tme_bio
            urls = _extract_product_urls_from_text(tme_bio)
            if urls:
                row["tg_extracted_urls"] = urls
                if not str(row.get("url") or row.get("project_url") or "").strip():
                    row["url"] = urls[0]
                    row["project_url"] = urls[0]
            _merge_enriched_profile_text(row)

        kept.append(row)
    return kept, stats


def enrich_candidates_crm_live_profile(
    candidates: Sequence[Mapping[str, Any]],
    *,
    require_online: bool = True,
    max_online_days: int = 7,
    crm_base_url: str | None = None,
    mcp_api_key: str | None = None,
    cache_path: Path | None = DEFAULT_TG_CACHE_PATH,
    timeout: float = 25.0,
    max_runtime_sec: float = 240.0,
    pace_sec: float = 0.15,
    profile_fetcher: Callable[[Mapping[str, Any]], Mapping[str, Any] | None] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Enrich Decision-2 B2C candidates via CRM live Telegram profile API and filter by online recency."""
    items = [dict(r) for r in (candidates or ())]
    stats = {
        "crm_profile_checked": 0,
        "crm_profile_cache_hits": 0,
        "crm_profile_live_ok": 0,
        "crm_profile_errors": 0,
        "crm_profile_dropped_scam_or_dead": 0,
        "crm_profile_dropped_inactive": 0,
        "crm_profile_kept": 0,
    }
    if not items:
        return [], stats

    base_url = (crm_base_url or os.getenv("CRM_LOCAL_URL") or "http://127.0.0.1:18084").strip().rstrip("/")
    api_key = (
        mcp_api_key
        if mcp_api_key is not None
        else (os.getenv("MCP_API_KEY") or os.getenv("CRM_MCP_API_KEY") or os.getenv("API_KEY") or "")
    ).strip()
    cache = _load_json_cache(cache_path, TG_CACHE_TTL_SEC) if profile_fetcher is None else {}
    started_mono = time.monotonic()
    fetched_dirty = False

    def _default_fetch(row: Mapping[str, Any]) -> dict[str, Any] | None:
        lid = row.get("lead_id") or row.get("id")
        if not lid:
            return None
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
            headers["X-MCP-API-Key"] = api_key
        resp = requests.get(
            f"{base_url}/api/leads/{int(lid)}/profile",
            params={"refresh": "true"},
            headers=headers,
            timeout=float(timeout),
        )
        if not resp.ok:
            return None
        data = resp.json()
        return dict(data.get("telegram_profile") or {}) if isinstance(data, Mapping) else None

    fetcher = profile_fetcher or _default_fetch
    kept: list[dict[str, Any]] = []
    try:
        for idx, row in enumerate(items, start=1):
            stats["crm_profile_checked"] += 1
            lid = row.get("lead_id") or row.get("id")
            uname = str(row.get("username") or "").strip().lstrip("@").lower()
            cache_key = f"lid:{lid}" if lid is not None else f"u:{uname}"

            tp: dict[str, Any] | None = None
            cached_rec = cache.get(cache_key) if profile_fetcher is None else None
            if (
                isinstance(cached_rec, Mapping)
                and int(cached_rec.get("_crm_prof_v") or 0) == 2
                and str(cached_rec.get("source") or "") == "telegram_live"
            ):
                tp = {k: v for k, v in cached_rec.items() if k not in ("cached_at", "_crm_prof_v")}
                stats["crm_profile_cache_hits"] += 1
            else:
                if profile_fetcher is None and max_runtime_sec > 0 and (time.monotonic() - started_mono) >= float(max_runtime_sec):
                    stats["crm_profile_errors"] += 1
                    continue
                try:
                    raw_tp = fetcher(row)
                    if isinstance(raw_tp, Mapping):
                        tp = dict(raw_tp)
                        if profile_fetcher is None and str(tp.get("source") or "") == "telegram_live":
                            cache[cache_key] = {**tp, "_crm_prof_v": 2, "cached_at": time.time()}
                            fetched_dirty = True
                            stats["crm_profile_live_ok"] += 1
                    else:
                        stats["crm_profile_errors"] += 1
                except Exception as exc:
                    stats["crm_profile_errors"] += 1
                    print(f"[reengage_super_personal] CRM profile fetch error for @{row.get('username')}: {exc}", file=sys.stderr)
                if profile_fetcher is None and pace_sec > 0:
                    time.sleep(float(pace_sec))

            if profile_fetcher is None and fetched_dirty and idx % 10 == 0:
                _save_json_cache(cache_path, cache)
                fetched_dirty = False

            tp = tp or {}
            src = str(tp.get("source") or "").strip()
            if tp.get("is_scam") or tp.get("is_fake") or (row.get("tme_missing") and src != "telegram_live"):
                stats["crm_profile_dropped_scam_or_dead"] += 1
                continue

            status_text = tp.get("status_text")
            bucket, is_active = parse_status_text_active_within_days(status_text, int(max_online_days))
            row["tg_last_seen_bucket"] = bucket
            row["tg_status_text"] = str(status_text or "")
            row["tg_profile_source"] = src

            if str(tp.get("first_name") or "").strip():
                row["tg_first_name"] = str(tp["first_name"]).strip()
            if str(tp.get("last_name") or "").strip():
                row["tg_last_name"] = str(tp["last_name"]).strip()
            if str(tp.get("bio") or "").strip():
                row["tg_bio"] = str(tp["bio"]).strip()
            if str(tp.get("personal_channel") or "").strip():
                row["tg_personal_channel_title"] = str(tp["personal_channel"]).strip()
            if "is_premium" in tp:
                row["tg_premium"] = bool(tp.get("is_premium"))
            if "is_verified" in tp:
                row["tg_verified"] = bool(tp.get("is_verified"))

            extra_urls = _extract_product_urls_from_text(
                str(row.get("tg_bio") or ""),
                str(row.get("tg_personal_channel_title") or ""),
            )
            if extra_urls and not str(row.get("url") or row.get("project_url") or "").strip():
                row["url"] = extra_urls[0]
                row["project_url"] = extra_urls[0]

            _merge_enriched_profile_text(row)

            if _sniper_violation_for_row(row):
                stats["crm_profile_dropped_scam_or_dead"] += 1
                continue

            if require_online and (src != "telegram_live" or not is_active):
                stats["crm_profile_dropped_inactive"] += 1
                continue

            stats["crm_profile_kept"] += 1
            kept.append(row)
    finally:
        if profile_fetcher is None and fetched_dirty:
            _save_json_cache(cache_path, cache)

    return kept, stats


def enrich_candidates_telegram_live(
    candidates: Sequence[Mapping[str, Any]],
    *,
    conn=None,
    require_online: bool = True,
    max_online_days: int = 7,
    cache_path: Path | None = DEFAULT_TG_CACHE_PATH,
    pace_sec: float = 0.35,
    tg_enricher: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Backward-compatible helper for offline/mocked Telethon testing (`tg_enricher` hook)."""
    items = [dict(r) for r in (candidates or ())]
    stats = {
        "tg_checked": 0,
        "tg_dropped_dead_or_bot": 0,
        "tg_dropped_inactive": 0,
        "tg_kept": 0,
    }
    if not items:
        return [], stats
    enriched_rows = [dict(r) for r in tg_enricher(items)] if tg_enricher is not None else items
    kept: list[dict[str, Any]] = []
    for row in enriched_rows:
        stats["tg_checked"] += 1
        if not str(row.get("url") or row.get("project_url") or "").strip():
            extracted = row.get("tg_extracted_urls") or []
            if extracted:
                row["url"] = str(extracted[0])
                row["project_url"] = str(extracted[0])
        status = str(row.get("tg_lookup_status") or "")
        if row.get("tg_deleted") or row.get("tg_bot") or status in ("not_found", "invalid"):
            stats["tg_dropped_dead_or_bot"] += 1
            continue
        if require_online and status == "ok":
            active = is_user_active_within_days(
                {"last_seen_bucket": row.get("tg_last_seen_bucket"), "was_online_ts": row.get("tg_was_online_ts")},
                int(max_online_days),
            )
            if not active:
                stats["tg_dropped_inactive"] += 1
                continue
        stats["tg_kept"] += 1
        kept.append(row)
    return kept, stats


def fetch_deep_site_context(url: str) -> dict[str, Any]:
    """Fetch website title, HTML lang, h1, meta description, app links, monetization & agency flags."""
    nu = norm_url(str(url or "").strip())
    empty: dict[str, Any] = {
        "site_fetched": False,
        "site_title": "",
        "site_h1": "",
        "site_html_lang": "",
        "site_desc": "",
        "has_monetization_signal": False,
        "has_agency_signal": False,
        "has_app_store": False,
        "has_play_store": False,
        "site_socials": [],
    }
    if not nu:
        return empty
    try:
        r = requests.get(nu, headers=SITE_UA, timeout=SITE_TIMEOUT, allow_redirects=True)
        status = getattr(r, "status_code", 200)
        if not getattr(r, "ok", status < 400) or (isinstance(status, int) and status >= 400):
            return empty
        if "text/html" not in r.headers.get("Content-Type", ""):
            return empty
        html_raw = (r.text or "")[:200000]
        info = inspect_site_signals(html_raw, page_url=nu)
        desc = str(info.get("desc") or "").strip()
        if any(tok in desc.lower() for tok in _CF_CHALLENGE_PHRASES):
            return empty

        soup = BeautifulSoup(html_raw, "html.parser")
        html_tag = soup.find("html")
        html_lang = str(html_tag.get("lang") or "").strip() if html_tag else ""
        title = soup.title.string.strip()[:160] if soup.title and soup.title.string else ""
        h1_tag = soup.find("h1")
        h1_txt = h1_tag.get_text(" ", strip=True)[:160] if h1_tag else ""

        hrefs = [str(a.get("href") or "").strip() for a in soup.find_all("a", href=True)]
        has_app_store = any("apps.apple.com" in h.lower() for h in hrefs)
        has_play_store = any("play.google.com" in h.lower() for h in hrefs)
        socials: list[str] = []
        seen_soc: set[str] = set()
        for h in hrefs:
            hl = h.lower()
            if any(dom in hl for dom in ("tiktok.com/", "instagram.com/", "youtube.com/", "x.com/", "twitter.com/")):
                if hl not in seen_soc and len(socials) < 4:
                    seen_soc.add(hl)
                    socials.append(h[:120])

        mon = bool(info.get("has_monetization_signal") or has_app_store or has_play_store)
        agency = bool(info.get("has_agency_signal"))
        pricing_url = str(info.get("pricing_url") or "")
        if pricing_url and pricing_url.rstrip("/") != nu.rstrip("/"):
            try:
                pr = requests.get(pricing_url, headers=SITE_UA, timeout=SITE_TIMEOUT, allow_redirects=True)
                p_st = getattr(pr, "status_code", 200)
                if (
                    getattr(pr, "ok", p_st < 400)
                    and not (isinstance(p_st, int) and p_st >= 400)
                    and "text/html" in pr.headers.get("Content-Type", "")
                ):
                    p_info = inspect_site_signals(pr.text or "", page_url=pricing_url)
                    mon = bool(mon or p_info.get("has_monetization_signal"))
                    agency = bool(agency or p_info.get("has_agency_signal"))
            except Exception:
                pass

        return {
            "site_fetched": True,
            "site_title": title,
            "site_h1": h1_txt,
            "site_html_lang": html_lang,
            "site_desc": desc,
            "has_monetization_signal": mon,
            "has_agency_signal": agency,
            "has_app_store": has_app_store,
            "has_play_store": has_play_store,
            "site_socials": socials,
        }
    except Exception:
        return empty


def enrich_candidates_sites_batch(
    candidates: Sequence[Mapping[str, Any]],
    *,
    fetch_sites: bool = True,
    cache_path: Path | None = DEFAULT_SITE_CACHE_PATH,
    site_fetcher: Callable[[str], Mapping[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Enrich all candidates with live homepage/pricing data and filter pure agencies."""
    items = [dict(r) for r in (candidates or ())]
    stats = {"site_fetched": 0, "site_cache_hits": 0, "agency_rejected": 0}
    if not items:
        return [], stats

    if fetch_sites:
        cache = _load_json_cache(cache_path, SITE_CACHE_TTL_SEC) if site_fetcher is None else {}
        fn = site_fetcher or fetch_deep_site_context
        url_to_data: dict[str, dict[str, Any]] = {}
        urls_to_fetch: list[str] = []
        for r in items:
            u = norm_url(str(r.get("url") or r.get("project_url") or "").strip())
            if not u.startswith(("http://", "https://")):
                continue
            if u in url_to_data:
                continue
            if u in cache:
                url_to_data[u] = {k: v for k, v in cache[u].items() if k != "cached_at"}
                stats["site_cache_hits"] += 1
            elif u not in urls_to_fetch:
                urls_to_fetch.append(u)

        if urls_to_fetch:
            with ThreadPoolExecutor(max_workers=min(10, len(urls_to_fetch))) as pool:
                for u, res in zip(urls_to_fetch, pool.map(fn, urls_to_fetch)):
                    rec = dict(res or {})
                    url_to_data[u] = rec
                    if rec.get("site_fetched"):
                        stats["site_fetched"] += 1
                    if site_fetcher is None:
                        cache[u] = {**rec, "cached_at": time.time()}
            if site_fetcher is None:
                _save_json_cache(cache_path, cache)

        for r in items:
            u = norm_url(str(r.get("url") or r.get("project_url") or "").strip())
            if u in url_to_data:
                r.update(url_to_data[u])

    survivors: list[dict[str, Any]] = []
    for r in items:
        is_pure_agency = (
            bool(r.get("has_agency_signal"))
            and not bool(r.get("has_monetization_signal"))
            and not bool(r.get("has_app_store"))
            and not bool(r.get("has_play_store"))
        )
        if is_pure_agency:
            stats["agency_rejected"] += 1
            continue
        r["bio_clean"] = strip_internal_crm_annotations(str(r.get("note") or r.get("bio") or ""))
        r["lang"] = detect_reengage_language(r)
        r["verified_first_name"] = resolve_verified_first_name(r)
        # Build rich clean profile string for Decision 2 & downstream audit
        rich_parts = [
            r["bio_clean"],
            str(r.get("tg_bio") or ""),
            str(r.get("tg_personal_channel_title") or ""),
            str(r.get("tg_personal_channel_about") or ""),
            str(r.get("site_title") or ""),
            str(r.get("site_h1") or ""),
            str(r.get("site_desc") or ""),
        ]
        if r.get("has_app_store") or r.get("has_play_store"):
            rich_parts.append("Mobile consumer app on App Store / Google Play")
        r["bio"] = " | ".join(p.strip() for p in rich_parts if p and p.strip())[:700]
        survivors.append(r)
    return survivors, stats


def load_norepliable_tg_leads(
    conn,
    *,
    include_campaign_5: bool = False,
    unread_only: bool = False,
) -> list[dict[str, Any]]:
    """Collect active TG-reachable CRM leads with zero incoming replies across campaigns."""
    leads = search_leads(conn)
    campaigns = list_campaigns(conn, include_recipients=True)

    rec_by_lead: dict[int, list[dict[str, Any]]] = {}
    running_camp_ids = {
        int(c["id"])
        for c in campaigns
        if str(c.get("status") or "").strip().lower() == "running"
    }
    for camp in campaigns:
        cid = int(camp["id"])
        cname = str(camp.get("name") or "")
        for r in camp.get("recipients") or []:
            lid = int(r.get("lead_id") or 0)
            if not lid:
                continue
            rec_by_lead.setdefault(lid, []).append(
                {
                    "campaign_id": cid,
                    "campaign_name": cname,
                    "status": str(r.get("status") or "").lower(),
                    "current_step": int(r.get("current_step") or 0),
                    "read_at": r.get("read_at"),
                    "account_username": r.get("sent_account_username") or r.get("account_username") or "",
                    "account_id": r.get("account_id"),
                }
            )

    out: list[dict[str, Any]] = []
    for raw in leads:
        lid = int(raw["id"])
        st = str(raw.get("status") or "").strip().lower()
        if st in ("won", "lost", "disqualified"):
            continue
        uname = str(raw.get("username") or "").strip().lstrip("@")
        if not uname or uname.lower().endswith("bot"):
            continue
        niche = str(raw.get("niche") or "")
        company = str(raw.get("company") or "")
        note = str(raw.get("note") or "")
        if _OFM_MARKER_RE.search(f"{niche}\n{company}\n{note}"):
            continue
        if int(raw.get("incoming_count") or 0) > 0:
            continue
        if str(raw.get("read_status") or "").strip().lower() == "replied":
            continue

        recs = rec_by_lead.get(lid) or []
        if any(r["status"] == "replied" for r in recs):
            continue
        if any(
            r["campaign_id"] in running_camp_ids and r["status"] in ("pending", "in_progress")
            for r in recs
        ):
            continue

        bio_clean = strip_internal_crm_annotations(note)
        if deterministic_b2c_audit_reject_reason(
            {
                "name": raw.get("name"),
                "username": uname,
                "bio": bio_clean or note,
                "company": company,
                "project": company,
                "url": raw.get("url"),
                "niche": niche,
            }
        ):
            continue

        sent_recs = [
            r
            for r in recs
            if r["current_step"] > 0 or r["status"] in ("completed", "in_progress")
        ]
        if not sent_recs:
            if unread_only:
                continue
            bucket = "never_contacted"
        else:
            only_c5 = all(r["campaign_id"] == 5 for r in sent_recs)
            any_read = (
                str(raw.get("read_status") or "").strip().lower() == "read"
                or bool(raw.get("last_message_is_read"))
                or any(bool(r.get("read_at")) for r in sent_recs)
            )
            if only_c5:
                if not include_campaign_5:
                    continue
                if unread_only and any_read:
                    continue
                bucket = "campaign5_completed"
            elif any_read:
                if unread_only:
                    continue
                bucket = "read_no_reply"
            else:
                bucket = "unread_no_reply"

        prior_accounts = sorted(
            {
                str(r.get("account_username") or r.get("account_id") or "").strip()
                for r in sent_recs
                if str(r.get("account_username") or r.get("account_id") or "").strip()
            }
        )
        row_obj: dict[str, Any] = {
            "lead_id": lid,
            "id": lid,
            "telegram_user_id": raw.get("telegram_user_id"),
            "username": uname,
            "name": str(raw.get("name") or "").strip(),
            "company": company,
            "project": company,
            "niche": niche,
            "category": niche,
            "url": str(raw.get("url") or "").strip(),
            "project_url": str(raw.get("url") or "").strip(),
            "note": note,
            "bio": bio_clean or f"{raw.get('name') or ''} {company}".strip(),
            "bio_clean": bio_clean,
            "source": str(raw.get("lead_source") or raw.get("source") or "crm"),
            "reengage_bucket": bucket,
            "prior_accounts": prior_accounts,
        }
        row_obj["lang"] = detect_reengage_language(row_obj)
        row_obj["verified_first_name"] = resolve_verified_first_name(row_obj)
        out.append(row_obj)
    return out


def _sniper_violation_for_row(row: Mapping[str, Any], *, segment: str = "whale") -> str:
    """Run CRM's canonical Sniper ICP + whale guard so staging never fails preview_outreach_batch."""
    return (
        sniper_lead_violation_reason(
            name=str(row.get("verified_first_name") or row.get("name") or ""),
            company=str(row.get("company") or row.get("project") or ""),
            niche=str(row.get("niche") or row.get("category") or ""),
            note=f"{row.get('bio') or ''}\n{row.get('note') or ''}".strip(),
            url=str(row.get("url") or row.get("project_url") or ""),
            lead_source=str(row.get("source") or ""),
            segment=segment,
        )
        or _whale_icp_guard_reason(
            {
                "company": row.get("company") or row.get("project"),
                "website": row.get("url") or row.get("project_url"),
                "category": row.get("niche") or row.get("category"),
                "note": row.get("bio") or row.get("note"),
                "lead_note": row.get("note"),
            },
            {"segment": segment},
        )
    )


def select_and_rank_reengage_finalists(
    candidates: Sequence[Mapping[str, Any]],
    *,
    use_decision2: bool = True,
    min_tier: float = 2.5,
    top_pct: float = 20.0,
    max_finalists: int = 80,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Pre-filter via deterministic + Gemini Decision 2 and keep top ranked B2C finalists."""
    clean: list[dict[str, Any]] = []
    stats = {"input": len(candidates or ()), "deterministic_rejected": 0, "decision2_dropped": 0, "finalists": 0}
    for raw in candidates or ():
        if not isinstance(raw, Mapping):
            continue
        r = dict(raw)
        if _OFM_MARKER_RE.search(f"{r.get('niche', '')}\n{r.get('company', '')}\n{r.get('bio', '')}"):
            stats["deterministic_rejected"] += 1
            continue
        if deterministic_b2c_audit_reject_reason(r):
            stats["deterministic_rejected"] += 1
            continue
        if _sniper_violation_for_row(r):
            stats["deterministic_rejected"] += 1
            continue
        clean.append(r)

    if not clean:
        return [], stats

    if use_decision2 and is_gemini_decision_configured():
        d2_kept, d2_drop, d2_st = filter_b2c_leads_batch(clean, mode="audit")
        stats["decision2_dropped"] += len(d2_drop)
        stats["decision2_tokens"] = int(d2_st.get("input_tokens") or 0)
        survivors = []
        for r in d2_kept:
            if not r.get("decision2_error") and float(r.get("decision2_tier") or 0.0) < float(min_tier):
                stats["decision2_dropped"] += 1
                continue
            survivors.append(r)
    else:
        survivors = []
        for r in clean:
            if "decision2_tier" in r and float(r.get("decision2_tier") or 0.0) < float(min_tier):
                stats["decision2_dropped"] += 1
                continue
            survivors.append(r)

    survivors.sort(
        key=lambda r: (
            float(r.get("decision2_tier") or 0.0),
            float(r.get("decision2_b2c_prob") or 0.0),
            1 if r.get("site_fetched") and r.get("has_monetization_signal") else 0,
            1 if str(r.get("url") or r.get("project_url") or "").strip() else 0,
            1 if r.get("reengage_bucket") == "unread_no_reply" else 0,
        ),
        reverse=True,
    )

    pct_val = max(1.0, min(100.0, float(top_pct or 20.0)))
    limit_by_pct = max(1, math.ceil(len(survivors) * (pct_val / 100.0)))
    cap = max(0, int(max_finalists or 0))
    target_n = min(limit_by_pct, cap) if cap > 0 else limit_by_pct
    finalists = survivors[:target_n]
    stats["finalists"] = len(finalists)
    return finalists, stats


def _enforce_greeting_name_guard(
    text: str,
    verified_first_name: str,
    *,
    lang: str,
    company: str = "",
) -> str:
    """Guarantee greeting only uses `verified_first_name`, or neutral greeting if none is verified."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return cleaned
    brand_words = {w.lower() for w in re.findall(r"[a-zа-яё0-9]+", str(company or ""))}

    def _is_non_name(tok: str) -> bool:
        low = tok.lower()
        return low in _NEUTRAL_GREETING_WORDS or low in brand_words

    m1 = _OPENING_GREETING_NAME_RE.match(cleaned)
    if m1:
        greet_word, sep, name_tok, trailing = m1.groups()
        if not _is_non_name(name_tok):
            if not verified_first_name:
                rest = cleaned[m1.end():].lstrip(" ,!")
                neutral = "Здравствуйте!" if lang == "ru" else "Hey!"
                return f"{neutral} {rest}".strip() if rest else neutral
            if not _names_match(name_tok, verified_first_name):
                return f"{greet_word}{sep}{verified_first_name}{trailing}{cleaned[m1.end():]}"

    m2 = _NAME_FIRST_GREETING_RE.match(cleaned)
    if m2:
        name_tok, greet_word = m2.groups()
        if not _is_non_name(name_tok):
            if not verified_first_name:
                rest = cleaned[m2.end():].lstrip(" ,!—-")
                neutral = "Здравствуйте!" if lang == "ru" else "Hey!"
                return f"{neutral} {rest}".strip() if rest else neutral
            if not _names_match(name_tok, verified_first_name):
                return f"{verified_first_name}, {greet_word}{cleaned[m2.end():]}"

    return cleaned


def _fallback_personal_dm(row: Mapping[str, Any], *, lang: str) -> str:
    first_name = str(row.get("verified_first_name") or resolve_verified_first_name(row)).strip()
    brand = str(row.get("company") or row.get("project") or row.get("url") or "").strip()
    if lang == "ru":
        greet = f"{first_name}, здравствуйте!" if first_name else "Здравствуйте!"
        ref = f"по {brand}" if brand else "по вашему продукту"
        return (
            f"{greet} Кратко закидываю без лишних предысторий — в SoftUGC мы делаем массовую AI UGC "
            f"органику для B2C-проектов (183.5M просмотров за 90 дней на нашей собственной сетке Reels/TikTok/Shorts, "
            f"без съёмок и 13–40x дешевле клипперов). Если актуально затестить 3 бесплатных демо-ролика {ref}, скину сюда."
        )
    greet = f"Hey {first_name}," if first_name else "Hey!"
    ref = f"for {brand}" if brand else "for your product"
    return (
        f"{greet} keeping this super brief — we run SoftUGC, an owned short-form AI UGC network "
        f"(183.5M organic views in 90 days across TikTok/Reels/Shorts, zero physical shoots, 13-40x cheaper than clippers). "
        f"Happy to drop 3 custom demo reels {ref} if you want to test a fresh acquisition angle."
    )


def _call_claude_messages(prompt_text: str, *, system_text: str, timeout: float = 30.0) -> str:
    kie_key = (os.getenv("KIE_API_KEY") or "").strip()
    if kie_key:
        resp = requests.post(
            os.getenv("KIE_CLAUDE_URL", "https://api.kie.ai/claude/v1/messages"),
            headers={
                "Authorization": f"Bearer {kie_key}",
                "x-api-key": kie_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            json={
                "model": os.getenv("CLAUDE_COPY_MODEL", "claude-sonnet-5-5"),
                "max_tokens": 1000,
                "system": system_text,
                "messages": [{"role": "user", "content": prompt_text}],
            },
            timeout=float(timeout),
        )
        resp.raise_for_status()
        data = resp.json()
        blocks = data.get("content") or []
        if isinstance(blocks, list) and blocks and isinstance(blocks[0], Mapping):
            txt = str(blocks[0].get("text") or "").strip()
            if txt:
                return txt
        choices = data.get("choices") or []
        if isinstance(choices, list) and choices:
            return str((choices[0].get("message") or {}).get("content") or "").strip()

    api_key, base_url = relay_endpoint()
    if not api_key:
        raise RuntimeError("Neither KIE_API_KEY nor RELAYFAST_API_KEY/LLM_API_KEY is set for Claude personalization")
    last_exc: Exception | None = None
    for mdl in ("claude-sonnet-5-5", "claude-sonnet-5", "claude-sonnet-4-6"):
        try:
            resp = requests.post(
                completions_url(mdl, base_url),
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": mdl,
                    "max_tokens": 1000,
                    "temperature": 0.4,
                    "messages": [
                        {"role": "system", "content": system_text},
                        {"role": "user", "content": prompt_text},
                    ],
                },
                timeout=float(timeout),
            )
            resp.raise_for_status()
            data = resp.json()
            choices = data.get("choices") or []
            if choices and isinstance(choices[0], Mapping):
                txt = str((choices[0].get("message") or {}).get("content") or "").strip()
                if txt:
                    return txt
        except Exception as exc:
            last_exc = exc
            continue
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("Claude completion returned empty text")


def _is_complete_dm(text: str) -> bool:
    """Ensure LLM output was not cut off mid-sentence and passes copy invariants."""
    s = str(text or "").strip()
    if len(s) < 50:
        return False
    if s[-1] not in ".!?)»":
        return False
    if _FORBIDDEN_COPY_RE.search(s):
        return False
    return "softugc" in s.lower()


def generate_super_personal_dm_claude(
    row: Mapping[str, Any],
    *,
    site_desc: str = "",
    llm_fn: Callable[[str, str], str] | None = None,
) -> str:
    """Generate a hyper-personalized 2-3 sentence SoftUGC Telegram DM via Claude only."""
    lang = "ru" if str(row.get("lang") or detect_reengage_language(row)).lower() == "ru" else "en"
    verified_first_name = str(row.get("verified_first_name") or resolve_verified_first_name(row)).strip()
    if verified_first_name:
        if lang == "ru" and not _CYRILLIC_RE.search(verified_first_name):
            greeting_rule = (
                f"1) Address the verified founder name '{verified_first_name}' — write its natural Russian Cyrillic form "
                f"if unambiguous (e.g. Ilia -> Илья, Dmitry -> Дмитрий) or greet neutrally with 'Здравствуйте!'. "
                "NEVER mix a Latin first name into Russian prose and NEVER invent a different person's name. "
            )
        else:
            greeting_rule = (
                f"1) Address ONLY the exact verified first name '{verified_first_name}' — NEVER substitute, guess, or recall any other person's name. "
            )
    else:
        greeting_rule = (
            "1) NO person first name is verified — begin cleanly with a neutral greeting ('Здравствуйте!' in Russian, 'Hey!' in English). "
            "NEVER guess or invent a person's name. "
        )
    system_prompt = (
        "You write sharp, complete, 2-3 sentence Telegram re-engagement DMs on behalf of SoftUGC "
        "(AI short-form UGC on an owned TikTok/Reels/Shorts network: 183.5M views in 90 days, "
        "1,500+ reels/mo, zero shoots, 13-40x cheaper than standard clippers). "
        "Rules: "
        + greeting_rule
        + "2) Reference concrete details from the founder's product/brand/site/TG bio/app naturally without sounding robotic. "
        "3) NEVER mention any legacy/old agency name, OFM, OnlyFans, or generic clichés. "
        "4) Include the brand name SoftUGC once. "
        "5) Write strictly in " + ("Russian (Вы/нейтрально-уважительно)" if lang == "ru" else "English") + ". "
        "6) End with a complete sentence offering 3 tailored demo reels (ending cleanly with '.' or '?'). Return ONLY the complete DM text."
    )
    clean_bio = str(row.get("bio_clean") or strip_internal_crm_annotations(str(row.get("note") or "")))
    payload = {
        "language": lang,
        "verified_first_name": verified_first_name,
        "company": str(row.get("company") or row.get("project") or "")[:100],
        "url": str(row.get("url") or row.get("project_url") or "")[:180],
        "site_title": str(row.get("site_title") or "")[:140],
        "site_summary": str(site_desc or row.get("site_desc") or "")[:260],
        "tg_bio": str(row.get("tg_bio") or "")[:220],
        "tg_channel": str(row.get("tg_personal_channel_title") or "")[:120],
        "has_mobile_app": bool(row.get("has_app_store") or row.get("has_play_store")),
        "founder_bio": clean_bio[:240],
    }
    user_prompt = json.dumps(payload, ensure_ascii=False)
    for _attempt in range(2):
        try:
            raw = llm_fn(user_prompt, system_prompt) if llm_fn is not None else _call_claude_messages(user_prompt, system_text=system_prompt)
            cleaned = str(raw or "").strip().strip('"').strip()
            cleaned = _enforce_greeting_name_guard(
                cleaned,
                verified_first_name,
                lang=lang,
                company=str(row.get("company") or row.get("project") or ""),
            )
            if _is_complete_dm(cleaned):
                return cleaned
        except Exception as exc:
            print(f"[reengage_super_personal] Claude fallback for @{row.get('username')}: {exc}", file=sys.stderr)
            break
    return _fallback_personal_dm(row, lang=lang)


def enrich_and_personalize_finalists(
    finalists: Sequence[Mapping[str, Any]],
    *,
    fetch_sites: bool = True,
    llm_fn: Callable[[str, str], str] | None = None,
) -> list[dict[str, Any]]:
    """Personalize finalists with verified language/name and live site context."""
    items = [dict(r) for r in finalists]
    if fetch_sites:
        need_site = [r for r in items if not r.get("site_fetched") and str(r.get("url") or r.get("project_url") or "").startswith(("http://", "https://"))]
        if need_site:
            enriched_sites, _ = enrich_candidates_sites_batch(need_site, fetch_sites=True)
            by_id = {int(r["lead_id"]): r for r in enriched_sites if r.get("lead_id") is not None}
            for r in items:
                lid = r.get("lead_id")
                if lid is not None and int(lid) in by_id:
                    r.update(by_id[int(lid)])

    for r in items:
        r["lang"] = detect_reengage_language(r)
        r["verified_first_name"] = resolve_verified_first_name(r)
        sdesc = str(r.get("site_desc") or "").strip()
        r["step1_text"] = generate_super_personal_dm_claude(r, site_desc=sdesc, llm_fn=llm_fn)
    return items


def stage_paused_reengage_campaigns(conn, finalists: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Enroll personalized finalists into PAUSED RU/EN campaigns and run Rule 5 preview."""
    by_lang: dict[str, list[dict[str, Any]]] = {"en": [], "ru": []}
    for r in finalists:
        lang = "ru" if str(r.get("lang") or "").lower() == "ru" else "en"
        by_lang[lang].append(dict(r))

    existing_camps = {str(c.get("name") or ""): c for c in list_campaigns(conn, include_recipients=False)}
    now = utc_now()
    results: dict[str, Any] = {}

    for lang, rows in by_lang.items():
        if not rows:
            continue
        cname = REENGAGE_CAMPAIGN_RU if lang == "ru" else REENGAGE_CAMPAIGN_EN
        camp = existing_camps.get(cname)
        if camp is None:
            camp = create_campaign(
                conn,
                name=cname,
                daily_limit=15,
                steps=[{"step_order": 1, "delay_hours": 0, "template_text": "{step1_text}"}],
                status="paused",
                segment="whale",
                language=lang,
                copy_profile="default",
            )
        cid = int(camp["id"])
        # Always enforce paused state on re-engagement campaigns until human approves preview.
        conn.execute(
            "UPDATE campaigns SET status = 'paused', updated_at = ? WHERE id = ?",
            (now, cid),
        )
        existing_rec = conn.execute(
            """
            SELECT id, lead_id, username, status, current_step, name, company, category, note, website
            FROM campaign_recipients
            WHERE campaign_id = ?
            """,
            (cid,),
        ).fetchall()
        seen_lids: set[int] = set()
        seen_unames: set[str] = set()
        purged = 0
        for rec_row in existing_rec:
            is_unstaged_pending = (
                str(rec_row["status"] or "").lower() == "pending"
                and int(rec_row["current_step"] or 0) == 0
            )
            if is_unstaged_pending and _sniper_violation_for_row(
                {
                    "name": rec_row["name"],
                    "company": rec_row["company"],
                    "category": rec_row["category"],
                    "niche": rec_row["category"],
                    "note": rec_row["note"],
                    "bio": rec_row["note"],
                    "url": rec_row["website"],
                }
            ):
                conn.execute("DELETE FROM campaign_recipients WHERE id = ?", (int(rec_row["id"]),))
                purged += 1
                continue
            if rec_row["lead_id"]:
                seen_lids.add(int(rec_row["lead_id"]))
            if rec_row["username"]:
                seen_unames.add(str(rec_row["username"]).strip().lstrip("@").lower())

        inserted = 0
        for row in rows:
            if _sniper_violation_for_row(row):
                continue
            lid = int(row["lead_id"])
            uname = str(row.get("username") or "").strip().lstrip("@")
            if lid in seen_lids or uname.lower() in seen_unames:
                continue
            tg_id = row.get("telegram_user_id")
            if tg_id is None:
                tg_id = 900000 + lid
            conn.execute(
                """
                INSERT INTO campaign_recipients (
                    campaign_id, lead_id, telegram_user_id, username, name,
                    company, note, website, category, step1_text,
                    current_step, status, last_sent_at, error_text, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'pending', NULL, NULL, ?, ?)
                """,
                (
                    cid,
                    lid,
                    int(tg_id),
                    uname,
                    str(row.get("verified_first_name") or row.get("name") or uname),
                    str(row.get("company") or row.get("project") or "") or None,
                    str(row.get("bio") or row.get("note") or "") or None,
                    str(row.get("url") or row.get("project_url") or "") or None,
                    str(row.get("niche") or row.get("category") or "") or None,
                    str(row.get("step1_text") or ""),
                    now,
                    now,
                ),
            )
            seen_lids.add(lid)
            seen_unames.add(uname.lower())
            inserted += 1
        conn.commit()
        preview = preview_outreach_batch(conn, cid)
        results[lang] = {
            "campaign_id": cid,
            "campaign_name": cname,
            "status": "paused",
            "inserted": inserted,
            "purged": purged,
            "total_recipients": len(seen_lids),
            "preview_ok": bool(preview.get("ok")),
            "forbidden_pattern_count": int(preview.get("forbidden_pattern_count") or 0),
        }
    return results


def _slice_top_finalists(
    survivors: Sequence[Mapping[str, Any]],
    *,
    top_pct: float,
    max_finalists: int,
) -> list[dict[str, Any]]:
    items = [dict(r) for r in survivors]
    items.sort(
        key=lambda r: (
            float(r.get("decision2_tier") or 0.0),
            float(r.get("decision2_b2c_prob") or 0.0),
            1 if r.get("site_fetched") and r.get("has_monetization_signal") else 0,
            1 if str(r.get("url") or r.get("project_url") or "").strip() else 0,
            1 if r.get("reengage_bucket") == "unread_no_reply" else 0,
        ),
        reverse=True,
    )
    if not items:
        return []
    pct_val = max(1.0, min(100.0, float(top_pct or 20.0)))
    limit_by_pct = max(1, math.ceil(len(items) * (pct_val / 100.0)))
    cap = max(0, int(max_finalists or 0))
    target_n = min(limit_by_pct, cap) if cap > 0 else limit_by_pct
    return items[:target_n]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Super-personalized B2C re-engagement pipeline")
    mode_grp = ap.add_mutually_exclusive_group()
    mode_grp.add_argument("--dry-run", action="store_true", default=True, help="Preview finalists without writing CRM (default)")
    mode_grp.add_argument("--apply", action="store_true", help="Stage PAUSED campaigns + recipients in CRM DB")
    ap.add_argument("--unread-only", action="store_true")
    ap.add_argument("--include-campaign-5", action="store_true")
    ap.add_argument("--require-online", action="store_true", help="Require verified live CRM TG online recency")
    ap.add_argument("--no-tg-enrich", action="store_true", help="Skip both t.me web probe and CRM live profile check")
    ap.add_argument("--max-online-days", type=int, default=7)
    ap.add_argument("--top-pct", type=float, default=20.0)
    ap.add_argument("--min-tier", type=float, default=2.5)
    ap.add_argument("--max-finalists", type=int, default=80)
    ap.add_argument("--no-decision2", action="store_true")
    ap.add_argument("--no-site-fetch", action="store_true")
    ap.add_argument("--output", default="data/leadgen_state/reengage_super_personal_preview.jsonl")
    args = ap.parse_args(argv)

    conn = connect()
    candidates = load_norepliable_tg_leads(
        conn,
        include_campaign_5=bool(args.include_campaign_5),
        unread_only=bool(args.unread_only),
    )
    tme_stats: dict[str, int] = {}
    if not args.no_tg_enrich:
        candidates, tme_stats = enrich_candidates_tme_web(candidates)

    candidates, site_stats = enrich_candidates_sites_batch(
        candidates,
        fetch_sites=(not args.no_site_fetch),
    )

    defer_cut = not args.no_tg_enrich
    finalists, stats = select_and_rank_reengage_finalists(
        candidates,
        use_decision2=(not args.no_decision2),
        min_tier=float(args.min_tier),
        top_pct=(100.0 if defer_cut else float(args.top_pct)),
        max_finalists=(0 if defer_cut else int(args.max_finalists)),
    )

    crm_stats: dict[str, int] = {}
    if not args.no_tg_enrich and finalists:
        finalists, crm_stats = enrich_candidates_crm_live_profile(
            finalists,
            require_online=bool(args.require_online),
            max_online_days=int(args.max_online_days),
        )
        finalists = _slice_top_finalists(
            finalists,
            top_pct=float(args.top_pct),
            max_finalists=int(args.max_finalists),
        )
        stats["finalists"] = len(finalists)

    stats.update(tme_stats)
    stats.update(site_stats)
    stats.update(crm_stats)

    enriched = enrich_and_personalize_finalists(finalists, fetch_sites=False)

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_name(f".{out_path.name}.tmp.{os.getpid()}")
    tmp_out.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in enriched) + ("\n" if enriched else ""),
        encoding="utf-8",
    )
    tmp_out.replace(out_path)

    staged = stage_paused_reengage_campaigns(conn, enriched) if args.apply else None
    ru_samples = [r for r in enriched if r.get("lang") == "ru"][:5]
    en_samples = [r for r in enriched if r.get("lang") == "en"][:5]
    summary = {
        "mode": "apply" if args.apply else "dry_run",
        "stats": stats,
        "ru_finalists": sum(1 for r in enriched if r.get("lang") == "ru"),
        "en_finalists": sum(1 for r in enriched if r.get("lang") == "en"),
        "output": str(out_path),
        "staged": staged,
        "ru_samples": [{"username": r["username"], "company": r["company"], "verified_name": r.get("verified_first_name", ""), "last_seen": r.get("tg_last_seen_bucket", ""), "step1_text": r["step1_text"]} for r in ru_samples],
        "en_samples": [{"username": r["username"], "company": r["company"], "verified_name": r.get("verified_first_name", ""), "last_seen": r.get("tg_last_seen_bucket", ""), "step1_text": r["step1_text"]} for r in en_samples],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
