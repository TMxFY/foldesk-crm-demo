#!/usr/bin/env python3
"""Append-only Google Sheet sync for SoftUGC manual outreach workspace.

Reads untouched non-DNC/non-OFM leads from CRM SQLite (`leads`) and
`direct_x_leads.jsonl`, applies deterministic ICP + anti-agency filters,
runs the 60-day Post Freshness Gate on new X & Instagram candidates,
deduplicates strictly against existing sheet tabs AND `Архив >60д (X/IG)`,
and safely appends new actionable rows to:
  - WhatsApp (Non-US)
  - WhatsApp (US +1)
  - LinkedIn
  - X (Twitter)
  - Instagram
  - Email

Never clears, truncates, or overwrites existing rows or manual team progress.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import ssl
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Mapping, Sequence

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from leadgen.lead_helpers import domain_of
    from leadgen.monid_free_social import fetch_instagram_profile_free, fetch_instagram_reels_free, search_x_free
    from leadgen.outreach_copy import humanize_outreach_copy, sanitize_copy_text
    from leadgen.supply_side import (
        b2b_or_ofm_reject_reason,
        is_non_icp_agency_or_megacorp,
        is_supply_side,
        sniper_reject_reason,
    )
except ImportError:  # pragma: no cover - direct script execution fallback
    from lead_helpers import domain_of  # type: ignore[no-redef]
    from monid_free_social import fetch_instagram_profile_free, fetch_instagram_reels_free, search_x_free  # type: ignore[no-redef]
    from outreach_copy import humanize_outreach_copy, sanitize_copy_text  # type: ignore[no-redef]
    from supply_side import (  # type: ignore[no-redef]
        b2b_or_ofm_reject_reason,
        is_non_icp_agency_or_megacorp,
        is_supply_side,
        sniper_reject_reason,
    )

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
_EXCLUDED_CLIENTS_RE = re.compile(r"(?:dangerousmictor3000|olympost)", re.I)
_X_NOISE_PATHS = frozenset({"home", "search", "explore", "i", "share", "intent", "hashtag", "compose", "login", "signup"})
_IG_NOISE_PATHS = frozenset({"p", "reel", "reels", "explore", "stories", "accounts", "directory", "tv", "about"})
_ROLE_EMAIL_PREFIXES = frozenset({"info", "hello", "hi", "support", "contact", "sales", "team", "admin", "help", "care", "office", "cs", "bonjour", "online"})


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
    digits = m_wa.group(1) if m_wa else re.sub(r"\D", "", s)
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
    if phone.startswith(("+971", "+966", "+965", "+968", "+974", "+973")):
        return "GCC", False
    if phone.startswith(("+44", "+49", "+33", "+31", "+34", "+39", "+46", "+41", "+420", "+48", "+43", "+32", "+351", "+45", "+47", "+358", "+353")):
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


def _optional_lead_select(lead_cols: set[str], alias: str, col: str) -> str:
    return f"{alias}.{col}" if col in lead_cols else f"NULL AS {col}"


def _extract_contacts_from_row(row: Mapping[str, Any]) -> dict[str, str]:
    sec = _parse_secondary_json(row.get("secondary_contact_json"))
    x_url = ""
    ig_url = ""
    wa_phone = ""
    x_candidates = [
        row.get("founder_x"), row.get("x_url"), row.get("twitter_url"),
        row.get("x_handle"), row.get("twitter_handle"), row.get("manual_action_url"),
        row.get("url"), sec.get("founder_x"), sec.get("x_url"), sec.get("twitter"),
    ]
    for lnk in row.get("links") or []:
        x_candidates.append(lnk)
    for cand in x_candidates:
        xu = normalize_x_url(cand)
        if xu:
            x_url = xu
            break
    ig_candidates = [
        row.get("instagram_url"), row.get("instagram_handle"), row.get("instagram"),
        row.get("manual_action_url"), row.get("url"), sec.get("instagram_url"), sec.get("instagram"),
    ]
    for lnk in row.get("links") or []:
        ig_candidates.append(lnk)
    for cand in ig_candidates:
        igu = normalize_instagram_url(cand)
        if igu:
            ig_url = igu
            break
    wa_candidates = [
        row.get("whatsapp"), row.get("wa_url"), row.get("manual_action_url"),
        row.get("phone"), row.get("mobile_phone"), sec.get("phone"), sec.get("whatsapp"),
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


def _safe_sheet_cell(val: Any) -> str:
    s = str(val or "")
    return ("'" + s) if s and s[0] in ("=", "+", "-", "@") else s


def _http_json(method: str, url: str, token: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        ctx = ssl.create_default_context()
        try:
            import certifi
            ctx.load_verify_locations(certifi.where())
        except (ImportError, OSError, ssl.SSLError):
            pass
        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
        with urllib.request.urlopen(req, context=ctx, timeout=25) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.URLError:
        cmd = ["curl", "-fsS", "-X", method, "-H", f"Authorization: Bearer {token}", "-H", "Content-Type: application/json"]
        if data_bytes is not None:
            res = subprocess.run([*cmd, "--data-binary", "@-", url], input=data_bytes, capture_output=True, check=True, timeout=30)
        else:
            res = subprocess.run([*cmd, url], capture_output=True, check=True, timeout=30)
        raw_out = res.stdout.decode("utf-8")
        return json.loads(raw_out) if raw_out.strip() else {}


def check_social_freshness(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Delegate to online_activity.check_social_freshness_real when a fetcher is supplied."""
    if kwargs.get("fetcher_fn") is not None or kwargs.get("profile_fetcher_fn") is not None:
        try:
            from leadgen.online_activity import check_social_freshness_real
        except ImportError:  # pragma: no cover - direct script execution fallback
            from online_activity import check_social_freshness_real  # type: ignore[no-redef]
        return check_social_freshness_real(*args, **kwargs)
    return {"status": "unknown", "last_post_age_days": None}

