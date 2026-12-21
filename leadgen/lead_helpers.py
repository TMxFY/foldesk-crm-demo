#!/usr/bin/env python3
"""Pure zero-cost lead normalization, URL/contact extraction, and deduplication helpers.

Consolidates pure helpers previously scattered across deleted paid/legacy modules
(`tg_to_gsheet`, `treg_enrich`, `contact_waterfall`, `lead_dossier`).
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import json
import re
from typing import Any
from urllib.parse import unquote, urlparse

try:
    from leadgen.buyer_catalogs import is_public_site
    from leadgen.supply_side import (
        NON_BUYER_ROLES,
        has_insufficient_product_info,
        is_invalid_product_name,
        is_platform_or_social_url,
        is_rejected_buyer_category,
        is_supply_side,
    )
except ImportError:  # pragma: no cover - direct script execution fallback
    from buyer_catalogs import is_public_site  # type: ignore[no-redef]
    from supply_side import (  # type: ignore[no-redef]
        NON_BUYER_ROLES,
        has_insufficient_product_info,
        is_invalid_product_name,
        is_platform_or_social_url,
        is_rejected_buyer_category,
        is_supply_side,
    )

SKIP_HOSTS: set[str] = {
    "t.me", "telegram.me", "google.com", "bit.ly", "tinyurl.com", "linktr.ee",
    "producthunt.com", "linkedin.com", "twitter.com", "x.com", "youtube.com",
    "youtu.be", "instagram.com", "facebook.com", "calendar.app.google",
    "notion.site", "notion.so", "github.com", "behance.net",
    "apps.apple.com", "itunes.apple.com", "play.google.com", "tiktok.com",
    "whop.com", "apps.whop.com", "fonts.googleapis.com", "fonts.gstatic.com",
    "gstatic.com", "cloudflare.com", "cdn.jsdelivr.net",
    "licdn.com", "googleusercontent.com", "sensortower.com", "kalodata.com",
    "fastmoss.com", "pipiads.com", "apkpure.com", "uptodown.com",
    "softonic.com", "appbrain.com", "crunchbase.com", "zoominfo.com",
    "trustpilot.com", "amazon.com", "shop.app",
}

_TRACKING_SUBDOMAIN_LABELS = frozenset(
    {
        "lp", "t", "go", "get", "try", "shop", "store", "offer", "offers",
        "promo", "interview", "pages", "page", "click", "track", "link",
        "links", "m", "my", "web", "join", "start", "quiz", "blog", "info", "app",
    }
)
_MULTI_PART_PUBLIC_SUFFIXES = frozenset(
    {
        "co.uk", "org.uk", "ac.uk", "com.au", "net.au", "org.au", "com.br",
        "co.za", "co.nz", "com.sg", "co.il", "co.jp", "co.kr", "com.tr",
        "com.mx", "co.in", "com.ua", "com.ae",
    }
)

_GLUED_HTTP_SPLIT_RE = re.compile(r"(?i)(?<=.)(?=https?://)")
_GLUED_TRAILING_HTTP_RE = re.compile(r"(\.[a-z]{2,10})https?$", re.IGNORECASE)


def domain_of(url: str) -> str:
    """Extract clean hostname without www. or skip aggregator domains."""
    raw_in = str(url or "").strip()
    if not raw_in:
        return ""
    raw_in = _GLUED_HTTP_SPLIT_RE.split(raw_in, maxsplit=1)[0].strip()
    if not raw_in:
        return ""
    if "://" in raw_in:
        parsed = urlparse(raw_in)
        if parsed.scheme.lower() not in {"http", "https"}:
            return ""
    else:
        if ":" in raw_in.split("/", 1)[0]:
            return ""
        parsed = urlparse("https://" + raw_in)
    host = (parsed.hostname or "").lower().removeprefix("www.").rstrip(".")
    host = _GLUED_TRAILING_HTTP_RE.sub(r"\1", host)
    if not host or "." not in host:
        return ""
    if any(host == skip or host.endswith("." + skip) for skip in SKIP_HOSTS):
        return ""
    return host


def root_company_domain(url_or_domain: str) -> str:
    """Strip tracking/landing subdomains preserving apex domain."""
    host = domain_of(url_or_domain)
    if not host:
        raw = str(url_or_domain or "").strip().lower().removeprefix("www.")
        host = raw.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].rstrip(".")
    if not host or "." not in host:
        return host
    parts = [p for p in host.split(".") if p]
    if len(parts) < 3:
        return host
    suffix_len = 2 if ".".join(parts[-2:]) in _MULTI_PART_PUBLIC_SUFFIXES else 1
    while len(parts) > suffix_len + 1 and parts[0] in _TRACKING_SUBDOMAIN_LABELS:
        parts = parts[1:]
    return ".".join(parts)


def find_company_decision_maker(company: str, domain: str = "") -> dict[str, Any]:
    """Discover role-diverse decision-makers via multi_dm_waterfall when treg is enabled and ready."""
    import os

    if os.getenv("TREG_ENRICH", "1").strip().lower() in {"0", "false", "no"}:
        return {}
    try:
        from leadgen.multi_dm_waterfall import find_company_decision_makers
        from leadgen.treg_client import check_treg_ready
    except ImportError:  # pragma: no cover - direct script execution fallback
        from multi_dm_waterfall import find_company_decision_makers  # type: ignore[no-redef]
        from treg_client import check_treg_ready  # type: ignore[no-redef]
    if not check_treg_ready():
        return {}
    dms = find_company_decision_makers(company, domain, min_dms=2)
    if not dms:
        return {}
    primary = dms[0]
    contacts = primary.get("contacts") or {}
    return {
        "name": str(primary.get("name") or ""),
        "founder_name": str(primary.get("name") or ""),
        "role": str(primary.get("role") or ""),
        "founder_linkedin": str(contacts.get("linkedin") or ""),
        "founder_x": str(contacts.get("x") or ""),
        "username": str(contacts.get("tg") or "").lstrip("@"),
        "work_email": str(contacts.get("email") or ""),
        "email_verif_status": str(contacts.get("email_verif_status") or ""),
        "phone": str(contacts.get("phone_e164") or ""),
        "whatsapp": str(contacts.get("whatsapp_url") or ""),
        "decision_makers": dms,
    }


GOOD = {
    "CEX / биржа", "Проп трейдинг", "Медиа / контент", "DeFi / DEX",
    "Gaming / AI", "SaaS / AI app", "E-com / D2C", "Платёжки / финтех",
}
SELL_ROLES = {"Founder", "Marketing"}


def first_touch_for(category, project, their_angle="", source="", site=""):
    """Build SoftUGC canonical first touch."""
    try:
        from leadgen.outreach_copy import first_touch
    except ImportError:
        from outreach_copy import first_touch  # type: ignore[no-redef]
    return first_touch(
        project or "",
        their_angle or "",
        russian=False,
        source=source,
        category=category or "",
        site=site or "",
    )


_X_NOISE = {"home", "search", "explore", "i", "share", "intent", "hashtag", "compose"}
_X_HOSTS = {"x.com", "twitter.com", "mobile.twitter.com"}
_X_HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")

_EMAIL_RE = re.compile(r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}", re.I)
_BAD_EMAIL_LOCAL = {"noreply", "no-reply"}
_LI_IN_RE = re.compile(r"(?:https?://)?(?:[\w.]+\.)?linkedin\.com/in/([A-Za-z0-9\-_%]+)", re.I)
_LI_JOB_RE = re.compile(
    r"(?:https?://)?(?:[A-Za-z0-9-]+\.)*linkedin\.com/jobs/view/(?:[A-Za-z0-9\-_%]+-)?(\d+)(?=[/?#\s]|$)",
    re.I,
)
_WA_ME_RE = re.compile(r"(?:https?://)?(?:www\.)?wa\.me/(?:c/)?([%\d+][%\d\s().\-]*)", re.I)
_WA_PHONE_RE = re.compile(
    r"https?://(?:www\.)?(?:api\.whatsapp\.com|whatsapp\.com)/send(?:/)?\?[^#]*?\bphone=(\+?[%\d][%\d\s().\-]{6,})",
    re.I,
)
_WA_TEXT_E164_RE = re.compile(
    r"(?:whatsapp|wa)\s*(?:/\s*tel[^:\n]{0,18})?\s*[:\-–—]?\s*(\+\d[\d\s().\-]{6,17}\d)",
    re.I,
)
_STANDALONE_E164_RE = re.compile(r"^\+\d[\d\s().\-]{6,17}\d$")
_TOLLFREE_WA_PREFIXES = ("1800", "1833", "1844", "1855", "1866", "1877", "1888", "44800", "44808")
_TG_RE = re.compile(r"(?:t\.me|telegram\.me)/([A-Za-z0-9_]{4,})", re.I)
_SITE_SKIP = {"t.me", "telegram.me", "x.com", "twitter.com", "linkedin.com", "t.co", "bit.ly", "tinyurl.com", "youtu.be"}
_URL_RE = re.compile(r"https?://[^\s<>\]\)\"']+")


def telegram_username(r: Mapping[str, Any]) -> str:
    return str(r.get("username") or r.get("telegram_username") or "").strip().lstrip("@")


def _x_handle(value: Any, *, allow_bare: bool) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if "://" not in text and "/" not in text and "." not in text and " " not in text:
        if not allow_bare:
            return ""
        if _X_HANDLE.fullmatch(text) and text.casefold() not in _X_NOISE:
            return text
        return ""
    raw = text if "://" in text else "https://" + text
    parsed = urlparse(raw)
    host = (parsed.netloc or "").lower().removeprefix("www.")
    if host not in _X_HOSTS:
        return ""
    parts = [part for part in (parsed.path or "").split("/") if part]
    if not parts or not _X_HANDLE.fullmatch(parts[0]):
        return ""
    if parts[0].casefold() in _X_NOISE:
        return ""
    return parts[0]


def x_profile_url(r: Mapping[str, Any]) -> str:
    """Return https://x.com/{handle} from founder fields or verified X contacts."""
    for key in ("founder_x", "founder_twitter", "x_url", "twitter_url"):
        handle = _x_handle(r.get(key), allow_bare=True)
        if handle:
            return f"https://x.com/{handle}"
    for item in r.get("social_verified") or r.get("social_contacts") or []:
        if not isinstance(item, dict) or item.get("platform") != "x":
            continue
        handle = _x_handle(item.get("url") or item.get("handle"), allow_bare=True)
        if handle:
            return f"https://x.com/{handle}"
    return ""


