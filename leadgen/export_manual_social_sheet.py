#!/usr/bin/env python3
"""Export strictly ICP-verified untouched X, WhatsApp, and Instagram leads to Google Sheets.

Pipeline:
1. Load untouched non-OFM leads from CRM SQLite DB + optional `direct_x_leads.jsonl`.
2. Deterministic gate: drop OFM/adult, agencies/recruiters, megacorps, AI-UGC competitors,
   excluded clients (`@Dangerousmictor3000` / `Olympost`), and malformed contacts.
3. Deduplicate to 1 best contact per brand/company (`WA Non-US` > `X` > `Instagram` > `WA US +1`).
4. LLM ICP verification batch (`leadgen.relay_route.chat_with_model`): verify each lead is a
   genuine addressable SoftUGC buyer (D2C/eCom, Consumer App/SaaS, Prop/Fintech, Web3), assign
   Tier-1/Tier-2, write crisp Russian ICP rationale, and craft humanized SoftUGC 1st touch DM.
5. Write ONLY to dedicated tab `X + WA + IG (Ручной)` in Google Sheet `1Z4KwmUMNuA9Q562y3Vvxa40AFcqGaMyAXAqr7QlbmOQ`.
"""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import ssl
import subprocess
import sys
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from leadgen.outreach_copy import (
    has_needy_language,
    humanize_outreach_copy,
    sanitize_copy_text,
)
from leadgen.relay_route import chat_with_model
from leadgen.social_freshness import (
    DEFAULT_MAX_POST_AGE_DAYS,
    _extract_row_social_target,
    check_social_freshness,
    filter_fresh_social_rows,
)
from leadgen.supply_side import is_non_icp_agency_or_megacorp, is_supply_side
from leadgen.treg_enrich import domain_of

logger = logging.getLogger(__name__)

DEFAULT_SHEET_ID = "1Z4KwmUMNuA9Q562y3Vvxa40AFcqGaMyAXAqr7QlbmOQ"
DEFAULT_TAB_NAME = "Лиды — Аутрич"
SUMMARY_TAB_NAME = "Сводка"
GSHEETS_TOKEN_BIN = "/Users/timofei/.local/bin/gsheets-token"

OUTREACH_STATUSES = (
    "Не писал",
    "Написал",
    "Жду ответа",
    "Ответил",
    "Созвон назначен",
    "Отказ",
    "Не ЦА",
)

SHEET_HEADERS = [
    "✓",
    "Статус",
    "Аутричер",
    "Дата контакта",
    "Заметка",
    "Канал",
    "Приоритет",
    "Гео",
    "Категория",
    "Бренд / Компания",
    "ЛПР / Роль",
    "Контакт (клик)",
    "Сайт",
    "Почему ЦА (кратко)",
    "Готовое 1-е сообщение (SoftUGC)",
    "Источник",
]

_EXCLUDED_CLIENTS_RE = re.compile(r"(?:dangerousmictor3000|olympost)", re.I)
_X_NOISE_PATHS = frozenset({"home", "search", "explore", "i", "share", "intent", "hashtag", "compose", "login", "signup"})
_IG_NOISE_PATHS = frozenset({"p", "reel", "reels", "explore", "stories", "accounts", "directory", "tv", "about"})
_ROLE_EMAIL_PREFIXES = frozenset({"info", "hello", "hi", "support", "contact", "sales", "team", "admin", "help", "care", "office", "cs", "bonjour", "online"})
_GCC_PREFIXES = ("+971", "+966", "+965", "+968", "+974", "+973")
_EU_UK_PREFIXES = ("+44", "+49", "+33", "+31", "+34", "+39", "+46", "+41", "+420", "+48", "+43", "+32", "+351", "+45", "+47", "+358", "+353")

_CHANNEL_SORT_ORDER = {
    "WA (Non-US)": 0,
    "X": 1,
    "Instagram": 2,
    "WA (US +1)": 3,
}

_VALID_LLM_CATEGORIES = {
    "D2C / E-com",
    "GCC D2C",
    "Consumer App / SaaS",
    "Prop / Trading / Fintech",
    "Web3 / Crypto",
}


def _clean_str(val: Any) -> str:
    return " ".join(str(val or "").split()).strip()


def _parse_secondary_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    text = str(raw or "").strip()
    if not text or text in ("{}", "null", "None"):
        return {}
    try:
        parsed = json.loads(text)
        return dict(parsed) if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def normalize_e164_phone(raw: Any) -> str:
    """Normalize phone or wa.me URL to +<digits> (10..15 digits), else ''."""
    s = str(raw or "").strip()
    if not s:
        return ""
    m_wa = re.search(r"wa\.me/(?:c/)?\+?(\d{7,15})", s, re.I)
    if m_wa:
        digits = m_wa.group(1)
    else:
        digits = re.sub(r"\D", "", s)
    if not (10 <= len(digits) <= 15):
        return ""
    if digits.startswith("00") and len(digits) >= 12:
        digits = digits[2:]
    return f"+{digits}"


def classify_phone_geo(phone: str) -> tuple[str, bool]:
    """Return `(geo_label, is_us_ca)` for normalized E.164 phone."""
    if not phone:
        return "Global", False
    if phone.startswith("+1"):
        return "US / CA", True
    if phone.startswith(_GCC_PREFIXES):
        return "GCC", False
    if phone.startswith(_EU_UK_PREFIXES):
        return "EU / UK", False
    return "Non-US", False


def normalize_x_url(raw: Any) -> str:
    """Extract canonical https://x.com/<handle> from profile or status URL, else ''."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.startswith("@"):
        cand = text[1:].strip()
        if re.fullmatch(r"[A-Za-z0-9_]{1,15}", cand) and cand.lower() not in _X_NOISE_PATHS:
            return f"https://x.com/{cand}"
        return ""
    if "://" not in text and "/" not in text and "." not in text:
        if re.fullmatch(r"[A-Za-z0-9_]{1,15}", text) and text.lower() not in _X_NOISE_PATHS:
            return f"https://x.com/{text}"
        return ""
    try:
        parsed = urllib.parse.urlparse(text if "://" in text else f"https://{text}")
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host not in {"x.com", "twitter.com", "mobile.twitter.com"}:
        return ""
    parts = [p for p in (parsed.path or "").split("/") if p]
    if not parts:
        return ""
    handle = parts[0].lstrip("@")
    if handle.lower() in _X_NOISE_PATHS or not re.fullmatch(r"[A-Za-z0-9_]{1,15}", handle):
        return ""
    return f"https://x.com/{handle}"


def normalize_instagram_url(raw: Any) -> str:
    """Extract canonical https://instagram.com/<handle> from profile URL, else ''."""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        parsed = urllib.parse.urlparse(text if "://" in text else f"https://{text}")
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host not in {"instagram.com", "instagr.am"}:
        return ""
    parts = [p for p in (parsed.path or "").split("/") if p]
    if not parts:
        return ""
    handle = parts[0].lstrip("@")
    if handle.lower() in _IG_NOISE_PATHS or not re.fullmatch(r"[A-Za-z0-9._]{2,32}", handle):
        return ""
    return f"https://instagram.com/{handle}"