logger = logging.getLogger(__name__)

MANUAL_OUTREACH_SHEET_ID = "1CdK9H1wbKTNUVRcIsKzR2iIaRZUZ0W7SZ4zFmVjyFuE"
ARCHIVE_TAB_NAME = "Архив >60д (X/IG)"
SUMMARY_TAB_NAME = "Сводка"

TAB_WA_NON_US = "WhatsApp (Non-US)"
TAB_WA_US = "WhatsApp (US +1)"
TAB_LINKEDIN = "LinkedIn"
TAB_X = "X (Twitter)"
TAB_IG = "Instagram"
TAB_EMAIL = "Email"

ALL_SYNC_TABS: tuple[str, ...] = (
    TAB_WA_NON_US,
    TAB_WA_US,
    TAB_LINKEDIN,
    TAB_X,
    TAB_IG,
    TAB_EMAIL,
)

SYNC_SHEET_HEADERS: list[str] = [
    "✓",
    "Статус",
    "Аутричер",
    "Дата контакта",
    "Заметка",
    "Приоритет",
    "Гео",
    "Категория",
    "Бренд / Компания",
    "ЛПР / Роль",
    "Контакт (клик)",
    "Доп. канал",
    "Сайт",
    "Почему ЦА (кратко)",
    "Готовое 1-е сообщение (SoftUGC)",
    "Источник",
]

_COL_WIDTHS_SYNC_PX = (44, 155, 115, 105, 220, 120, 105, 165, 165, 180, 230, 210, 180, 290, 420, 120)

_SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

_GENERIC_TRAP_EMAIL_LOCALS = frozenset(
    {
        "noreply",
        "no-reply",
        "donotreply",
        "do-not-reply",
        "abuse",
        "privacy",
        "support",
        "info",
        "hello",
        "legal",
        "dpo",
        "postmaster",
        "mailer-daemon",
        "unsubscribe",
        "bounce",
        "notifications",
    }
)
_JUNK_EMAIL_DOMAINS = frozenset({"example.com", "example.org", "example.net", "test.com", "sentry.io", "wixpress.com"})
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_LINKEDIN_RE = re.compile(
    r"(?:https?://)?(?:[a-z]+\.)?linkedin\.com/(in|company)/([A-Za-z0-9\-_%]+)",
    re.I,
)
_X_RESERVED = frozenset({"home", "search", "explore", "i", "intent", "share", "hashtag", "status", "compose", "login", "signup"})


def resolve_service_account_path() -> Path | None:
    """Locate Google service account JSON file on VPS or local Mac."""
    candidates = [
        (os.environ.get("CRMTG_GSHEETS_SA_JSON") or "").strip(),
        "/opt/crmtg/data/google-service-account.json",
        os.path.expanduser("~/.claude/google-service-account.json"),
    ]
    for raw in candidates:
        if not raw:
            continue
        p = Path(raw)
        if p.is_file():
            return p
    return None


def get_gsheets_token() -> str | None:
    """Mint Bearer OAuth token from service-account JSON or local gsheets-token binary."""
    sa_path = resolve_service_account_path()
    if sa_path is not None:
        try:
            from google.auth.transport.requests import Request
            from google.oauth2 import service_account

            creds = service_account.Credentials.from_service_account_file(
                str(sa_path),
                scopes=_SHEETS_SCOPES,
            )
            creds.refresh(Request())
            tok = str(creds.token or "").strip()
            if tok:
                return tok
        except Exception as exc:
            logger.warning("Service account token refresh failed (%s): %s", sa_path, exc)

    token_bin = Path(GSHEETS_TOKEN_BIN)
    if token_bin.is_file() and os.access(token_bin, os.X_OK):
        try:
            tok = subprocess.check_output([str(token_bin)], text=True, timeout=15).strip()
            if tok:
                return tok
        except Exception as exc:
            logger.warning("Local gsheets-token call failed: %s", exc)
    return None


def normalize_linkedin_url(raw: Any) -> str:
    """Normalize a LinkedIn /in/<slug> or /company/<slug> URL."""
    s = _clean_str(raw)
    if not s:
        return ""
    m = _LINKEDIN_RE.search(s)
    if not m:
        return ""
    kind = m.group(1).lower()
    slug = m.group(2).strip("/")
    if not slug or len(slug) < 2:
        return ""
    return f"https://www.linkedin.com/{kind}/{slug}"


def normalize_actionable_email(raw: Any) -> str:
    """Return lowercase email unless it is a generic/trap role or junk placeholder."""
    s = _clean_str(raw).lower().strip("<>\"'.,;:")
    if not s or not _EMAIL_RE.fullmatch(s):
        return ""
    local, domain = s.split("@", 1)
    if domain in _JUNK_EMAIL_DOMAINS:
        return ""
    if local in _GENERIC_TRAP_EMAIL_LOCALS:
        return ""
    return s