def _digits(value: Any) -> str:
    return re.sub(r"\D", "", unquote(str(value or "")))


def _is_plausible_wa_digits(digits: str) -> bool:
    if not (8 <= len(digits) <= 15):
        return False
    if len(set(digits)) == 1 or digits.startswith("1234567") or digits.startswith(_TOLLFREE_WA_PREFIXES):
        return False
    return True


def whatsapp_urls(value: Any, *, exclude_prefixes: tuple[str, ...] = ()) -> list[str]:
    """Ordered unique https://wa.me/<digits> candidates extracted from value."""
    raw = str(value or "")
    if not raw.strip():
        return []
    found: list[tuple[int, str]] = []
    for regex in (_WA_ME_RE, _WA_PHONE_RE, _WA_TEXT_E164_RE):
        for match in regex.finditer(raw):
            digits = _digits(match.group(1))
            if _is_plausible_wa_digits(digits) and not (exclude_prefixes and digits.startswith(exclude_prefixes)):
                found.append((match.start(), digits))
    if not found and _STANDALONE_E164_RE.fullmatch(raw.strip()):
        digits = _digits(raw)
        if _is_plausible_wa_digits(digits) and not (exclude_prefixes and digits.startswith(exclude_prefixes)):
            found.append((0, digits))
    if not found:
        return []
    found.sort(key=lambda item: item[0])
    return [f"https://wa.me/{d}" for _, d in found]