def _role_rank(name_or_role: str, email: str) -> int:
    blob = f"{name_or_role} {email}".lower()
    if any(k in blob for k in ("founder", "co-founder", "ceo", "owner")):
        return 0
    if any(k in blob for k in ("cmo", "growth", "marketing", "head of", "vp ", "director")):
        return 1
    if email and "@" in email:
        local = email.split("@", 1)[0].lower()
        if local and local not in _ROLE_EMAIL_PREFIXES:
            return 2
    return 3


def _build_safe_fallback_first_touch(brand: str, category: str) -> str:
    b = _clean_str(brand) or "your brand"
    if category == "Consumer App / SaaS":
        hook = f"Saw {b} and your recent growth push. Paid user acquisition costs keep climbing as ad creatives fatigue."
    elif category == "Prop / Trading / Fintech":
        hook = f"Saw {b}. Paid promos spike signups briefly, while organic short-form compounds every week."
    elif category == "Web3 / Crypto":
        hook = f"Saw {b}. Paid KOL bursts fade quickly, while consistent daily short-form keeps new users coming in."
    else:
        hook = f"Saw {b}'s ads and product lineup. Paid CPMs keep climbing and creator shipping delays slow down creative testing."
    raw = (
        f"Hey,\n\n{hook}\n\n"
        f"We run SoftUGC: full-scale AI short-form video production on our owned account network "
        f"(183.5M views in 90 days, zero shoots, 13-40x cheaper than clippers). "
        f"Want to see 3 demo reels for {b}?"
    )
    return sanitize_copy_text(raw)


def _clean_llm_first_touch(raw_msg: str, brand: str, category: str) -> str:
    cleaned = sanitize_copy_text(raw_msg or "")
    if not cleaned or len(cleaned) < 40 or "creatoros" in cleaned.lower():
        return _build_safe_fallback_first_touch(brand, category)
    if "softugc" not in cleaned.lower():
        return _build_safe_fallback_first_touch(brand, category)
    if has_needy_language(cleaned):
        return _build_safe_fallback_first_touch(brand, category)
    if any(dash in cleaned for dash in ("—", "–", "--")):
        return _build_safe_fallback_first_touch(brand, category)
    return cleaned


def _optional_lead_select(lead_cols: set[str], alias: str, col: str) -> str:
    return f"{alias}.{col}" if col in lead_cols else f"NULL AS {col}"