def _normalize_sync_phone(raw: Any) -> str:
    """Normalize phone to +<digits> allowing 8..15 digits (reusing export helper for 10..15)."""
    e164 = normalize_e164_phone(raw)
    if e164:
        return e164
    s = str(raw or "").strip()
    if not s:
        return ""
    m_wa = re.search(r"wa\.me/(?:c/)?\+?(\d{8,15})", s, re.I)
    digits = m_wa.group(1) if m_wa else re.sub(r"\D", "", s)
    if digits.startswith("00") and len(digits) >= 10:
        digits = digits[2:]
    if not (8 <= len(digits) <= 15):
        return ""
    return f"+{digits}"


def _extract_x_handle_strict(raw: Any) -> str:
    u = normalize_x_url(raw)
    if not u:
        return ""
    handle = u.rsplit("/", 1)[-1].lstrip("@")
    if handle.lower() in _X_RESERVED:
        return ""
    return handle


def _extract_ig_handle_strict(raw: Any) -> str:
    u = normalize_instagram_url(raw)
    if not u:
        return ""
    return u.rsplit("/", 1)[-1].lstrip("@")


def _infer_category(source: str, niche: str, desc: str, geo: str) -> str:
    blob = f"{source} {niche} {desc}".lower()
    if any(k in blob for k in ("prop", "trading", "funded", "forex", "fintech", "broker", "wallet", "payment")):
        return "Prop / Trading / Fintech"
    if any(k in blob for k in ("app", "saas", "software", "ai ", "tracker", "ios", "android", "subscription")):
        return "Consumer App / SaaS"
    if any(k in blob for k in ("web3", "crypto", "defi", "token", "nft")):
        return "Web3 / Crypto"
    if geo == "GCC" and any(k in blob for k in ("d2c", "ecom", "shop", "skincare", "beauty", "brand")):
        return "GCC D2C"
    return "D2C / E-com"


def _infer_tier(source: str, role: str, person_name: str, email: str, row: Mapping[str, Any]) -> str:
    s_low = source.lower()
    rr = _role_rank(f"{person_name} {role}", email)
    if rr <= 1 or any(k in s_low for k in ("meta_ads", "tiktok_ads", "tiktok_shop", "app_stores", "whop", "treg_apollo")):
        return "🟢 Tier-1"
    try:
        if int(row.get("rating_count") or 0) >= 300 or float(row.get("icp_score") or 0) >= 85:
            return "🟢 Tier-1"
    except (TypeError, ValueError):
        pass
    return "🟡 Tier-2"