def whatsapp_url(value: Any) -> str:
    urls = whatsapp_urls(value)
    return urls[0] if urls else ""


def normalize_e164(raw: str) -> str:
    """Normalize a raw phone string to E.164 ('+<7..15 digits>'), else ''."""
    text = str(raw or "").strip()
    if not text:
        return ""
    digits = re.sub(r"\D", "", text[2:] if text.startswith("00") else text)
    return f"+{digits}" if 7 <= len(digits) <= 15 else ""


def email_of_text(value: Any) -> str:
    """Extract first ordinary email address, skipping noreply and image names."""
    raw = str(value or "")
    raw = re.sub(r"\\?u003[ec]", " ", raw, flags=re.I)
    for match in _EMAIL_RE.finditer(raw):
        email = re.sub(r"^(?:\\?u003[ec]|u003[ec]|[<>])+", "", match.group(0).strip("._-"), flags=re.I)
        local, sep, domain = email.partition("@")
        if not sep or not domain or not local:
            continue
        if local.casefold() in _BAD_EMAIL_LOCAL:
            continue
        tail = raw[match.end():match.end() + 4].lower()
        if domain.casefold().endswith((".png", ".jpg")) or tail.startswith((".png", ".jpg")):
            continue
        return email
    return ""


def linkedin_in_url(value: Any) -> str:
    match = _LI_IN_RE.search(str(value or ""))
    if not match:
        return ""
    slug = match.group(1).strip("._-")
    return f"https://www.linkedin.com/in/{slug}" if slug else ""


def linkedin_job_url(value: Any) -> str:
    match = _LI_JOB_RE.search(str(value or ""))
    if not match or not match.group(1).isdigit():
        return ""
    return f"https://www.linkedin.com/jobs/view/{match.group(1)}"


def linkedin_of(r: Mapping[str, Any]) -> str:
    for key in ("founder_linkedin", "linkedin_url"):
        found = linkedin_in_url(r.get(key) or "")
        if found:
            return found
    for item in r.get("social_verified") or r.get("social_contacts") or []:
        if isinstance(item, dict) and item.get("platform") == "linkedin":
            found = linkedin_in_url(item.get("url") or "")
            if found:
                return found
    return ""


def norm_site(value: Any) -> str:
    text = str(value or "").strip().lower()
    text = re.sub(r"^https?://", "", text)
    text = re.sub(r"^www\.", "", text).rstrip("/")
    host = text.split("/", 1)[0]
    if not text or host in _SITE_SKIP or host.endswith(".t.co"):
        return ""
    return text


def site_of(r: Mapping[str, Any]) -> str:
    return norm_site(r.get("project_url") or "")


def _walk_text(value: Any, into: list[str]) -> None:
    if isinstance(value, str):
        if value.strip():
            into.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            _walk_text(item, into)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _walk_text(item, into)


_HARVEST_KEYS = ("bio", "sample", "what_they_do", "web_desc", "about", "links", "project_url")
_HARVEST_SKIP = {"whatsapp", "work_email", "founder_linkedin"}