def load_untouched_db_rows(db_path: str | Path) -> list[dict[str, Any]]:
    """Read untouched non-OFM leads with X, WhatsApp, or Instagram contacts from CRM SQLite."""
    p = Path(db_path)
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        lead_cols = {r[1] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
        dnc_filter = "AND COALESCE(l.do_not_contact, 0) = 0" if "do_not_contact" in lead_cols else ""
        opt_cols = ", ".join(
            _optional_lead_select(lead_cols, "l", col)
            for col in (
                "segment",
                "lead_source",
                "company",
                "name",
                "username",
                "company_domain",
                "url",
                "phone",
                "email",
                "niche",
                "description",
                "who_is_summary",
                "note",
                "manual_action_url",
                "secondary_contact_json",
                "created_at",
            )
        )
        last_contacted_filter = "AND l.last_contacted IS NULL" if "last_contacted" in lead_cols else ""
        rows = conn.execute(
            f"""
            SELECT l.id, l.status, {opt_cols}
            FROM leads l
            WHERE COALESCE(lower(l.segment), '') != 'ofm'
              AND COALESCE(lower(l.lead_source), '') NOT IN ('ofm_tg', 'ofm_groups')
              {dnc_filter}
              AND COALESCE(lower(l.status), 'new') NOT IN ('won', 'closed_won', 'talking', 'on_hold', 'call_scheduled')
              {last_contacted_filter}
              AND NOT EXISTS (
                  SELECT 1 FROM campaign_recipients cr
                  WHERE cr.lead_id = l.id AND cr.current_step > 0
              )
            ORDER BY l.created_at DESC, l.id DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def load_already_contacted_keys(db_path: str | Path) -> set[str]:
    """Return normalized company/domain/contact keys already contacted, active, won, or DNC in CRM."""
    p = Path(db_path)
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    keys: set[str] = set()
    try:
        lead_cols = {r[1] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
        dnc_where = "COALESCE(l.do_not_contact, 0) = 1 OR " if "do_not_contact" in lead_cols else ""
        last_contacted_where = "l.last_contacted IS NOT NULL OR " if "last_contacted" in lead_cols else ""
        opt_cols = ", ".join(
            _optional_lead_select(lead_cols, "l", col)
            for col in ("company", "company_domain", "url", "phone", "manual_action_url", "secondary_contact_json")
        )
        rows = conn.execute(
            f"""
            SELECT {opt_cols}
            FROM leads l
            WHERE {dnc_where}
                  {last_contacted_where}
                  COALESCE(lower(l.status), '') IN ('won', 'closed_won', 'talking', 'on_hold', 'call_scheduled')
               OR EXISTS (
                   SELECT 1 FROM campaign_recipients cr
                   WHERE cr.lead_id = l.id AND cr.current_step > 0
               )
            """
        ).fetchall()
        for r in rows:
            dom = _clean_str(r["company_domain"]).lower()
            if dom:
                keys.add(dom)
            comp = _clean_str(r["company"])
            if comp:
                comp_norm = re.sub(r"[^a-z0-9]+", "", comp.casefold())
                if len(comp_norm) >= 3:
                    keys.add(comp_norm)
            contacts = _extract_contacts_from_row(dict(r))
            for k in ("x_url", "ig_url", "wa_url"):
                if contacts[k]:
                    keys.add(contacts[k].lower())
        return keys
    finally:
        conn.close()


def load_direct_x_jsonl_rows(jsonl_path: str | Path) -> list[dict[str, Any]]:
    """Load rows from direct_x_leads.jsonl if the file exists."""
    p = Path(jsonl_path)
    if not p.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _extract_contacts_from_row(row: Mapping[str, Any]) -> dict[str, str]:
    sec = _parse_secondary_json(row.get("secondary_contact_json"))
    x_url = ""
    ig_url = ""
    wa_phone = ""

    x_candidates = [
        row.get("founder_x"),
        row.get("x_url"),
        row.get("twitter_url"),
        row.get("x_handle"),
        row.get("twitter_handle"),
        row.get("manual_action_url"),
        row.get("url"),
        sec.get("founder_x"),
        sec.get("x_url"),
        sec.get("twitter"),
    ]
    for lnk in row.get("links") or []:
        x_candidates.append(lnk)
    for cand in x_candidates:
        xu = normalize_x_url(cand)
        if xu:
            x_url = xu
            break

    ig_candidates = [
        row.get("instagram_url"),
        row.get("instagram_handle"),
        row.get("instagram"),
        row.get("manual_action_url"),
        row.get("url"),
        sec.get("instagram_url"),
        sec.get("instagram"),
    ]
    for lnk in row.get("links") or []:
        ig_candidates.append(lnk)
    for cand in ig_candidates:
        igu = normalize_instagram_url(cand)
        if igu:
            ig_url = igu
            break

    wa_candidates = [
        row.get("whatsapp"),
        row.get("wa_url"),
        row.get("manual_action_url"),
        row.get("phone"),
        row.get("mobile_phone"),
        sec.get("phone"),
        sec.get("whatsapp"),
    ]
    for cand in wa_candidates:
        ph = normalize_e164_phone(cand)
        if ph:
            wa_phone = ph
            break

    return {
        "x_url": x_url,
        "ig_url": ig_url,
        "wa_phone": wa_phone,
        "wa_url": f"https://wa.me/{wa_phone.lstrip('+')}" if wa_phone else "",
    }


def deterministic_icp_filter(
    db_rows: Sequence[Mapping[str, Any]],
    jsonl_rows: Sequence[Mapping[str, Any]] = (),
    *,
    exclude_keys: set[str] | frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Filter, normalize, and deduplicate X/WA/IG candidates with strict deterministic ICP checks."""
    stats: Counter[str] = Counter()
    all_raw: list[tuple[str, Mapping[str, Any]]] = [("db", r) for r in db_rows] + [
        ("direct_x_jsonl", r) for r in jsonl_rows
    ]
    stats["raw_input"] = len(all_raw)

    candidates: list[dict[str, Any]] = []
    for origin, row in all_raw:
        company = _clean_str(row.get("company") or row.get("project") or row.get("name"))
        person_name = _clean_str(row.get("founder_name") or row.get("name"))
        if person_name.casefold() == company.casefold():
            person_name = ""
        username = _clean_str(row.get("username") or row.get("telegram_username")).lstrip("@")
        email = _clean_str(row.get("work_email") or row.get("email"))
        site_raw = _clean_str(row.get("company_domain") or row.get("project_url") or row.get("website") or row.get("url"))
        dom = _clean_str(row.get("company_domain")) or (domain_of(site_raw) if site_raw else "")
        source = _clean_str(row.get("lead_source") or row.get("source") or origin)
        segment = _clean_str(row.get("segment")).lower()
        desc = _clean_str(
            row.get("description") or row.get("who_is_summary") or row.get("what_they_do") or row.get("their_angle") or row.get("note")
        )
        niche = _clean_str(row.get("niche") or row.get("category"))
        sec = _parse_secondary_json(row.get("secondary_contact_json"))
        role = _clean_str(row.get("role") or sec.get("role"))

        contacts = _extract_contacts_from_row(row)
        has_any_target_contact = bool(contacts["wa_url"] or contacts["x_url"] or contacts["ig_url"])
        if not has_any_target_contact:
            stats["skip_no_x_wa_ig_contact"] += 1
            continue

        exclusion_blob = f"{company} {person_name} {username} {contacts['x_url']} {contacts['ig_url']}"
        if _EXCLUDED_CLIENTS_RE.search(exclusion_blob):
            stats["reject_excluded_client"] += 1
            continue

        # Must have real company or domain identity
        if not company and not dom:
            stats["reject_empty_identity"] += 1
            continue
        if not company and dom:
            company = dom.split(".")[0].capitalize()

        reject_reason = is_non_icp_agency_or_megacorp(
            company=company,
            domain=dom,
            url=site_raw,
            email=email,
            text=f"{niche}\n{desc}",
            source=source,
        )
        if reject_reason:
            stats[f"reject_{reject_reason.split(':', 1)[0]}"] += 1
            continue

        supply_blob = (
            "\n".join(p for p in (company, niche) if p)
            if (source == "linkedin_jobs" or segment in ("vacancy", "vacancy_assisted"))
            else "\n".join(p for p in (company, person_name, niche, desc, site_raw) if p)
        )
        if supply_blob and is_supply_side(supply_blob):
            stats["reject_supply_side"] += 1
            continue

        # Choose strongest actionable manual channel on this record:
        # WA (Non-US) > X > Instagram > WA (US +1)
        wa_geo, wa_is_us = classify_phone_geo(contacts["wa_phone"])
        if contacts["wa_url"] and not wa_is_us:
            channel = "WA (Non-US)"
            contact_url = contacts["wa_url"]
            geo = wa_geo
        elif contacts["x_url"]:
            channel = "X"
            contact_url = contacts["x_url"]
            geo = wa_geo if contacts["wa_phone"] else "Global"
        elif contacts["ig_url"]:
            channel = "Instagram"
            contact_url = contacts["ig_url"]
            geo = "Global"
        else:
            channel = "WA (US +1)"
            contact_url = contacts["wa_url"]
            geo = wa_geo

        if not dom and (".ae" in site_raw.lower() or ".ae" in email.lower()):
            dom = domain_of(site_raw or f"https://{email.split('@')[-1]}")
        if geo == "Global" and (dom.endswith((".ae", ".sa", ".kw", ".qa", ".om", ".bh")) or "uae" in desc.lower() or "dubai" in desc.lower() or "saudi" in desc.lower()):
            geo = "GCC"

        dedup_key = dom.lower() if dom else re.sub(r"[^a-z0-9]+", "", company.casefold())
        if not dedup_key:
            dedup_key = contact_url.lower()

        if exclude_keys and (
            dedup_key in exclude_keys
            or (dom and dom.lower() in exclude_keys)
            or contact_url.lower() in exclude_keys
        ):
            stats["skip_already_contacted_in_db"] += 1
            continue

        cid = str(row.get("id") or f"{origin}:{dedup_key}:{contact_url}")
        candidates.append(
            {
                "cand_id": cid,
                "dedup_key": dedup_key,
                "channel": channel,
                "channel_rank": _CHANNEL_SORT_ORDER[channel],
                "role_rank": _role_rank(f"{person_name} {role}", email),
                "geo": geo,
                "company": company,
                "domain": dom,
                "website": f"https://{dom}" if dom else (site_raw if site_raw.startswith("http") else ""),
                "person_name": person_name,
                "role": role,
                "email": email,
                "contact_url": contact_url,
                "x_url": contacts["x_url"],
                "ig_url": contacts["ig_url"],
                "source": source,
                "niche": niche,
                "description": desc[:260],
                "has_ad_intent": any(s in source.lower() for s in ("meta_ads", "tiktok_ads", "tiktok_shop", "app_stores", "whop")),
            }
        )

    # Deduplicate to 1 best contact per brand/company AND deduplicate identical contact URLs
    by_company: dict[str, dict[str, Any]] = {}
    for c in candidates:
        k = c["dedup_key"]
        prev = by_company.get(k)
        if prev is None:
            by_company[k] = c
            continue
        c_score = (c["channel_rank"], c["role_rank"], 0 if c["description"] else 1)
        p_score = (prev["channel_rank"], prev["role_rank"], 0 if prev["description"] else 1)
        if c_score < p_score:
            by_company[k] = c
            stats["dedup_company_replaced"] += 1
        else:
            stats["dedup_company_skipped"] += 1

    seen_urls: set[str] = set()
    deduped: list[dict[str, Any]] = []
    for c in by_company.values():
        u = c["contact_url"].lower()
        if u in seen_urls:
            stats["dedup_contact_url_skipped"] += 1
            continue
        seen_urls.add(u)
        deduped.append(c)

    deduped.sort(key=lambda c: (c["channel_rank"], 0 if c["has_ad_intent"] else 1, c["role_rank"], c["company"].lower()))
    stats["after_deterministic"] = len(deduped)
    return deduped, dict(stats)


def _extract_json_array(raw: str) -> list[dict[str, Any]]:
    """Parse JSON array of verdict objects, salvaging complete objects if truncated at the tail."""
    text = str(raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("[")
    end = text.rfind("]")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, list):
                return [x for x in parsed if isinstance(x, dict)]
        except json.JSONDecodeError as exc:
            logger.debug("Falling back to incremental JSON object salvage: %s", exc)

    scan_from = text[start:] if start >= 0 else text
    decoder = json.JSONDecoder()
    salvaged: list[dict[str, Any]] = []
    pos = 0
    while pos < len(scan_from):
        brace = scan_from.find("{", pos)
        if brace < 0:
            break
        try:
            obj, end_pos = decoder.raw_decode(scan_from, brace)
        except json.JSONDecodeError:
            pos = brace + 1
            continue
        if isinstance(obj, dict) and "cand_id" in obj:
            salvaged.append(obj)
        pos = end_pos
    if salvaged:
        return salvaged
    raise ValueError("unparseable_llm_json")


def verify_candidates_with_llm(
    candidates: Sequence[Mapping[str, Any]],
    *,
    batch_size: int = 8,
    max_workers: int = 3,
    llm_chat_fn: Callable[..., tuple[str, str]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify every candidate with LLM for strict SoftUGC ICP fit, with salvage and split-retry."""
    if not candidates:
        return [], []

    caller = llm_chat_fn or chat_with_model
    verified: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    system_prompt = (
        "You are a ruthless B2B ICP gatekeeper for SoftUGC.\n"
        "SoftUGC builds high-volume AI short-form video (Reels/TikTok/Shorts) distributed on our owned account network "
        "(183.5M views in 90 days, zero shoots, 13-40x cheaper than clippers).\n\n"
        "ACCEPT ONLY REAL ADDRESSABLE TARGET BUYERS (`is_real_icp: true`):\n"
        "- Consumer D2C / eCom brands (skincare, beauty, supplements, fragrances, wellness, apparel, fitness, gadgets, pet, home, food/bev)\n"
        "- Consumer mobile / AI apps, subscription apps, consumer SaaS with B2C/prosumer distribution needs\n"
        "- Prop trading, consumer fintech, trading platforms, real Web3/crypto consumer products (with clear product, NOT scam/empty memecoins)\n\n"
        "STRICTLY REJECT (`is_real_icp: false`):\n"
        "- Marketing, ad, creative, PR, social media, recruiting, staffing, consulting agencies or studios (e.g. Razorfish, Publicis, Translation, Brand Knew, times10, consulting shops)\n"
        "- OFM / OnlyFans / Fanvue / adult agencies or chatters\n"
        "- Giant mega-corporations / Fortune-500 / household conglomerates unreachable via cold DM (Google, BBC, Victoria's Secret, Glade, SC Johnson, Unilever, MetaMask, OKX, etc.)\n"
        "- Direct AI UGC / video-gen competitors (Lightricks, Arcads, Creatify, HeyGen, etc.)\n"
        "- Traditional B2B industrial/logistics/wholesale/construction/heavy enterprise IT/non-profits/personal hobby blogs/unclear empty junk with no real product.\n\n"
        "For EVERY candidate in input, return a JSON array item with exact matching `cand_id`:\n"
        "{\n"
        '  "cand_id": "<exact cand_id>",\n'
        '  "is_real_icp": true | false,\n'
        '  "reject_reason": "<short reason if false, else empty>",\n'
        '  "tier": "Tier-1" | "Tier-2",\n'
        '  "category": "D2C / E-com" | "GCC D2C" | "Consumer App / SaaS" | "Prop / Trading / Fintech" | "Web3 / Crypto",\n'
        '  "why_icp": "<crisp 1-line Russian explanation of what they sell and why they need AI UGC>",\n'
        '  "first_touch": "<concise 2-3 sentence English cold DM for manual X/WA/IG outreach: mention something specific about their brand, '
        'use SoftUGC owned account network + 183.5M views in 90 days + zero shoots + 13-40x cheaper than clippers, '
        'CTA: Want to see 3 demo reels for {company}? NEVER use em-dash —, en-dash –, double-hyphen --, any legacy brand name, or needy phrases like just checking in / would love to / no worries>"\n'
        "}\n"
        "For rejected items (`is_real_icp: false`), leave `tier`, `category`, `why_icp`, and `first_touch` as empty strings \"\" to keep JSON compact.\n"
        "Return ONLY valid JSON array, no markdown commentary."
    )

    def _verify_chunk(subchunk: Sequence[Mapping[str, Any]], *, allow_single_retry: bool = True) -> dict[str, dict[str, Any]]:
        payload_items = [
            {
                "cand_id": c["cand_id"],
                "channel": c["channel"],
                "geo": c["geo"],
                "company": c["company"],
                "domain": c["domain"],
                "person": f"{c['person_name']} ({c['role']})".strip(" ()"),
                "source": c["source"],
                "niche": c["niche"],
                "description": c["description"],
            }
            for c in subchunk
        ]
        user_prompt = "Verify these candidates:\n" + json.dumps(payload_items, ensure_ascii=False)
        parsed_by_id: dict[str, dict[str, Any]] = {}
        try:
            raw_reply, model_used = caller(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=4096,
                temperature=0.1,
                timeout=90,
            )
            verdicts_list = _extract_json_array(raw_reply)
            parsed_by_id = {
                str(v.get("cand_id") or ""): v for v in verdicts_list if str(v.get("cand_id") or "")
            }
            logger.info(
                "LLM ICP chunk size=%d verified via %s (%d verdicts)",
                len(subchunk),
                model_used,
                len(parsed_by_id),
            )
        except Exception as exc:
            logger.warning("LLM ICP chunk size=%d failed (%s)", len(subchunk), exc)

        missing = [c for c in subchunk if str(c["cand_id"]) not in parsed_by_id]
        if missing:
            if len(subchunk) == 1:
                if allow_single_retry:
                    parsed_by_id.update(_verify_chunk(subchunk, allow_single_retry=False))
            elif len(missing) < len(subchunk):
                parsed_by_id.update(_verify_chunk(missing, allow_single_retry=allow_single_retry))
            else:
                mid = max(1, len(missing) // 2)
                parsed_by_id.update(_verify_chunk(missing[:mid], allow_single_retry=allow_single_retry))
                parsed_by_id.update(_verify_chunk(missing[mid:], allow_single_retry=allow_single_retry))
        return parsed_by_id

    step = max(1, int(batch_size))
    chunks = [list(candidates[i : i + step]) for i in range(0, len(candidates), step)]
    effective_workers = 1 if llm_chat_fn is not None else max(1, min(int(max_workers), 4))

    if effective_workers == 1:
        chunk_results = [_verify_chunk(ch) for ch in chunks]
    else:
        with ThreadPoolExecutor(max_workers=effective_workers) as pool:
            chunk_results = list(pool.map(_verify_chunk, chunks))

    all_verdicts: dict[str, dict[str, Any]] = {}
    for res_map in chunk_results:
        all_verdicts.update(res_map)

    for c in candidates:
        v = all_verdicts.get(str(c["cand_id"]))
        if v is None:
            rejected.append({**c, "reject_reason": "llm_parse_error"})
            continue
        if not bool(v.get("is_real_icp")):
            rejected.append({**c, "reject_reason": _clean_str(v.get("reject_reason")) or "llm_rejected_non_icp"})
            continue

        cat = _clean_str(v.get("category"))
        if cat not in _VALID_LLM_CATEGORIES:
            cat = "GCC D2C" if c["geo"] == "GCC" else "D2C / E-com"
        tier_raw = _clean_str(v.get("tier"))
        tier = "🟢 Tier-1" if "1" in tier_raw else "🟡 Tier-2"
        why_icp = _clean_str(v.get("why_icp")) or f"{cat}: {c['description'][:100]}"
        first_touch = _clean_llm_first_touch(str(v.get("first_touch") or ""), c["company"], cat)
        verified.append(
            {
                **c,
                "tier": tier,
                "tier_rank": 0 if "Tier-1" in tier else 1,
                "category": cat,
                "why_icp": why_icp,
                "first_touch": first_touch,
            }
        )

    verified.sort(key=lambda r: (r["tier_rank"], r["channel_rank"], r["role_rank"], r["company"].lower()))
    return verified, rejected


def _safe_sheet_cell(val: Any) -> str:
    """Guard free-text cells from Sheets formula evaluation under USER_ENTERED."""
    s = str(val or "")
    if s and s[0] in ("=", "+", "-", "@"):
        return "'" + s
    return s


def rows_for_sheet(verified: Sequence[Mapping[str, Any]]) -> list[list[Any]]:
    """Convert verified lead dicts into outreacher-ready rows with checkboxes and workflow statuses."""
    out: list[list[Any]] = [list(SHEET_HEADERS)]
    for r in verified:
        person_parts = [p for p in (_clean_str(r.get("person_name")), _clean_str(r.get("role"))) if p]
        lpr = " — ".join(person_parts) if len(person_parts) == 2 else (person_parts[0] if person_parts else "")
        lpr = humanize_outreach_copy(lpr)
        why_icp = _clean_str(r.get("why_icp") or "")
        age_days_val = r.get("last_post_age_days")
        if age_days_val is not None and not isinstance(age_days_val, bool):
            try:
                age_d = max(0, int(round(float(age_days_val))))
                tag = f"[post: {age_d}d ago]"
                if "[post:" not in why_icp:
                    why_icp = f"{why_icp} {tag}".strip()
            except (TypeError, ValueError):
                pass
        out.append(
            [
                False,
                "Не писал",
                "",
                "",
                "",
                _safe_sheet_cell(r.get("channel") or ""),
                _safe_sheet_cell(r.get("tier") or "🟡 Tier-2"),
                _safe_sheet_cell(r.get("geo") or "Global"),
                _safe_sheet_cell(r.get("category") or ""),
                _safe_sheet_cell(r.get("company") or ""),
                _safe_sheet_cell(lpr),
                str(r.get("contact_url") or ""),
                str(r.get("website") or ""),
                _safe_sheet_cell(why_icp),
                _safe_sheet_cell(r.get("first_touch") or ""),
                _safe_sheet_cell(r.get("source") or ""),
            ]
        )
    return out


def _http_json(
    method: str,
    url: str,
    token: str,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Call Google Sheets REST API via urllib+certifi with curl fallback for macOS SSL stores."""
    data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    try:
        ctx = ssl.create_default_context()
        try:
            import certifi

            ctx.load_verify_locations(certifi.where())
        except (ImportError, OSError, ssl.SSLError) as exc:
            logging.debug("certifi unavailable for Sheets API call: %s", exc)
        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
        with urllib.request.urlopen(req, context=ctx, timeout=25) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.URLError:
        cmd = [
            "curl",
            "-fsS",
            "-X",
            method,
            "-H",
            f"Authorization: Bearer {token}",
            "-H",
            "Content-Type: application/json",
        ]
        if data_bytes is not None:
            cmd.extend(["--data-binary", "@-"])
            res = subprocess.run(cmd + [url], input=data_bytes, capture_output=True, check=True, timeout=30)
        else:
            res = subprocess.run(cmd + [url], capture_output=True, check=True, timeout=30)
        raw_out = res.stdout.decode("utf-8")
        return json.loads(raw_out) if raw_out.strip() else {}


_COLUMN_WIDTHS_PX = (44, 155, 115, 105, 220, 120, 105, 80, 155, 180, 170, 230, 180, 260, 420, 120)


def _summary_rows_for_sheet(tab_name: str) -> list[list[Any]]:
    ref = f"'{tab_name}'"
    return [
        ["SoftUGC — Ручной аутрич (X + WhatsApp + Instagram)", "", "", ""],
        [
            "Как работать: ставь ✓ чтобы зачеркнуть лида, меняй «Статус» из выпадающего списка, бери готовый 1-й текст из колонки O. Фильтры уже включены в заголовке.",
            "",
            "",
            "",
        ],
        ["", "", "", ""],
        ["Метрика / Статус", "Кол-во", "Пояснение", ""],
        ["Всего лидов", f"=COUNTA({ref}!J2:J)", "Все проверенные ICP-лиды на вкладке", ""],
        ["Зачёркнуто (✓)", f"=COUNTIF({ref}!A2:A, TRUE)", "Строки, отмеченные чекбоксом", ""],
        ["Не писал", f'=COUNTIF({ref}!B2:B, "Не писал")', "Ещё не отправлен первый контакт", ""],
        ["Написал", f'=COUNTIF({ref}!B2:B, "Написал")', "Отправлено 1-е сообщение", ""],
        ["Жду ответа", f'=COUNTIF({ref}!B2:B, "Жду ответа")', "Прочитано / ждём ответа", ""],
        ["Ответил", f'=COUNTIF({ref}!B2:B, "Ответил")', "Есть живой ответ — дожимать в созвон", ""],
        ["Созвон назначен", f'=COUNTIF({ref}!B2:B, "Созвон назначен")', "Забукан колл", ""],
        ["Отказ", f'=COUNTIF({ref}!B2:B, "Отказ")', "Явный отказ", ""],
        ["Не ЦА", f'=COUNTIF({ref}!B2:B, "Не ЦА")', "Аутричер отметил как нецелевой", ""],
        ["", "", "", ""],
        ["Разбивка по каналам и приоритету", "Кол-во", "", ""],
        ["WA (Non-US)", f'=COUNTIF({ref}!F2:F, "WA (Non-US)")', "", ""],
        ["X", f'=COUNTIF({ref}!F2:F, "X")', "", ""],
        ["Instagram", f'=COUNTIF({ref}!F2:F, "Instagram")', "", ""],
        ["WA (US +1)", f'=COUNTIF({ref}!F2:F, "WA (US +1)")', "", ""],
        ["🟢 Tier-1", f'=COUNTIF({ref}!G2:G, "🟢 Tier-1")', "", ""],
        ["🟡 Tier-2", f'=COUNTIF({ref}!G2:G, "🟡 Tier-2")', "", ""],
    ]


def _cf_rule_req(
    sheet_id: int,
    total_rows: int,
    col_start: int,
    col_end: int,
    formula: str,
    cell_format: dict[str, Any],
    index: int,
) -> dict[str, Any]:
    return {
        "addConditionalFormatRule": {
            "rule": {
                "ranges": [
                    {
                        "sheetId": sheet_id,
                        "startRowIndex": 1,
                        "endRowIndex": total_rows,
                        "startColumnIndex": col_start,
                        "endColumnIndex": col_end,
                    }
                ],
                "booleanRule": {
                    "condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": formula}]},
                    "format": cell_format,
                },
            },
            "index": index,
        }
    }


def _build_leads_format_requests(
    sheet_id: int,
    total_rows: int,
    *,
    existing_cf_count: int = 0,
) -> list[dict[str, Any]]:
    col_count = len(SHEET_HEADERS)
    reqs: list[dict[str, Any]] = [
        {
            "updateSheetProperties": {
                "properties": {
                    "sheetId": sheet_id,
                    "gridProperties": {"frozenRowCount": 1, "frozenColumnCount": 2},
                },
                "fields": "gridProperties.frozenRowCount,gridProperties.frozenColumnCount",
            }
        },
        {
            "setBasicFilter": {
                "filter": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 0,
                        "endRowIndex": total_rows,
                        "startColumnIndex": 0,
                        "endColumnIndex": col_count,
                    }
                }
            }
        },
        {
            "repeatCell": {
                "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1},
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": {"red": 0.118, "green": 0.161, "blue": 0.231},
                        "textFormat": {"bold": True, "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}},
                        "verticalAlignment": "MIDDLE",
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,textFormat,verticalAlignment)",
            }
        },
        {
            "updateDimensionProperties": {
                "range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": 0, "endIndex": 1},
                "properties": {"pixelSize": 36},
                "fields": "pixelSize",
            }
        },
        {
            "setDataValidation": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": 1,
                    "endRowIndex": total_rows,
                    "startColumnIndex": 0,
                    "endColumnIndex": 1,
                },
                "rule": {"condition": {"type": "BOOLEAN"}, "strict": True, "showCustomUi": True},
            }
        },
        {
            "setDataValidation": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": 1,
                    "endRowIndex": total_rows,
                    "startColumnIndex": 1,
                    "endColumnIndex": 2,
                },
                "rule": {
                    "condition": {
                        "type": "ONE_OF_LIST",
                        "values": [{"userEnteredValue": s} for s in OUTREACH_STATUSES],
                    },
                    "strict": True,
                    "showCustomUi": True,
                },
            }
        },
        # Wrap text columns A..K & N..P, clip URL columns L..M
        {
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": 1,
                    "endRowIndex": total_rows,
                    "startColumnIndex": 0,
                    "endColumnIndex": 11,
                },
                "cell": {"userEnteredFormat": {"verticalAlignment": "TOP", "wrapStrategy": "WRAP"}},
                "fields": "userEnteredFormat(verticalAlignment,wrapStrategy)",
            }
        },
        {
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": 1,
                    "endRowIndex": total_rows,
                    "startColumnIndex": 11,
                    "endColumnIndex": 13,
                },
                "cell": {"userEnteredFormat": {"verticalAlignment": "TOP", "wrapStrategy": "CLIP"}},
                "fields": "userEnteredFormat(verticalAlignment,wrapStrategy)",
            }
        },
        {
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": 1,
                    "endRowIndex": total_rows,
                    "startColumnIndex": 13,
                    "endColumnIndex": col_count,
                },
                "cell": {"userEnteredFormat": {"verticalAlignment": "TOP", "wrapStrategy": "WRAP"}},
                "fields": "userEnteredFormat(verticalAlignment,wrapStrategy)",
            }
        },
    ]
    for col_idx, width_px in enumerate(_COLUMN_WIDTHS_PX):
        reqs.append(
            {
                "updateDimensionProperties": {
                    "range": {
                        "sheetId": sheet_id,
                        "dimension": "COLUMNS",
                        "startIndex": col_idx,
                        "endIndex": col_idx + 1,
                    },
                    "properties": {"pixelSize": width_px},
                    "fields": "pixelSize",
                }
            }
        )
    for del_idx in range(existing_cf_count - 1, -1, -1):
        reqs.append({"deleteConditionalFormatRule": {"sheetId": sheet_id, "index": del_idx}})

    reqs.extend(
        [
            _cf_rule_req(
                sheet_id,
                total_rows,
                0,
                col_count,
                "=$A2=TRUE",
                {
                    "backgroundColor": {"red": 0.945, "green": 0.961, "blue": 0.976},
                    "textFormat": {"strikethrough": True, "foregroundColor": {"red": 0.392, "green": 0.455, "blue": 0.545}},
                },
                0,
            ),
            _cf_rule_req(
                sheet_id,
                total_rows,
                0,
                col_count,
                '=OR($B2="Отказ",$B2="Не ЦА")',
                {
                    "backgroundColor": {"red": 0.996, "green": 0.949, "blue": 0.949},
                    "textFormat": {"strikethrough": True, "foregroundColor": {"red": 0.612, "green": 0.639, "blue": 0.686}},
                },
                1,
            ),
            _cf_rule_req(
                sheet_id,
                total_rows,
                0,
                col_count,
                '=$B2="Созвон назначен"',
                {
                    "backgroundColor": {"red": 0.863, "green": 0.988, "blue": 0.906},
                    "textFormat": {"bold": True, "foregroundColor": {"red": 0.086, "green": 0.396, "blue": 0.204}},
                },
                2,
            ),
            _cf_rule_req(
                sheet_id,
                total_rows,
                0,
                col_count,
                '=$B2="Ответил"',
                {
                    "backgroundColor": {"red": 1.0, "green": 0.929, "blue": 0.835},
                    "textFormat": {"bold": True, "foregroundColor": {"red": 0.604, "green": 0.204, "blue": 0.071}},
                },
                3,
            ),
            _cf_rule_req(
                sheet_id,
                total_rows,
                1,
                2,
                '=$B2="Жду ответа"',
                {
                    "backgroundColor": {"red": 0.878, "green": 0.949, "blue": 0.996},
                    "textFormat": {"bold": True, "foregroundColor": {"red": 0.027, "green": 0.349, "blue": 0.522}},
                },
                4,
            ),
            _cf_rule_req(
                sheet_id,
                total_rows,
                1,
                2,
                '=$B2="Написал"',
                {
                    "backgroundColor": {"red": 0.996, "green": 0.953, "blue": 0.780},
                    "textFormat": {"bold": True, "foregroundColor": {"red": 0.573, "green": 0.251, "blue": 0.055}},
                },
                5,
            ),
        ]
    )
    return reqs