def load_sync_db_rows(db_path: str | Path) -> list[dict[str, Any]]:
    """Read all actionable non-DNC/non-OFM leads (including Email-only and LinkedIn-only) from CRM DB."""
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
                "icp_score",
            )
        )
        rows = conn.execute(
            f"""
            SELECT l.id, l.status, {opt_cols}
            FROM leads l
            WHERE COALESCE(lower(l.segment), '') != 'ofm'
              AND COALESCE(lower(l.lead_source), '') NOT IN ('ofm_tg', 'ofm_groups')
              {dnc_filter}
              AND COALESCE(lower(l.status), 'new') NOT IN ('won', 'closed_won', 'talking', 'on_hold', 'call_scheduled')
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


def _extract_all_channel_contacts(row: Mapping[str, Any]) -> dict[str, Any]:
    sec = _parse_secondary_json(row.get("secondary_contact_json"))
    links = [str(x) for x in (row.get("links") or []) if x]

    wa_phone = ""
    for cand in (
        row.get("whatsapp"),
        row.get("wa_url"),
        row.get("phone"),
        row.get("mobile_phone"),
        row.get("manual_action_url"),
        sec.get("whatsapp"),
        sec.get("phone"),
    ):
        ph = _normalize_sync_phone(cand)
        if ph:
            wa_phone = ph
            break

    li_personal = ""
    li_company = ""
    for cand in (
        row.get("founder_linkedin"),
        row.get("linkedin_url"),
        row.get("manual_action_url"),
        row.get("url"),
        sec.get("founder_linkedin"),
        sec.get("linkedin_url"),
        sec.get("linkedin"),
        *links,
    ):
        lu = normalize_linkedin_url(cand)
        if not lu:
            continue
        if "/in/" in lu and not li_personal:
            li_personal = lu
        elif not li_company:
            li_company = lu
    linkedin_url = li_personal or li_company

    x_handle = ""
    for cand in (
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
        *links,
    ):
        xh = _extract_x_handle_strict(cand)
        if xh:
            x_handle = xh
            break

    ig_handle = ""
    for cand in (
        row.get("instagram_url"),
        row.get("instagram_handle"),
        row.get("instagram"),
        row.get("manual_action_url"),
        row.get("url"),
        sec.get("instagram_url"),
        sec.get("instagram"),
        *links,
    ):
        igh = _extract_ig_handle_strict(cand)
        if igh:
            ig_handle = igh
            break

    email = ""
    for cand in (
        row.get("work_email"),
        row.get("email"),
        sec.get("work_email"),
        sec.get("email"),
    ):
        em = normalize_actionable_email(cand)
        if em:
            email = em
            break

    return {
        "wa_phone": wa_phone,
        "wa_url": f"https://wa.me/{wa_phone.lstrip('+')}" if wa_phone else "",
        "linkedin_url": linkedin_url,
        "x_handle": x_handle,
        "x_url": f"https://x.com/{x_handle}" if x_handle else "",
        "ig_handle": ig_handle,
        "ig_url": f"https://instagram.com/{ig_handle}" if ig_handle else "",
        "email": email,
    }


def _contact_dedup_key(tab: str, raw_contact: Any) -> str:
    s = _clean_str(raw_contact)
    if not s:
        return ""
    if tab in (TAB_WA_NON_US, TAB_WA_US):
        ph = _normalize_sync_phone(s)
        return f"wa:{ph.lstrip('+')}" if ph else ""
    if tab == TAB_X:
        xh = _extract_x_handle_strict(s)
        return f"x:{xh.casefold()}" if xh else ""
    if tab == TAB_IG:
        igh = _extract_ig_handle_strict(s)
        return f"ig:{igh.casefold()}" if igh else ""
    if tab == TAB_LINKEDIN:
        lu = normalize_linkedin_url(s)
        return f"li:{lu.casefold()}" if lu else ""
    if tab == TAB_EMAIL:
        em = _clean_str(s).lower()
        return f"email:{em}" if "@" in em else ""
    return s.casefold()


def _brand_dedup_key(brand: Any, site: Any = "") -> str:
    dom = domain_of(_clean_str(site)) if _clean_str(site) else ""
    if dom:
        return f"dom:{dom.lower()}"
    norm = re.sub(r"[^a-z0-9а-яё]+", "", _clean_str(brand).casefold())
    if len(norm) >= 3:
        return f"name:{norm}"
    return ""


def _tab_get_values(sheet_id: str, tab_a1: str, token: str, http_fn: Callable[..., dict[str, Any]], *, render: str | None = None) -> list[list[Any]]:
    q = urllib.parse.quote(tab_a1, safe="!:")
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/{q}"
    if render:
        url += f"?valueRenderOption={render}"
    res = http_fn("GET", url, token)
    return list(res.get("values") or [])


def _freshness_fetcher_factory(
    budget_guard_fn: Callable[..., bool] | None,
    cost_cb: Callable[..., None] | None,
    allow_paid_fallback: bool,
) -> tuple[Callable[[str, str], Any], Callable[..., Any]]:
    def _fetcher(platform: str, target: str) -> Any:
        if platform == "x":
            _st, payload = search_x_free(
                f"from:{target}",
                limit=5,
                lane="sheet_sync",
                allow_paid_fallback=allow_paid_fallback,
                budget_guard_fn=budget_guard_fn,
                cost_callback=cost_cb,
            )
            return payload
        if platform == "instagram":
            reels = fetch_instagram_reels_free(target, limit=3, lane="sheet_sync")
            if isinstance(reels, dict):
                return reels
            return fetch_instagram_profile_free(
                target,
                lane="sheet_sync",
                allow_paid_fallback=allow_paid_fallback,
                budget_guard_fn=budget_guard_fn,
                cost_callback=cost_cb,
            )
        return None

    def _prof_fetcher(target: str, **kwargs: Any) -> Any:
        return fetch_instagram_profile_free(
            target,
            lane="sheet_sync",
            allow_paid_fallback=allow_paid_fallback,
            budget_guard_fn=budget_guard_fn,
            cost_callback=cost_cb,
        )

    return _fetcher, _prof_fetcher


def collect_tab_candidates(
    db_rows: Sequence[Mapping[str, Any]],
    jsonl_rows: Sequence[Mapping[str, Any]] = (),
    *,
    existing_keys_by_tab: Mapping[str, set[str]],
    archived_social_keys: set[str] | frozenset[str] = frozenset(),
    contacted_db_keys: set[str] | frozenset[str] = frozenset(),
    max_new_per_tab: int = 250,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
    """Build filtered, deduplicated per-tab candidate dicts across all 6 outreach tabs."""
    stats: dict[str, int] = {
        "raw_input": len(db_rows) + len(jsonl_rows),
        "rejected_icp": 0,
        "skipped_existing_or_archive": 0,
    }
    by_tab: dict[str, list[dict[str, Any]]] = {t: [] for t in ALL_SYNC_TABS}
    seen_per_tab: dict[str, set[str]] = {t: set(existing_keys_by_tab.get(t) or set()) for t in ALL_SYNC_TABS}

    all_raw: list[tuple[str, Mapping[str, Any]]] = [("db", r) for r in db_rows] + [
        ("direct_x_jsonl", r) for r in jsonl_rows
    ]

    for origin, row in all_raw:
        company = _clean_str(row.get("company") or row.get("project") or row.get("name"))
        person_name = _clean_str(row.get("founder_name") or row.get("name"))
        if person_name.casefold() == company.casefold():
            person_name = ""
        username = _clean_str(row.get("username") or row.get("telegram_username")).lstrip("@")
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

        if segment == "ofm" or source.lower() in {"ofm_tg", "ofm_groups"}:
            stats["rejected_icp"] += 1
            continue

        if b2b_or_ofm_reject_reason(
            row, company=company, category=niche, text=desc, niche=niche, source=source
        ) or sniper_reject_reason(row, category=niche):
            stats["rejected_icp"] += 1
            continue

        ch = _extract_all_channel_contacts(row)
        if not any((ch["wa_url"], ch["linkedin_url"], ch["x_url"], ch["ig_url"], ch["email"])):
            continue

        exclusion_blob = f"{company} {person_name} {username} {ch['x_url']} {ch['ig_url']}"
        if _EXCLUDED_CLIENTS_RE.search(exclusion_blob):
            stats["rejected_icp"] += 1
            continue

        if not company and not dom:
            stats["rejected_icp"] += 1
            continue
        if not company and dom:
            company = dom.split(".")[0].capitalize()

        reject_reason = is_non_icp_agency_or_megacorp(
            company=company,
            domain=dom,
            url=site_raw,
            email=ch["email"] or _clean_str(row.get("work_email") or row.get("email")),
            text=f"{niche}\n{desc}",
            source=source,
        )
        if reject_reason:
            stats["rejected_icp"] += 1
            continue

        supply_blob = (
            "\n".join(p for p in (company, niche) if p)
            if (source == "linkedin_jobs" or segment in ("vacancy", "vacancy_assisted"))
            else "\n".join(p for p in (company, person_name, niche, desc, site_raw) if p)
        )
        if supply_blob and is_supply_side(supply_blob):
            stats["rejected_icp"] += 1
            continue

        wa_geo, wa_is_us = classify_phone_geo(ch["wa_phone"])
        geo = wa_geo if ch["wa_phone"] else "Global"
        if not dom and ch["email"]:
            dom = domain_of(f"https://{ch['email'].split('@', 1)[1]}")
        if geo == "Global" and (
            dom.endswith((".ae", ".sa", ".kw", ".qa", ".om", ".bh"))
            or any(g in desc.lower() for g in ("uae", "dubai", "saudi", "riyadh"))
        ):
            geo = "GCC"

        website = f"https://{dom}" if dom else (site_raw if site_raw.startswith("http") else "")
        category = _infer_category(source, niche, desc, geo)
        tier = _infer_tier(source, role, person_name, ch["email"], row)
        person_parts = [p for p in (person_name, role) if p]
        lpr = humanize_outreach_copy(", ".join(person_parts) if person_parts else "Founder")
        why_icp = sanitize_copy_text(desc[:220] or f"{category}: {niche or source}")
        first_msg = _build_safe_fallback_first_touch(company, category)
        brand_key = _brand_dedup_key(company, website)

        tab_assignments: list[tuple[str, str, str]] = []
        if ch["wa_url"]:
            tab_assignments.append((TAB_WA_US if wa_is_us else TAB_WA_NON_US, ch["wa_url"], ""))
        if ch["linkedin_url"]:
            tab_assignments.append((TAB_LINKEDIN, ch["linkedin_url"], ""))
        if ch["x_url"]:
            tab_assignments.append((TAB_X, ch["x_url"], ch["x_handle"]))
        if ch["ig_url"]:
            tab_assignments.append((TAB_IG, ch["ig_url"], ch["ig_handle"]))
        if ch["email"]:
            tab_assignments.append((TAB_EMAIL, ch["email"], ""))

        all_alt = [v for v in (ch["email"], ch["linkedin_url"], ch["x_url"], ch["ig_url"], ch["wa_url"]) if v]

        for tab_name, contact_val, social_handle in tab_assignments:
            if len(by_tab[tab_name]) >= max_new_per_tab:
                continue
            c_key = _contact_dedup_key(tab_name, contact_val)
            if not c_key:
                continue
            if contact_val.lower() in contacted_db_keys:
                stats["skipped_existing_or_archive"] += 1
                continue
            if tab_name in (TAB_X, TAB_IG) and c_key in archived_social_keys:
                stats["skipped_existing_or_archive"] += 1
                continue
            t_seen = seen_per_tab[tab_name]
            if c_key in t_seen or (brand_key and brand_key in t_seen):
                stats["skipped_existing_or_archive"] += 1
                continue

            t_seen.add(c_key)
            if brand_key:
                t_seen.add(brand_key)

            extra_chan = next((a for a in all_alt if a.lower() != contact_val.lower()), "")
            by_tab[tab_name].append(
                {
                    "tab": tab_name,
                    "handle": social_handle,
                    "tier": tier,
                    "geo": geo,
                    "category": category,
                    "company": company,
                    "lpr": lpr,
                    "contact": contact_val,
                    "extra_channel": extra_chan,
                    "website": website,
                    "why_icp": why_icp,
                    "first_msg": first_msg,
                    "source": source,
                }
            )

    return by_tab, stats


def _filter_social_candidates_by_freshness(
    cands: list[dict[str, Any]],
    *,
    platform: str,
    max_age_days: int = 60,
    budget_usd: float = 0.35,
    freshness_fn: Callable[..., dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], int, float]:
    if not cands:
        return [], 0, 0.0

    spend_lock = threading.Lock()
    spend_state = {"usd": 0.0}
    allow_paid = budget_usd > 0

    def _guard(*args: Any, **kwargs: Any) -> bool:
        est = 0.001
        for a in args:
            if isinstance(a, (int, float)) and not isinstance(a, bool):
                est = float(a)
                break
        if "cost_usd" in kwargs and kwargs["cost_usd"] is not None:
            est = float(kwargs["cost_usd"])
        elif "estimated_cost_usd" in kwargs and kwargs["estimated_cost_usd"] is not None:
            est = float(kwargs["estimated_cost_usd"])
        with spend_lock:
            return allow_paid and (spend_state["usd"] + est <= budget_usd + 1e-9)

    def _cost_cb(*args: Any, **kwargs: Any) -> None:
        cost = 0.0
        for a in reversed(args):
            if isinstance(a, (int, float)) and not isinstance(a, bool):
                cost = float(a)
                break
        if "cost_usd" in kwargs and kwargs["cost_usd"] is not None:
            cost = float(kwargs["cost_usd"])
        with spend_lock:
            spend_state["usd"] += cost

    fetcher, prof_fetcher = _freshness_fetcher_factory(_guard, _cost_cb, allow_paid)
    checker = freshness_fn or check_social_freshness

    def _check_one(idx: int, item: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        h = item.get("handle") or ""
        if not h:
            return idx, {"status": "unknown", "last_post_age_days": None}
        if freshness_fn is not None:
            res = checker(platform, h, max_age_days=max_age_days)
        else:
            res = checker(
                platform,
                h,
                max_age_days=max_age_days,
                fetcher_fn=fetcher,
                profile_fetcher_fn=prof_fetcher if platform == "instagram" else None,
                allow_paid_fallback=allow_paid,
                budget_guard_fn=_guard,
                cost_callback=_cost_cb,
            )
        return idx, dict(res or {})

    results_by_idx: dict[int, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(_check_one, i, c) for i, c in enumerate(cands)]
        for fut in as_completed(futs):
            i, r = fut.result()
            results_by_idx[i] = r

    kept: list[dict[str, Any]] = []
    skipped_stale = 0
    for i, c in enumerate(cands):
        fr = results_by_idx.get(i) or {}
        st = fr.get("status")
        if st in ("stale_post", "no_posts"):
            skipped_stale += 1
            continue
        age = fr.get("last_post_age_days")
        if age is not None and not isinstance(age, bool) and "[post:" not in c["why_icp"]:
            try:
                c = dict(c)
                c["why_icp"] = f"{c['why_icp']} [post: {max(0, int(round(float(age))))}d ago]".strip()
            except (TypeError, ValueError):
                pass
        kept.append(c)
    return kept, skipped_stale, round(spend_state["usd"], 5)


def _cand_to_sheet_row(c: Mapping[str, Any]) -> list[Any]:
    return [
        False,
        "Не писал",
        "",
        "",
        "",
        _safe_sheet_cell(c.get("tier") or "🟡 Tier-2"),
        _safe_sheet_cell(c.get("geo") or "Global"),
        _safe_sheet_cell(c.get("category") or "D2C / E-com"),
        _safe_sheet_cell(c.get("company") or ""),
        _safe_sheet_cell(c.get("lpr") or ""),
        _safe_sheet_cell(c.get("contact") or ""),
        _safe_sheet_cell(c.get("extra_channel") or ""),
        _safe_sheet_cell(c.get("website") or ""),
        _safe_sheet_cell(c.get("why_icp") or ""),
        _safe_sheet_cell(c.get("first_msg") or ""),
        _safe_sheet_cell(c.get("source") or ""),
    ]


def _ensure_email_tab_and_summary(
    sheet_id: str,
    token: str,
    sheets_by_title: dict[str, dict[str, Any]],
    http_fn: Callable[..., dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Create the `Email` tab and wire its live formula row into `Сводка` if missing."""
    created = False
    if TAB_EMAIL not in sheets_by_title:
        http_fn(
            "POST",
            f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}:batchUpdate",
            token,
            {
                "requests": [
                    {
                        "addSheet": {
                            "properties": {
                                "title": TAB_EMAIL,
                                "gridProperties": {"rowCount": 200, "columnCount": len(SYNC_SHEET_HEADERS), "frozenRowCount": 1},
                            }
                        }
                    }
                ]
            },
        )
        meta = http_fn(
            "GET",
            f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}?fields=sheets.properties",
            token,
        )
        sheets_by_title = {s["properties"]["title"]: s["properties"] for s in meta.get("sheets", [])}
        created = True

    email_vals = _tab_get_values(sheet_id, f"'{TAB_EMAIL}'!A1:P2", token, http_fn)
    email_sid = sheets_by_title[TAB_EMAIL]["sheetId"]
    if not email_vals or created:
        q = urllib.parse.quote(f"'{TAB_EMAIL}'!A1:P1", safe="!:")
        http_fn(
            "PUT",
            f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/{q}?valueInputOption=USER_ENTERED",
            token,
            {"range": f"'{TAB_EMAIL}'!A1:P1", "majorDimension": "ROWS", "values": [SYNC_SHEET_HEADERS]},
        )
        style_reqs: list[dict[str, Any]] = [
            {
                "repeatCell": {
                    "range": {"sheetId": email_sid, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": len(SYNC_SHEET_HEADERS)},
                    "cell": {
                        "userEnteredFormat": {
                            "backgroundColor": {"red": 0.118, "green": 0.161, "blue": 0.231},
                            "textFormat": {"bold": True, "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}},
                            "verticalAlignment": "MIDDLE",
                        }
                    },
                    "fields": "userEnteredFormat(backgroundColor,textFormat,verticalAlignment)",
                }
            }
        ]
        for idx, px in enumerate(_COL_WIDTHS_SYNC_PX):
            style_reqs.append(
                {
                    "updateDimensionProperties": {
                        "range": {"sheetId": email_sid, "dimension": "COLUMNS", "startIndex": idx, "endIndex": idx + 1},
                        "properties": {"pixelSize": px},
                        "fields": "pixelSize",
                    }
                }
            )
        http_fn("POST", f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}:batchUpdate", token, {"requests": style_reqs})

    if SUMMARY_TAB_NAME in sheets_by_title:
        sv_rows = _tab_get_values(sheet_id, f"'{SUMMARY_TAB_NAME}'!A1:J25", token, http_fn, render="FORMULA")
        has_email_row = any(r and str(r[0]).strip() == TAB_EMAIL for r in sv_rows)
        if not has_email_row:
            total_row_1idx: int | None = None
            for idx, r in enumerate(sv_rows, start=1):
                if r and "ИТОГО" in str(r[0]):
                    total_row_1idx = idx
                    break
            if total_row_1idx is not None and total_row_1idx >= 6:
                sv_sid = sheets_by_title[SUMMARY_TAB_NAME]["sheetId"]
                http_fn(
                    "POST",
                    f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}:batchUpdate",
                    token,
                    {
                        "requests": [
                            {
                                "insertDimension": {
                                    "range": {
                                        "sheetId": sv_sid,
                                        "dimension": "ROWS",
                                        "startIndex": total_row_1idx - 1,
                                        "endIndex": total_row_1idx,
                                    },
                                    "inheritFromBefore": True,
                                }
                            }
                        ]
                    },
                )
                email_row_num = total_row_1idx
                new_total_num = total_row_1idx + 1
                email_summary_row = [
                    TAB_EMAIL,
                    f"=COUNTA({TAB_EMAIL}!I2:I)",
                    f"=COUNTIF({TAB_EMAIL}!A2:A, TRUE)",
                    f'=COUNTIF({TAB_EMAIL}!B2:B, "Не писал")',
                    f'=COUNTIF({TAB_EMAIL}!B2:B, "Написал")',
                    f'=COUNTIF({TAB_EMAIL}!B2:B, "Жду ответа")',
                    f'=COUNTIF({TAB_EMAIL}!B2:B, "Ответил")',
                    f'=COUNTIF({TAB_EMAIL}!B2:B, "Созвон назначен")',
                    f'=COUNTIF({TAB_EMAIL}!B2:B, "Отказ")+COUNTIF({TAB_EMAIL}!B2:B, "Не ЦА")',
                    f'=COUNTIF({TAB_EMAIL}!F2:F, "🟢 Tier-1")',
                ]
                cols = ("B", "C", "D", "E", "F", "G", "H", "I", "J")
                total_summary_row = ["ИТОГО по вкладкам"] + [f"=SUM({c}5:{c}{email_row_num})" for c in cols]
                q_sv = urllib.parse.quote(f"'{SUMMARY_TAB_NAME}'!A{email_row_num}:J{new_total_num}", safe="!:")
                http_fn(
                    "PUT",
                    f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/{q_sv}?valueInputOption=USER_ENTERED",
                    token,
                    {
                        "range": f"'{SUMMARY_TAB_NAME}'!A{email_row_num}:J{new_total_num}",
                        "majorDimension": "ROWS",
                        "values": [email_summary_row, total_summary_row],
                    },
                )
    return sheets_by_title


def sync_manual_outreach_sheet(
    *,
    db_path: str | Path,
    direct_x_path: str | Path | None = None,
    sheet_id: str = MANUAL_OUTREACH_SHEET_ID,
    freshness_budget_usd: float = 0.35,
    max_new_per_tab: int = 250,
    dry_run: bool = False,
    token: str | None = None,
    http_fn: Callable[..., dict[str, Any]] | None = None,
    freshness_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Incrementally append new verified leads across all 6 manual outreach tabs."""
    eff_http = http_fn or _http_json
    eff_token = token or get_gsheets_token()
    if not eff_token:
        return {
            "ok": False,
            "skipped": True,
            "reason": "missing_gsheets_token",
            "added_by_tab": {},
            "skipped_stale": 0,
            "skipped_dup": 0,
            "spend_usd": 0.0,
        }

    meta = eff_http(
        "GET",
        f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}?fields=sheets.properties",
        eff_token,
    )
    sheets_by_title: dict[str, dict[str, Any]] = {
        s["properties"]["title"]: s["properties"] for s in meta.get("sheets", [])
    }

    existing_keys_by_tab: dict[str, set[str]] = {t: set() for t in ALL_SYNC_TABS}
    existing_row_counts: dict[str, int] = {t: 0 for t in ALL_SYNC_TABS}
    for tab in ALL_SYNC_TABS:
        if tab not in sheets_by_title:
            continue
        vals = _tab_get_values(sheet_id, f"'{tab}'!A1:P2000", eff_token, eff_http)
        existing_row_counts[tab] = len(vals)
        for row in vals[1:]:
            padded = list(row) + [""] * max(0, 16 - len(row))
            ck = _contact_dedup_key(tab, padded[10])
            bk = _brand_dedup_key(padded[8], padded[12])
            if ck:
                existing_keys_by_tab[tab].add(ck)
            if bk:
                existing_keys_by_tab[tab].add(bk)

    archived_social_keys: set[str] = set()
    if ARCHIVE_TAB_NAME in sheets_by_title:
        arch_vals = _tab_get_values(sheet_id, f"'{ARCHIVE_TAB_NAME}'!A1:S2000", eff_token, eff_http)
        for row in arch_vals[1:]:
            padded = list(row) + [""] * max(0, 19 - len(row))
            orig_tab = str(padded[0]).strip()
            # 3 archive prefix columns + 10th original header = index 13 (`Контакт (клик)`)
            ck = _contact_dedup_key(orig_tab, padded[13])
            if ck:
                archived_social_keys.add(ck)

    db_rows = load_sync_db_rows(db_path)
    jsonl_rows = load_direct_x_jsonl_rows(direct_x_path) if direct_x_path else []
    contacted_db_keys = load_already_contacted_keys(db_path)

    cands_by_tab, c_stats = collect_tab_candidates(
        db_rows,
        jsonl_rows,
        existing_keys_by_tab=existing_keys_by_tab,
        archived_social_keys=archived_social_keys,
        contacted_db_keys=contacted_db_keys,
        max_new_per_tab=max_new_per_tab,
    )

    skipped_stale_total = 0
    spend_total = 0.0
    eff_budget = 0.0 if dry_run else max(0.0, float(freshness_budget_usd))
    for tab, plat in ((TAB_X, "x"), (TAB_IG, "instagram")):
        if cands_by_tab[tab]:
            half_budget = round(eff_budget / 2.0, 4) if eff_budget > 0 else 0.0
            kept, st_cnt, spent = _filter_social_candidates_by_freshness(
                cands_by_tab[tab],
                platform=plat,
                max_age_days=60,
                budget_usd=half_budget,
                freshness_fn=freshness_fn,
            )
            cands_by_tab[tab] = kept
            skipped_stale_total += st_cnt
            spend_total = round(spend_total + spent, 5)

    added_by_tab: dict[str, int] = {t: len(cands_by_tab[t]) for t in ALL_SYNC_TABS}
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "sheet_id": sheet_id,
            "added_by_tab": added_by_tab,
            "skipped_stale": skipped_stale_total,
            "skipped_dup": c_stats["skipped_existing_or_archive"],
            "spend_usd": spend_total,
        }

    if any(added_by_tab.values()):
        if added_by_tab[TAB_EMAIL] > 0 or TAB_EMAIL not in sheets_by_title:
            sheets_by_title = _ensure_email_tab_and_summary(sheet_id, eff_token, sheets_by_title, eff_http)
            if existing_row_counts[TAB_EMAIL] == 0:
                existing_row_counts[TAB_EMAIL] = 1

        validation_reqs: list[dict[str, Any]] = []
        for tab in ALL_SYNC_TABS:
            items = cands_by_tab[tab]
            if not items or tab not in sheets_by_title:
                continue
            rows_payload = [_cand_to_sheet_row(c) for c in items]
            q_append = urllib.parse.quote(f"'{tab}'!A:P", safe="!:")
            eff_http(
                "POST",
                f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/{q_append}:append?valueInputOption=USER_ENTERED&insertDataOption=INSERT_ROWS",
                eff_token,
                {"majorDimension": "ROWS", "values": rows_payload},
            )
            sid = sheets_by_title[tab]["sheetId"]
            start_r = max(1, existing_row_counts[tab])
            end_r = start_r + len(rows_payload)
            validation_reqs.extend(
                [
                    {
                        "setDataValidation": {
                            "range": {"sheetId": sid, "startRowIndex": start_r, "endRowIndex": end_r, "startColumnIndex": 0, "endColumnIndex": 1},
                            "rule": {"condition": {"type": "BOOLEAN"}, "strict": True, "showCustomUi": True},
                        }
                    },
                    {
                        "setDataValidation": {
                            "range": {"sheetId": sid, "startRowIndex": start_r, "endRowIndex": end_r, "startColumnIndex": 1, "endColumnIndex": 2},
                            "rule": {
                                "condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": s} for s in OUTREACH_STATUSES]},
                                "strict": True,
                                "showCustomUi": True,
                            },
                        }
                    },
                ]
            )

        if validation_reqs:
            eff_http(
                "POST",
                f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}:batchUpdate",
                eff_token,
                {"requests": validation_reqs},
            )

    return {
        "ok": True,
        "dry_run": False,
        "sheet_id": sheet_id,
        "added_by_tab": added_by_tab,
        "skipped_stale": skipped_stale_total,
        "skipped_dup": c_stats["skipped_existing_or_archive"],
        "spend_usd": spend_total,
    }


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Append-only sync of SoftUGC leads into manual outreach Google Sheet.")
    parser.add_argument("--db", required=True, help="Path to CRM SQLite database.")
    parser.add_argument("--direct-x", default="", help="Optional path to direct_x_leads.jsonl.")
    parser.add_argument("--sheet-id", default=MANUAL_OUTREACH_SHEET_ID)
    parser.add_argument("--freshness-budget-usd", type=float, default=0.35)
    parser.add_argument("--max-new-per-tab", type=int, default=250)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    summary = sync_manual_outreach_sheet(
        db_path=args.db,
        direct_x_path=args.direct_x or None,
        sheet_id=args.sheet_id,
        freshness_budget_usd=args.freshness_budget_usd,
        max_new_per_tab=max(1, int(args.max_new_per_tab)),
        dry_run=bool(args.dry_run),
    )
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