def _lead_blob(lead: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for key in _HARVEST_KEYS:
        if key in lead:
            _walk_text(lead.get(key), parts)
    for key, value in lead.items():
        if key in _HARVEST_KEYS or key in _HARVEST_SKIP:
            continue
        _walk_text(value, parts)
    return "\n".join(parts)


def linkedin_job_of(r: Any) -> str:
    if not isinstance(r, dict):
        return linkedin_job_url(r)
    found = linkedin_job_url(r.get("job_url") or "")
    return found or linkedin_job_url(_lead_blob(r))


def _catalog_site_url(out: Mapping[str, Any]) -> str:
    source = str(out.get("source") or "")
    if not (
        source.startswith("catalog_")
        or source in (
            "meta_ads", "tma_apps", "tg_ad_spy", "tg_channel_graph",
            "whop_content_rewards", "tiktok_ads", "tiktok_shop",
        )
    ):
        return ""
    return is_public_site(str(out.get("project_url") or out.get("site") or ""))


def contact_of(r: Mapping[str, Any]) -> str:
    u = telegram_username(r)
    if u:
        return f"https://t.me/{u}"
    wa = whatsapp_url(r.get("whatsapp") or "")
    if wa:
        return wa
    email = email_of_text(r.get("work_email") or "")
    if email:
        return email
    linkedin = linkedin_of(r)
    if linkedin:
        return linkedin
    job = linkedin_job_of(r)
    if job:
        return job
    x = x_profile_url(r)
    if x:
        return x
    return _catalog_site_url(r)


def keep_for_sheet(r: Mapping[str, Any]) -> bool:
    """True ONLY when the row has an actionable contact and passes buyer & B2C gates."""
    if not contact_of(r):
        return False
    cat = str(r.get("category") or r.get("niche") or "").strip()
    if is_rejected_buyer_category(cat):
        return False
    blob = "\n".join(
        str(x)
        for x in (
            r.get("name") or "", r.get("company") or "", r.get("project") or "",
            r.get("bio") or "", r.get("sample") or "", r.get("what_they_do") or "",
            r.get("their_angle") or "",
        )
        if x
    )
    if is_supply_side(blob) or has_insufficient_product_info(blob):
        return False
    proj = str(r.get("project") or r.get("company") or r.get("name") or "").strip()
    if is_invalid_product_name(proj):
        return False

    roles = {str(x).strip() for x in (r.get("roles") or []) if str(x or "").strip()}
    single_role = str(r.get("role") or "").strip()
    if single_role:
        roles.add(single_role)
    if roles:
        if roles & SELL_ROLES:
            return True
        if roles & NON_BUYER_ROLES:
            return False
        return False

    source = str(r.get("source") or r.get("lead_source") or "").strip().lower()
    return source.startswith("catalog_") or source in {
        "yc", "yc_ph", "product hunt", "betalist", "microlaunch", "uneed",
        "indiehackers", "meta_ads", "tg_ad_spy", "tg_channel_graph",
        "whop_content_rewards", "tiktok_ads", "tiktok_shop",
        "whop", "app_store", "app_stores", "ats_hiring", "ph_detailed",
        "d2c_whatsapp",
    }


def _is_email_contact(contact: Any) -> bool:
    text = str(contact or "").strip()
    if text.lower().startswith("mailto:"):
        text = text[7:].strip()
    email = email_of_text(text)
    return bool(email) and text.casefold() == email.casefold()


def _contact_route(contact: Any) -> str:
    text = str(contact or "").strip()
    low = text.lower()
    if "t.me" in low or "telegram.me" in low:
        return "tg"
    if whatsapp_url(text) or _is_email_contact(text) or linkedin_in_url(text) or linkedin_job_url(text):
        return "direct"
    if "x.com" in low and _x_handle(text, allow_bare=False):
        return "x"
    if low.startswith("https://") and norm_site(text):
        return "direct"
    return ""


def route_rows(values: list[list[Any]]) -> tuple[list[list[Any]], list[list[Any]], list[list[Any]]]:
    tg_rows: list[list[Any]] = []
    x_rows: list[list[Any]] = []
    direct_rows: list[list[Any]] = []
    for row in values or []:
        kind = _contact_route(row[6] if len(row) > 6 else "")
        if kind == "tg":
            tg_rows.append(row)
        elif kind == "direct":
            direct_rows.append(row)
        elif kind == "x":
            x_rows.append(row)
    return tg_rows, x_rows, direct_rows


def _job_url_on_row(out: Mapping[str, Any]) -> str:
    found = linkedin_job_url(out.get("job_url") or "")
    if found:
        return found
    for item in out.get("links") or []:
        found = linkedin_job_url(item)
        if found:
            return found
    return ""


def _admit_direct_row(out: dict[str, Any], social_rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    wa = whatsapp_url(out.get("whatsapp") or out.get("phone") or "")
    email = email_of_text(str(out.get("work_email") or ""))
    linkedin = linkedin_in_url(out.get("founder_linkedin") or "") or linkedin_in_url(out.get("linkedin_url") or "")
    if not linkedin:
        for social in social_rows or []:
            if isinstance(social, dict) and social.get("platform") == "linkedin":
                linkedin = linkedin_in_url(social.get("url") or "")
                if linkedin:
                    break
    job = _job_url_on_row(out)
    if not (wa or email or linkedin or job):
        site = _catalog_site_url(out)
        if not site:
            return None
        out.pop("telegram_url", None)
        out.pop("telegram_username", None)
        out.pop("founder_x", None)
        out.pop("founder_twitter", None)
        out["username"] = ""
        links = [
            item for item in (out.get("links") or [])
            if "t.me/" not in str(item) and "telegram.me/" not in str(item)
            and "://x.com/" not in str(item).lower() and "://twitter.com/" not in str(item).lower()
        ]
        links.append(site)
        out["links"] = list(dict.fromkeys(links))
        out["project_url"] = site
        out["contact_url"] = site
        out["contact_channels"] = ["site"]
        out.pop("social_verified", None)
        out["source"] = out.get("source") or "catalog"
        out["icp_match"] = True
        return out
    out.pop("telegram_url", None)
    out.pop("telegram_username", None)
    out.pop("founder_x", None)
    out.pop("founder_twitter", None)
    out["username"] = ""
    links = [
        item for item in (out.get("links") or [])
        if "t.me/" not in str(item) and "telegram.me/" not in str(item)
    ]
    channels: list[str] = []
    if wa:
        out["whatsapp"] = wa
        wa_digits = re.sub(r"\D", "", wa)
        if wa_digits:
            out["phone"] = f"+{wa_digits}"
        links.append(wa)
        channels.append("whatsapp")
    if email:
        out["work_email"] = email
        channels.append("email")
    if linkedin:
        out["founder_linkedin"] = linkedin
        links.append(linkedin)
        channels.append("linkedin")
    if job:
        out["job_url"] = job
        links.append(job)
        if "linkedin" not in channels:
            channels.append("linkedin")
    out["links"] = list(dict.fromkeys(links))
    out["contact_url"] = wa or email or linkedin or job
    out["contact_channels"] = channels
    kept_social = [
        s for s in (social_rows or [])
        if isinstance(s, dict) and s.get("platform") == "linkedin" and linkedin_in_url(s.get("url") or "")
    ]
    if kept_social:
        out["social_verified"] = kept_social
    else:
        out.pop("social_verified", None)
    out["source"] = out.get("source") or "creator_external"
    out["icp_match"] = True
    return out


def admit_discovered_row(row: Any) -> dict[str, Any] | None:
    """Admit external/social discovery. Telegram wins; else X; else direct contact."""
    if not isinstance(row, dict):
        return None
    out = dict(row)
    verified = out.get("telegram_verified") or []
    contact = verified[0] if verified and isinstance(verified[0], dict) else {}
    username = str(contact.get("username") or "").strip().lstrip("@")
    if not username:
        bare = str(out.get("username") or out.get("telegram_username") or "").strip().lstrip("@")
        if re.fullmatch(r"[A-Za-z0-9_]{4,32}", bare):
            username = bare
    social_rows = [
        item for item in (out.get("social_verified") or out.get("social_contacts") or [])
        if isinstance(item, dict) and item.get("platform") in {"x", "linkedin"} and item.get("url")
    ]
    if username:
        out["username"] = username
        out["telegram_username"] = username
        out["telegram_url"] = contact.get("url") or f"https://t.me/{username}"
        links = list(out.get("links") or [])
        links.append(out["telegram_url"])
        for social in social_rows:
            key = "founder_x" if social["platform"] == "x" else "founder_linkedin"
            out[key] = social["url"]
            out["social_verified"] = social_rows
            links.append(social["url"])
        out["links"] = list(dict.fromkeys(links))
        out["contact_url"] = out["telegram_url"]
        out["contact_channels"] = list(dict.fromkeys(
            ["telegram"] + [item.get("platform") for item in social_rows if item.get("platform")]
        ))
        out["source"] = out.get("source") or "creator_external"
        out["icp_match"] = True
        return out

    profile = x_profile_url(out)
    if not profile:
        return _admit_direct_row(out, social_rows)
    out.pop("telegram_url", None)
    out.pop("telegram_username", None)
    out["username"] = ""
    links = [
        item for item in (out.get("links") or [])
        if "t.me/" not in str(item) and "telegram.me/" not in str(item)
    ]
    links.append(profile)
    for social in social_rows:
        if social.get("platform") == "linkedin":
            out["founder_linkedin"] = social["url"]
            links.append(social["url"])
    out["links"] = list(dict.fromkeys(links))
    out["founder_x"] = profile
    out["founder_twitter"] = profile
    out["contact_url"] = profile
    channels: list[str] = []
    wa_on_x = whatsapp_url(out.get("whatsapp") or out.get("phone") or "")
    if wa_on_x:
        out["whatsapp"] = wa_on_x
        wa_digits = re.sub(r"\D", "", wa_on_x)
        if wa_digits:
            out["phone"] = f"+{wa_digits}"
        links.append(wa_on_x)
        out["links"] = list(dict.fromkeys(links))
        channels.append("whatsapp")
    for social in social_rows:
        platform = social.get("platform")
        if platform and platform != "telegram" and platform not in channels:
            channels.append(platform)
    if "x" not in channels:
        channels.insert(0, "x")
    out["contact_channels"] = channels
    if social_rows:
        out["social_verified"] = social_rows
    out["source"] = out.get("source") or "creator_external"
    out["icp_match"] = True
    return out


def _row_has_telegram(row: Mapping[str, Any]) -> bool:
    if str(row.get("username") or "").strip().lstrip("@"):
        return True
    if str(row.get("telegram_username") or "").strip().lstrip("@"):
        return True
    blobs = [row.get("telegram_url") or ""]
    blobs.extend(row.get("links") or [])
    verified = row.get("telegram_verified") or []
    if isinstance(verified, list):
        for item in verified:
            if isinstance(item, dict):
                blobs.append(item.get("username") or "")
                blobs.append(item.get("url") or "")
    for blob in blobs:
        text = str(blob or "").strip()
        if text and _TG_RE.search(text if "/" in text else "https://t.me/" + text.lstrip("@")):
            return True
    return False


def _row_has_x(row: Mapping[str, Any]) -> bool:
    for key in ("founder_x", "founder_twitter", "x_url", "twitter_url"):
        if str(row.get(key) or "").strip():
            return True
    for item in list(row.get("social_verified") or []) + list(row.get("social_contacts") or []):
        if isinstance(item, dict) and item.get("platform") == "x" and (item.get("url") or item.get("handle")):
            return True
    return False


def is_x_only_row(row: Any) -> bool:
    return isinstance(row, dict) and _row_has_x(row) and not _row_has_telegram(row)


def is_direct_only_row(row: Any) -> bool:
    if not isinstance(row, dict) or _row_has_telegram(row) or _row_has_x(row):
        return False
    if linkedin_of(row) or linkedin_job_url(row.get("job_url") or "") or linkedin_job_url(contact_of(row)):
        return True
    if email_of_text(row.get("work_email") or "") or whatsapp_url(row.get("whatsapp") or "") or _catalog_site_url(row):
        return True
    return False


def _skips_master(row: Any) -> bool:
    return is_x_only_row(row) or is_direct_only_row(row)


def _contact_values(row: Mapping[str, Any]) -> set[str]:
    found: set[str] = set()
    for key in ("telegram_url", "founder_x", "founder_twitter", "founder_linkedin"):
        value = str(row.get(key) or "").rstrip("/").lower()
        if value:
            found.add(value)
    return found


def merge_master_rows(master_rows: list[Any], raw_rows: list[Any], legacy_ids: Iterable[Any] = ()) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    seen = set(legacy_ids or ())
    seen_usernames: set[str] = set()
    seen_projects: set[str] = set()
    seen_contacts: set[str] = set()
    for old in master_rows or []:
        if not isinstance(old, dict) or _skips_master(old):
            continue
        old_id = old.get("id")
        if old_id not in (None, "", 0):
            seen.add(old_id)
        username = str(old.get("username") or "").lstrip("@").lower()
        if username:
            seen_usernames.add(username)
        project = str(old.get("project_url") or "").rstrip("/").lower()
        if project and not is_platform_or_social_url(project):
            seen_projects.add(project)
        seen_contacts.update(_contact_values(old))
    master_new: list[dict[str, Any]] = []
    downstream: list[dict[str, Any]] = []
    for row in raw_rows or []:
        if not isinstance(row, dict):
            continue
        if "_update_sent" in row or "_flood_wait_seconds" in row:
            continue
        if _skips_master(row):
            downstream.append(row)
            continue
        row_id = row.get("id")
        has_valid_id = row_id not in (None, "", 0)
        username = str(row.get("username") or "").lstrip("@").lower()
        raw_project = str(row.get("project_url") or "").rstrip("/").lower()
        project = "" if (not raw_project or is_platform_or_social_url(raw_project)) else raw_project
        contacts = _contact_values(row)
        if ((has_valid_id and row_id in seen) or (username and username in seen_usernames)
                or (project and project in seen_projects) or contacts & seen_contacts):
            continue
        if has_valid_id:
            seen.add(row_id)
        master_new.append(row)
        downstream.append(row)
        if username:
            seen_usernames.add(username)
        if project:
            seen_projects.add(project)
        seen_contacts.update(contacts)
    return master_new, downstream


def apply_master_merge(raw_path: str, master_path: str, *, commit_master: bool = True) -> int:
    master_rows: list[Any] = []
    legacy_ids: set[int] = set()
    try:
        master_file = open(master_path, encoding="utf-8")
    except FileNotFoundError:
        master_file = None
    if master_file is not None:
        with master_file as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    old = json.loads(line)
                except json.JSONDecodeError:
                    try:
                        legacy_ids.add(int(line))
                    except ValueError:
                        pass
                    continue
                if isinstance(old, dict):
                    master_rows.append(old)
                else:
                    try:
                        legacy_ids.add(int(old))
                    except (TypeError, ValueError):
                        pass
    raw_rows: list[Any] = []
    with open(raw_path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                raw_rows.append(json.loads(line))
    master_new, downstream = merge_master_rows(master_rows, raw_rows, legacy_ids=legacy_ids)
    if commit_master and master_new:
        with open(master_path, "a", encoding="utf-8") as handle:
            for row in master_new:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    with open(raw_path + ".new", "w", encoding="utf-8") as handle:
        for row in downstream:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return len(downstream)


# --- Email ranking helpers (from contact_waterfall) ---
_IMAGE_OR_ASSET_EXTS = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".css",
    ".js", ".woff", ".woff2", ".ttf", ".eot", ".pdf", ".zip",
)
_AUTOMATED_LOCALS = frozenset(
    {
        "noreply", "no-reply", "no_reply", "donotreply", "do-not-reply", "do_not_reply",
        "bounce", "bounces", "mailer-daemon", "mailerdaemon", "postmaster", "daemon",
        "auto", "automated", "autoreply", "auto-reply", "auto_reply", "notification",
        "notifications", "unsubscribe", "abuse", "webmaster", "hostmaster",
    }
)
_DISPOSABLE_HOSTS = frozenset(
    {
        "sentry.io", "wixpress.com", "example.com", "example.org", "example.net",
        "test.com", "localhost", "invalid", "domain.com", "yourdomain.com",
        "company.com", "website.com", "email.com", "mailinator.com", "guerrillamail.com",
        "tempmail.com", "temp-mail.org", "10minutemail.com", "trashmail.com", "yopmail.com",
        "sharklasers.com", "dispostable.com", "getnada.com", "throwawaymail.com",
        "mailsac.com", "noreply.github.com",
    }
)
_EXEC_LOCALS = frozenset(
    {"ceo", "founder", "cofounder", "co-founder", "owner", "cmo", "growth", "marketing", "partnerships", "collab", "bd"}
)
_GENERIC_BUCKET_LOCALS = frozenset(
    {
        "support", "help", "info", "contact", "hello", "hi", "team", "sales",
        "admin", "privacy", "legal", "press", "billing", "office", "hr",
        "careers", "jobs", "security", "dmca",
    }
)
_WARM_GENERIC_LOCALS = frozenset({"hello", "hi", "team", "contact", "info"})
_FALLBACK_GENERIC_LOCALS = frozenset({"support", "help", "privacy", "legal"})
_EMAIL_FULL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def _clean_email_candidate(raw: Any) -> str:
    text = unquote(str(raw or "")).strip()
    if not text:
        return ""
    if text.lower().startswith("mailto:"):
        text = text[7:]
    return text.split("?", 1)[0].split("#", 1)[0].strip("<>\"'()[]{}.,;: ").lower()


def _is_disposable_or_bogus_email(email: str) -> bool:
    if not email or "@" not in email or ".." in email or not _EMAIL_FULL_RE.fullmatch(email):
        return True
    local, _, host = email.partition("@")
    if not local or not host or local.startswith(".") or local.endswith(".") or host.startswith(".") or host.endswith("."):
        return True
    if email.endswith(_IMAGE_OR_ASSET_EXTS) or host.endswith(_IMAGE_OR_ASSET_EXTS):
        return True
    if "sentry" in host or "wixpress" in host:
        return True
    for bad_host in _DISPOSABLE_HOSTS:
        if host == bad_host or host.endswith("." + bad_host):
            return True
    local_base = local.split("+", 1)[0]
    local_norm = re.sub(r"[-_.]+", "", local_base)
    if local_base in _AUTOMATED_LOCALS or local_norm in _AUTOMATED_LOCALS:
        return True
    if local_base.startswith(("noreply", "no-reply", "no_reply", "donotreply", "do-not-reply", "mailer-daemon", "bounce")):
        return True
    return bool(re.fullmatch(r"[0-9a-f]{16,}", local_norm))


def _is_personal_or_exec_email(email: str) -> bool:
    clean = _clean_email_candidate(email)
    if _is_disposable_or_bogus_email(clean):
        return False
    local, _, _host = clean.partition("@")
    local_base = local.split("+", 1)[0]
    local_norm = re.sub(r"[-_.]+", "", local_base)
    if local_base in _EXEC_LOCALS or local_norm in _EXEC_LOCALS:
        return True
    if local_base in _GENERIC_BUCKET_LOCALS or local_norm in _GENERIC_BUCKET_LOCALS:
        return False
    alpha_tokens = re.findall(r"[a-z]+", local_base)
    if not alpha_tokens or alpha_tokens[0] in _GENERIC_BUCKET_LOCALS:
        return False
    if all(tok in (_GENERIC_BUCKET_LOCALS | {"us", "eu", "uk", "hq", "mail"}) for tok in alpha_tokens):
        return False
    return any(len(tok) >= 3 and tok not in _GENERIC_BUCKET_LOCALS for tok in alpha_tokens)


def _normalize_target_domain(domain: str) -> str:
    raw = str(domain or "").strip().lower().removeprefix("www.")
    if not raw:
        return ""
    if "://" in raw or "/" in raw:
        dom = domain_of(raw)
        if dom:
            return dom
        try:
            return (urlparse(raw if "://" in raw else f"https://{raw}").hostname or "").lower().removeprefix("www.")
        except ValueError:
            return ""
    return raw


def _score_email_tuple(email: str, target_domain: str, idx: int) -> tuple[int, int, int] | None:
    clean = _clean_email_candidate(email)
    if _is_disposable_or_bogus_email(clean):
        return None
    local, _, host = clean.partition("@")
    local_base = local.split("+", 1)[0]
    local_norm = re.sub(r"[-_.]+", "", local_base)
    dom_match = bool(host and target_domain and (host == target_domain or host.endswith("." + target_domain)))
    personal = _is_personal_or_exec_email(clean)
    if dom_match and personal:
        if local_base in {"founder", "cofounder", "co-founder", "ceo", "owner"} or local_norm in {"founder", "cofounder", "ceo", "owner"}:
            sub = 3
        elif local_base not in _EXEC_LOCALS and local_norm not in _EXEC_LOCALS:
            sub = 2
        else:
            sub = 1
        return (100, sub, -idx)
    if dom_match and (local_base in _WARM_GENERIC_LOCALS or local_norm in _WARM_GENERIC_LOCALS):
        sub = 5 - ["hello", "hi", "team", "contact", "info"].index(local_base) if local_base in _WARM_GENERIC_LOCALS else 1
        return (70, sub, -idx)
    if not dom_match and personal:
        return (45, 2 if local_base not in _EXEC_LOCALS else 1, -idx)
    if dom_match and local_base in (_GENERIC_BUCKET_LOCALS - _WARM_GENERIC_LOCALS - _FALLBACK_GENERIC_LOCALS):
        return (30, 1, -idx)
    if not dom_match and local_base in _WARM_GENERIC_LOCALS:
        return (25, 1, -idx)
    if local_base in _FALLBACK_GENERIC_LOCALS or local_norm in _FALLBACK_GENERIC_LOCALS:
        sub = 2 if local_base in {"support", "help"} else 1
        return (15, sub, -idx)
    return (15, 0, -idx)


def rank_and_pick_best_email(emails: Iterable[str], domain: str = "") -> str:
    """Rank clean email candidates and return the highest-scoring address, or ''."""
    items: Iterable[str] = [emails] if isinstance(emails, str) else (() if emails is None else emails)
    target_domain = _normalize_target_domain(domain)
    best_rank: tuple[int, int, int] | None = None
    best_email = ""
    seen: set[str] = set()
    for idx, raw in enumerate(items):
        clean = _clean_email_candidate(raw)
        if not clean or clean in seen:
            continue
        seen.add(clean)
        scored = _score_email_tuple(clean, target_domain, idx)
        if scored is not None and (best_rank is None or scored > best_rank):
            best_rank = scored
            best_email = clean
    return best_email


# --- Mojibake & branch helpers (from lead_dossier) ---
_MOJIBAKE_DETECT_RE = re.compile(r"[ÐÑ][\x80-\xbf]|â\x80|Ð (?=[ÐÑÃâ])|Ñ (?=[ÐÑÃâ])")


def _decode_utf8_lenient_bytes(raw: bytes) -> str:
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        b0 = raw[i]
        if b0 < 0x80:
            out.append(chr(b0))
            i += 1
            continue
        if 0xC2 <= b0 <= 0xDF and i + 1 < n and 0x80 <= raw[i + 1] <= 0xBF:
            out.append(raw[i : i + 2].decode("utf-8"))
            i += 2
            continue
        if 0xE0 <= b0 <= 0xEF and i + 2 < n and 0x80 <= raw[i + 1] <= 0xBF and 0x80 <= raw[i + 2] <= 0xBF:
            try:
                out.append(raw[i : i + 3].decode("utf-8"))
                i += 3
                continue
            except UnicodeDecodeError:
                pass
        if 0xF0 <= b0 <= 0xF4 and i + 3 < n and all(0x80 <= raw[i + k] <= 0xBF for k in (1, 2, 3)):
            try:
                out.append(raw[i : i + 4].decode("utf-8"))
                i += 4
                continue
            except UnicodeDecodeError:
                pass
        out.append(chr(b0))
        i += 1
    return "".join(out)


def fix_utf8_mojibake(text: str) -> str:
    """Recover UTF-8 text accidentally decoded as ISO-8859-1/Latin-1."""
    s = str(text or "")
    if not s or not _MOJIBAKE_DETECT_RE.search(s):
        return s
    s = re.sub(r"Ñ (?=[ÐÑÃâ])", "Ñ\x85", s)
    s = re.sub(r"Ð (?=[ÐÑÃâ])", "Ð\xa0", s)

    def _decode_run(match: re.Match[str]) -> str:
        chunk = match.group(0)
        if not _MOJIBAKE_DETECT_RE.search(chunk):
            return chunk
        raw = chunk.encode("latin-1")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return _decode_utf8_lenient_bytes(raw)

    return re.sub(r"[\x00-\xff]+", _decode_run, s)


def select_outreach_branch(dossier: Mapping[str, Any]) -> str:
    """Select Step 1 outreach branch ('A' | 'B' | 'C') strictly from verified dossier facts."""
    meta = dossier.get("meta_ads") if isinstance(dossier.get("meta_ads"), Mapping) else {}
    pixels = dossier.get("pixels") if isinstance(dossier.get("pixels"), Mapping) else {}
    app_store = dossier.get("app_store") if isinstance(dossier.get("app_store"), Mapping) else {}
    active_ads = int(meta.get("active_ads_count") or 0)
    if active_ads > 0 or bool(pixels.get("meta_pixel")):
        return "A"
    has_store = bool(
        int(app_store.get("rating_count") or 0) > 0
        or str(app_store.get("app_name") or "").strip()
        or str(app_store.get("store_url") or "").strip()
    )
    return "B" if has_store else "C"