def _build_summary_format_requests(summary_sheet_id: int) -> list[dict[str, Any]]:
    reqs: list[dict[str, Any]] = [
        {
            "repeatCell": {
                "range": {"sheetId": summary_sheet_id, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 4},
                "cell": {"userEnteredFormat": {"textFormat": {"bold": True, "fontSize": 13}}},
                "fields": "userEnteredFormat.textFormat",
            }
        },
        {
            "repeatCell": {
                "range": {"sheetId": summary_sheet_id, "startRowIndex": 3, "endRowIndex": 4, "startColumnIndex": 0, "endColumnIndex": 4},
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": {"red": 0.118, "green": 0.161, "blue": 0.231},
                        "textFormat": {"bold": True, "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}},
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,textFormat)",
            }
        },
        {
            "repeatCell": {
                "range": {"sheetId": summary_sheet_id, "startRowIndex": 14, "endRowIndex": 15, "startColumnIndex": 0, "endColumnIndex": 4},
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": {"red": 0.118, "green": 0.161, "blue": 0.231},
                        "textFormat": {"bold": True, "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}},
                    }
                },
                "fields": "userEnteredFormat(backgroundColor,textFormat)",
            }
        },
    ]
    for col_idx, width_px in enumerate((280, 100, 360, 100)):
        reqs.append(
            {
                "updateDimensionProperties": {
                    "range": {
                        "sheetId": summary_sheet_id,
                        "dimension": "COLUMNS",
                        "startIndex": col_idx,
                        "endIndex": col_idx + 1,
                    },
                    "properties": {"pixelSize": width_px},
                    "fields": "pixelSize",
                }
            }
        )
    return reqs


def export_to_google_sheet(
    rows: list[list[Any]],
    *,
    spreadsheet_id: str = DEFAULT_SHEET_ID,
    tab_name: str = DEFAULT_TAB_NAME,
    create_title: str | None = None,
    token: str | None = None,
    http_fn: Callable[[str, str, str, dict[str, Any] | None], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create a standalone spreadsheet or update `tab_name` with checkboxes, dropdowns, and strikethrough rules."""
    tok = (token or "").strip() or subprocess.check_output([GSHEETS_TOKEN_BIN], text=True, timeout=15).strip()
    call_api = http_fn or _http_json

    total_rows = max(2, len(rows))
    sheet_id: int | None = None
    summary_sheet_id: int | None = None
    existing_cf_count = 0
    is_standalone = bool((create_title or "").strip())

    if is_standalone:
        created = call_api(
            "POST",
            "https://sheets.googleapis.com/v4/spreadsheets",
            tok,
            {
                "properties": {"title": str(create_title).strip(), "locale": "en_US"},
                "sheets": [
                    {
                        "properties": {
                            "title": tab_name,
                            "index": 0,
                            "gridProperties": {"rowCount": max(100, len(rows) + 30), "columnCount": len(SHEET_HEADERS)},
                        }
                    },
                    {
                        "properties": {
                            "title": SUMMARY_TAB_NAME,
                            "index": 1,
                            "gridProperties": {"rowCount": 40, "columnCount": 6},
                        }
                    },
                ],
            },
        )
        target_spreadsheet_id = str(created["spreadsheetId"])
        for s in created.get("sheets") or []:
            props = s.get("properties") or {}
            if props.get("title") == tab_name:
                sheet_id = int(props["sheetId"])
            elif props.get("title") == SUMMARY_TAB_NAME:
                summary_sheet_id = int(props["sheetId"])
    else:
        target_spreadsheet_id = spreadsheet_id
        base = f"https://sheets.googleapis.com/v4/spreadsheets/{target_spreadsheet_id}"
        meta = call_api("GET", f"{base}?fields=properties.title,sheets(properties(sheetId,title),conditionalFormats)", tok, None)
        for s in meta.get("sheets") or []:
            props = s.get("properties") or {}
            if props.get("title") == tab_name:
                sheet_id = int(props["sheetId"])
                existing_cf_count = len(s.get("conditionalFormats") or [])
                break

        if sheet_id is None:
            add_res = call_api(
                "POST",
                f"{base}:batchUpdate",
                tok,
                {
                    "requests": [
                        {
                            "addSheet": {
                                "properties": {
                                    "title": tab_name,
                                    "gridProperties": {"rowCount": max(100, len(rows) + 30), "columnCount": len(SHEET_HEADERS)},
                                }
                            }
                        }
                    ]
                },
            )
            replies = add_res.get("replies") or []
            sheet_id = int((((replies[0] if replies else {}).get("addSheet") or {}).get("properties") or {}).get("sheetId") or 0)

    base = f"https://sheets.googleapis.com/v4/spreadsheets/{target_spreadsheet_id}"
    enc_tab = urllib.parse.quote(tab_name, safe="")
    call_api("POST", f"{base}/values/{enc_tab}!A:Z:clear", tok, {})
    upd = call_api(
        "PUT",
        f"{base}/values/{enc_tab}!A1?valueInputOption=USER_ENTERED",
        tok,
        {"range": f"{tab_name}!A1", "majorDimension": "ROWS", "values": rows},
    )

    batch_reqs: list[dict[str, Any]] = []
    if sheet_id is not None:
        batch_reqs.extend(
            _build_leads_format_requests(sheet_id, total_rows, existing_cf_count=existing_cf_count)
        )

    if is_standalone and summary_sheet_id is not None:
        enc_sum = urllib.parse.quote(SUMMARY_TAB_NAME, safe="")
        sum_rows = _summary_rows_for_sheet(tab_name)
        call_api(
            "PUT",
            f"{base}/values/{enc_sum}!A1?valueInputOption=USER_ENTERED",
            tok,
            {"range": f"{SUMMARY_TAB_NAME}!A1", "majorDimension": "ROWS", "values": sum_rows},
        )
        batch_reqs.extend(_build_summary_format_requests(summary_sheet_id))

    if batch_reqs:
        call_api("POST", f"{base}:batchUpdate", tok, {"requests": batch_reqs})

    return {
        "ok": True,
        "spreadsheet_id": target_spreadsheet_id,
        "spreadsheet_url": f"https://docs.google.com/spreadsheets/d/{target_spreadsheet_id}/edit",
        "tab_name": tab_name,
        "sheet_id": sheet_id,
        "summary_sheet_id": summary_sheet_id,
        "written_rows": max(0, len(rows) - 1),
        "updated_cells": upd.get("updatedCells", 0),
    }


def _is_wa_channel(row: Mapping[str, Any]) -> bool:
    ch = str(row.get("channel") or "").strip()
    return ch.upper().startswith("WA") or ch.lower() == "whatsapp"


def _has_x_or_ig_social(row: Mapping[str, Any]) -> bool:
    if _is_wa_channel(row):
        return False
    if row.get("x_url") or row.get("ig_url"):
        return True
    plat, handle = _extract_row_social_target(row)
    return bool(plat in {"x", "instagram"} and handle)


def _apply_verified_freshness_filter(
    verified: Sequence[Mapping[str, Any]],
    *,
    max_post_age_days: int,
    freshness_fn: Callable[[str, str], dict[str, Any]] | None,
    allow_paid_fallback: bool = False,
    budget_guard_fn: Callable[..., Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    row_list = [dict(r) for r in verified]
    if freshness_fn is None:
        social_rows = [r for r in row_list if _has_x_or_ig_social(r)]
        if not social_rows:
            return row_list, [], {"total": len(row_list), "kept": len(row_list), "dropped": 0}
        return filter_fresh_social_rows(
            row_list,
            max_age_days=max_post_age_days,
            allow_paid_fallback=allow_paid_fallback,
            budget_guard_fn=budget_guard_fn,
        )

    kept: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    verdict_cache: dict[tuple[str, str], dict[str, Any]] = {}
    summary: Counter[str] = Counter()
    summary["total"] = len(row_list)

    for r in row_list:
        if not _has_x_or_ig_social(r):
            r.setdefault("last_post_age_days", None)
            r.setdefault("freshness_status", "not_applicable")
            summary["skipped_no_social_handle"] += 1
            summary["kept"] += 1
            kept.append(r)
            continue

        plat, handle = _extract_row_social_target(r)
        if not plat or not handle:
            r.setdefault("last_post_age_days", None)
            r.setdefault("freshness_status", "not_applicable")
            summary["skipped_no_social_handle"] += 1
            summary["kept"] += 1
            kept.append(r)
            continue

        key = (plat, handle.casefold())
        if key not in verdict_cache:
            try:
                raw_res = freshness_fn(plat, handle)
            except Exception:
                raw_res = None
            if isinstance(raw_res, Mapping) and (
                "fresh" in raw_res
                or str(raw_res.get("status") or "") in {"fresh", "stale_post", "no_posts", "unknown"}
            ):
                verdict = dict(raw_res)
                age_val = verdict.get("last_post_age_days")
                if age_val is not None and max_post_age_days > 0:
                    try:
                        if float(age_val) > float(max_post_age_days):
                            verdict["fresh"] = False
                            verdict.setdefault("status", "stale_post")
                    except (TypeError, ValueError):
                        pass
                verdict.setdefault("status", "fresh" if verdict.get("fresh", True) else "stale_post")
                verdict.setdefault("fresh", verdict["status"] not in {"stale_post", "no_posts"})
            else:
                verdict = check_social_freshness(
                    plat,
                    handle,
                    max_age_days=max_post_age_days,
                    fetcher_fn=lambda _p, _h, payload=raw_res: payload,
                    allow_paid_fallback=allow_paid_fallback,
                    budget_guard_fn=budget_guard_fn,
                )
            verdict_cache[key] = verdict

        v = verdict_cache[key]
        status = str(v.get("status") or "unknown")
        r["last_post_age_days"] = v.get("last_post_age_days")
        r["freshness_status"] = status
        r["freshness_platform"] = plat
        if not _is_wa_channel(r) and (status in {"stale_post", "no_posts"} or v.get("fresh") is False):
            summary[status] += 1
            summary["dropped"] += 1
            rejected.append(r)
        else:
            summary[status] += 1
            summary["kept"] += 1
            kept.append(r)

    return kept, rejected, dict(summary)


def run_export(
    *,
    db_path: str | Path | None = None,
    direct_x_jsonl: str | Path | None = None,
    spreadsheet_id: str = DEFAULT_SHEET_ID,
    tab_name: str = DEFAULT_TAB_NAME,
    create_title: str | None = None,
    dry_run: bool = False,
    json_out: str | Path | None = None,
    from_verified_json: str | Path | None = None,
    batch_size: int = 8,
    max_workers: int = 3,
    max_post_age_days: int = DEFAULT_MAX_POST_AGE_DAYS,
    check_freshness: bool = True,
    freshness_fn: Callable[[str, str], dict[str, Any]] | None = None,
    allow_paid_fallback: bool = False,
    budget_guard_fn: Callable[..., Any] | None = None,
    llm_chat_fn: Callable[..., tuple[str, str]] | None = None,
    http_fn: Callable[[str, str, str, dict[str, Any] | None], dict[str, Any]] | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    if from_verified_json:
        payload = json.loads(Path(from_verified_json).read_text(encoding="utf-8"))
        verified = list(payload.get("verified") or [])
        llm_rejected = list(payload.get("rejected") or [])
        stats_dict = dict(payload.get("stats") or {})
        stats_dict.setdefault("llm_verified", len(verified))
        stats_dict.setdefault("llm_rejected", len(llm_rejected))
    else:
        if not db_path:
            raise ValueError("db_path is required unless from_verified_json is provided")
        db_rows = load_untouched_db_rows(db_path)
        exclude_keys = load_already_contacted_keys(db_path)
        jsonl_rows = load_direct_x_jsonl_rows(direct_x_jsonl) if direct_x_jsonl else []
        det_rows, det_stats = deterministic_icp_filter(db_rows, jsonl_rows, exclude_keys=exclude_keys)
        verified, llm_rejected = verify_candidates_with_llm(
            det_rows,
            batch_size=batch_size,
            max_workers=max_workers,
            llm_chat_fn=llm_chat_fn,
        )
        stats_dict = {
            **det_stats,
            "llm_verified": len(verified),
            "llm_rejected": len(llm_rejected),
            "llm_parse_errors": sum(1 for r in llm_rejected if r.get("reject_reason") == "llm_parse_error"),
        }

    stale_rejected: list[dict[str, Any]] = []
    if check_freshness and int(max_post_age_days) > 0 and verified:
        verified, stale_rejected, fresh_summary = _apply_verified_freshness_filter(
            verified,
            max_post_age_days=int(max_post_age_days),
            freshness_fn=freshness_fn,
            allow_paid_fallback=allow_paid_fallback,
            budget_guard_fn=budget_guard_fn,
        )
        stats_dict["freshness"] = fresh_summary
    stats_dict["stale_social_rejected"] = len(stale_rejected)
    if stale_rejected:
        llm_rejected = list(llm_rejected) + [
            {
                **r,
                "reject_reason": f"stale_social:{r.get('freshness_status') or 'stale_post'}",
            }
            for r in stale_rejected
        ]

    by_channel = Counter(r.get("channel") or "" for r in verified if r.get("channel"))
    by_tier = Counter(r.get("tier") or "" for r in verified if r.get("tier"))
    if not from_verified_json:
        stats_dict["by_channel"] = dict(by_channel)
        stats_dict["by_tier"] = dict(by_tier)

    if json_out:
        out_path = Path(json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(
                {"ok": True, "stats": stats_dict, "verified": verified, "rejected": llm_rejected},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    sheet_rows = rows_for_sheet(verified)

    export_res: dict[str, Any] = {"ok": True, "dry_run": True, "written_rows": len(verified)}
    if not dry_run:
        export_res = export_to_google_sheet(
            sheet_rows,
            spreadsheet_id=spreadsheet_id,
            tab_name=tab_name,
            create_title=create_title,
            token=token,
            http_fn=http_fn,
        )

    return {
        "ok": True,
        "stats": stats_dict,
        "verified_preview": [
            {
                "channel": r["channel"],
                "tier": r["tier"],
                "geo": r["geo"],
                "category": r["category"],
                "company": r["company"],
                "person": r["person_name"],
                "contact_url": r["contact_url"],
                "why_icp": r["why_icp"],
            }
            for r in verified[:15]
        ],
        "rejected_sample": [
            {"company": r["company"], "channel": r["channel"], "reason": r["reject_reason"]}
            for r in llm_rejected[:20]
        ],
        "export": export_res,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export strict ICP-verified X/WA/IG leads to Google Sheets")
    parser.add_argument("--db", default="", help="Path to SQLite crm.db")
    parser.add_argument("--direct-x-jsonl", default="", help="Optional path to direct_x_leads.jsonl")
    parser.add_argument("--sheet-id", default=DEFAULT_SHEET_ID)
    parser.add_argument("--tab", default=DEFAULT_TAB_NAME)
    parser.add_argument("--create-spreadsheet-title", default="", help="Create a brand-new standalone spreadsheet with this title")
    parser.add_argument("--json-out", default="", help="Optional path to write full verified/rejected JSON")
    parser.add_argument("--from-verified-json", default="", help="Skip DB+LLM and export directly from verified JSON")
    parser.add_argument("--batch-size", type=int, default=8, help="LLM verification batch size")
    parser.add_argument("--max-workers", type=int, default=3, help="Concurrent LLM workers")
    parser.add_argument("--max-post-age-days", type=int, default=DEFAULT_MAX_POST_AGE_DAYS, help="Drop X/IG leads whose last post is older than N days")
    parser.add_argument("--skip-freshness-check", action="store_true", help="Skip X/IG last-post freshness verification")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not args.from_verified_json and not args.db:
        parser.error("--db is required unless --from-verified-json is provided")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    res = run_export(
        db_path=args.db or None,
        direct_x_jsonl=args.direct_x_jsonl or None,
        spreadsheet_id=args.sheet_id,
        tab_name=args.tab,
        create_title=args.create_spreadsheet_title or None,
        dry_run=args.dry_run,
        json_out=args.json_out or None,
        from_verified_json=args.from_verified_json or None,
        batch_size=args.batch_size,
        max_workers=args.max_workers,
        max_post_age_days=args.max_post_age_days,
        check_freshness=not args.skip_freshness_check,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
