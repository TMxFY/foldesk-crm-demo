#!/usr/bin/env python3
"""Bounded contact waterfall for SoftUGC leads (Tier 1 free + Layer 0.5 monid + Tier 2 treg).

Tier 1 (free):
  - Bounded crawl of lead project domain (root + up to 2 discovered
    contact/about/team links or /contact, /about, /terms probes, max 4 internal
    pages) plus up to 2 bio-hub pages (linktr.ee, linktree.com, beacons.ai,
    carrd.co, solo.to).
  - Ranks and upgrades emails via rank_and_pick_best_email.
  - Fills missing X, LinkedIn /in/, TG @username, WhatsApp, Instagram.
  - Falls back to up to 2 decision makers (find_company_decision_makers) when
    founder LinkedIn is missing, storing the 2nd DM in secondary_contact_json.
  - Runs tg_identity_bridge.bridge_lead_to_telegram to resolve personal TG.

Layer 0.5 (monid FB/IG business contact):
  - Runs when TG and WhatsApp are still missing and FB page or IG handle is present:
    anyapi /facebook.page_contact (route="giraffe") and
    anyapi /instagram.profile_contact (route="octopus" -> fallback "chameleon").

Tier 2 (paid treg email + phone waterfall, $0.04/lead default or $0.15 super-whale):
  - Runs for icp_score >= 80 leads whenever BOTH TG and WhatsApp are still missing
    (X and email NEVER block finding a mobile phone for WA/TG).
  - Discovers missing DM LinkedIn/email via leadmagic/crawl4ai/blitzapi and re-probes
    Telegram identity bridge once.
  - Phone waterfall per DM (up to 2 DMs):
      a) contactout.people.phone.available ($0 pre-check; if explicitly False,
         still tries crawl4ai $0.00095 and caps treg.people.phone.find at <= $0.01
         unless super-whale)
      b) crawl4ai.people.phone.find ($0.00095 explicit endpoint)
      c) treg.people.phone.find (POST, X-Treg-Route-Max-Cost: <remaining_cap>)
  - Free HLR line-type filter (hlrlookup.people.phone.validate, $0):
    drops LANDLINE / TOLL_FREE; keeps MOBILE / FIXED_LINE_OR_MOBILE / unknown.
"""
from __future__ import annotations

import argparse
import html as html_mod
import inspect
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import socket
import sys
import threading
import time
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import unquote, urljoin, urlparse

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from leadgen import treg_enrich as _treg_enrich_mod
    from leadgen.monid_client import check_monid_ready, run_monid
    from leadgen.monid_free_social import (
        fetch_instagram_profile_free,
        fetch_tiktok_profile_free,
        fetch_x_profile_free,
        fetch_youtube_channel_free,
        is_monid_free_enabled,
    )
    from leadgen.treg_client import call as treg_call, check_treg_ready, walk_strings
    from leadgen.treg_enrich import domain_of, find_company_decision_maker, root_company_domain
    from leadgen.tg_identity_bridge import bridge_lead_to_telegram
    from leadgen.tg_to_gsheet import linkedin_in_url, whatsapp_url, x_profile_url
    from leadgen.waha_client import check_whatsapp_exists, is_us_phone
except ImportError:
    import treg_enrich as _treg_enrich_mod
    from monid_client import check_monid_ready, run_monid
    from monid_free_social import (
        fetch_instagram_profile_free,
        fetch_tiktok_profile_free,
        fetch_x_profile_free,
        fetch_youtube_channel_free,
        is_monid_free_enabled,
    )
    from treg_client import call as treg_call, check_treg_ready, walk_strings
    from treg_enrich import domain_of, find_company_decision_maker, root_company_domain
    from tg_identity_bridge import bridge_lead_to_telegram
    from tg_to_gsheet import linkedin_in_url, whatsapp_url, x_profile_url
    from waha_client import check_whatsapp_exists, is_us_phone


_ORIG_RUN_MONID = run_monid
_ORIG_FIND_DM = find_company_decision_maker
logger = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (compatible; SoftUGC/1.0)"
HTTP_HEADERS = {"User-Agent": USER_AGENT}
HTTP_TIMEOUT_S = 6
MAX_INTERNAL_PAGES = 4
MAX_DISCOVERED_INTERNAL = 2
MAX_BIO_HUB_PAGES = 2
PER_LEAD_CAP_USD = 0.05
SUPER_WHALE_CAP_USD = 0.15
CONTACTOUT_VERIFIED_PHONE_CAP_USD = 0.25
CONTACTOUT_VERIFIED_MIN_ICP = 80
MOBILE_ENRICH_MIN_ICP = 85
SUPER_WHALE_ICP_MIN = 92
SUPER_WHALE_POOL_MIN_USD = 10000
SECONDARY_DM_FALLBACK_DAYS = 6
MAX_DM_CANDIDATES = 3

_GEO_CALLING_CODES: dict[str, str] = {
    "US": "1",
    "CA": "1",
    "GB": "44",
    "UK": "44",
    "AE": "971",
    "SA": "966",
    "DE": "49",
    "FR": "33",
    "NL": "31",
    "ES": "34",
    "IT": "39",
    "SE": "46",
    "AU": "61",
    "RU": "7",
    "KZ": "7",
    "UA": "380",
    "IE": "353",
    "CH": "41",
    "AT": "43",
    "BE": "32",
    "PL": "48",
    "IL": "972",
    "SG": "65",
    "NZ": "64",
}
_GEO_ZERO_TRUNK_COUNTRIES = frozenset(
    {"GB", "UK", "DE", "FR", "NL", "IT", "SE", "AU", "AE", "SA", "UA", "IE", "CH", "AT", "BE", "PL", "IL", "NZ"}
)
_TLD_TO_GEO: dict[str, str] = {
    "uk": "GB",
    "de": "DE",
    "fr": "FR",
    "nl": "NL",
    "es": "ES",
    "it": "IT",
    "se": "SE",
    "ca": "CA",
    "au": "AU",
    "ae": "AE",
    "sa": "SA",
    "ru": "RU",
    "su": "RU",
    "kz": "KZ",
    "ua": "UA",
    "ie": "IE",
    "ch": "CH",
    "at": "AT",
    "be": "BE",
    "pl": "PL",
    "il": "IL",
    "sg": "SG",
    "nz": "NZ",
}


def _infer_row_country_code(row: Mapping[str, Any] | None, domain: str = "") -> str:
    if isinstance(row, Mapping):
        for key in ("country_code", "country", "geo", "meta_country"):
            val = str(row.get(key) or "").strip().upper()
            if val in _GEO_CALLING_CODES:
                return "GB" if val == "UK" else val
    dom_clean = str(domain or "").strip().lower().rstrip(".")
    if dom_clean and "." in dom_clean:
        tld = dom_clean.rsplit(".", 1)[-1]
        if tld in _TLD_TO_GEO:
            return _TLD_TO_GEO[tld]
    return ""

COST_CRAWL4AI_EMAIL_USD = 0.00095
COST_CRAWL4AI_PHONE_USD = 0.00095
COST_BLITZAPI_PHONE_USD = 0.001
COST_QUICKENRICH_PHONE_USD = 0.004834
COST_LEADOCEAN_PHONE_USD = 0.005
COST_CRAWL4AI_SEARCH_USD = 0.00015
COST_BLITZAPI_EMAIL_USD = 0.001
COST_TREG_EMAIL_FIND_USD = 0.00095
COST_TREG_EMAIL_VERIFY_USD = 0.00075
COST_FINDYMAIL_EMAIL_USD = 0.0198
COST_APOLLO_BULK_ENRICH_USD = 0.026
COST_LIMADATA_EMP_USD = 0.002
COST_LEADMAGIC_EMP_USD = 0.00375
COST_TREG_PHONE_MIN_USD = 0.001
COST_MONID_FB_CONTACT_USD = 0.0012
COST_MONID_IG_OCTOPUS_USD = 0.0
COST_MONID_IG_CHAMELEON_USD = 0.00175
CONTACTOUT_NEG_TREG_CAP_USD = 0.01

_HLR_DROP_TYPES = frozenset(
    {
        "LANDLINE",
        "FIXED_LINE",
        "FIXED",
        "TOLL_FREE",
        "VOIP_LANDLINE",
        "PREMIUM_RATE",
        "SHARED_COST",
        "PAGER",
        "BAD_FORMAT",
        "INVALID",
        "INVALID_NUMBER",
        "UNALLOCATED",
        "DEAD",
        "DISCONNECTED",
    }
)
_HLR_KEEP_TYPES = frozenset({"MOBILE", "FIXED_LINE_OR_MOBILE"})

BIO_HUB_HOSTS = (
    "linktr.ee",
    "linktree.com",
    "beacons.ai",
    "carrd.co",
    "solo.to",
)

_IMAGE_OR_ASSET_EXTS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".svg",
    ".gif",
    ".ico",
    ".bmp",
    ".avif",
    ".css",
    ".js",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".pdf",
    ".zip",
)

_AUTOMATED_LOCALS = frozenset(
    {
        "noreply",
        "no-reply",
        "no_reply",
        "donotreply",
        "do-not-reply",
        "do_not_reply",
        "bounce",
        "bounces",
        "mailer-daemon",
        "mailerdaemon",
        "postmaster",
        "daemon",
        "auto",
        "automated",
        "autoreply",
        "auto-reply",
        "auto_reply",
        "notification",
        "notifications",
        "unsubscribe",
        "abuse",
        "webmaster",
        "hostmaster",
    }
)

_DISPOSABLE_HOSTS = frozenset(
    {
        "sentry.io",
        "wixpress.com",
        "example.com",
        "example.org",
        "example.net",
        "test.com",
        "localhost",
        "invalid",
        "domain.com",
        "yourdomain.com",
        "company.com",
        "website.com",
        "email.com",
        "mailinator.com",
        "guerrillamail.com",
        "tempmail.com",
        "temp-mail.org",
        "10minutemail.com",
        "trashmail.com",
        "yopmail.com",
        "sharklasers.com",
        "dispostable.com",
        "getnada.com",
        "throwawaymail.com",
        "mailsac.com",
        "noreply.github.com",
    }
)

_EXEC_LOCALS = frozenset(
    {
        "ceo",
        "founder",
        "cofounder",
        "co-founder",
        "owner",
        "cmo",
        "growth",
        "marketing",
        "partnerships",
        "collab",
        "bd",
    }
)

_GENERIC_BUCKET_LOCALS = frozenset(
    {
        "support",
        "help",
        "info",
        "contact",
        "hello",
        "hi",
        "team",
        "sales",
        "admin",
        "privacy",
        "legal",
        "press",
        "billing",
        "office",
        "hr",
        "careers",
        "jobs",
        "security",
        "dmca",
    }
)

_WARM_GENERIC_LOCALS = frozenset({"hello", "hi", "team", "contact", "info"})
_FALLBACK_GENERIC_LOCALS = frozenset({"support", "help", "privacy", "legal"})

_EMAIL_FULL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_EMAIL_FIND_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_MAILTO_RE = re.compile(r"""mailto:([^"'\s<>?#]+)""", re.I)
_OBFUSCATED_AT_RE = re.compile(r"\s*(?:\[at\]|\(at\)|\{at\})\s*", re.I)
_OBFUSCATED_DOT_RE = re.compile(r"\s*(?:\[dot\]|\(dot\)|\{dot\})\s*", re.I)

_TG_RESERVED = frozenset(
    {
        "joinchat",
        "share",
        "s",
        "c",
        "iv",
        "proxy",
        "contentrewardsbot",
        "addstickers",
        "socks",
        "login",
        "contact",
        "boost",
        "addlist",
    }
)
_TME_RE = re.compile(
    r"""(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/@?([A-Za-z][A-Za-z0-9_]{3,31})(?=[/?#"'<>\s,;:\)]|$)""",
    re.I,
)
_TG_EXPLICIT_RE = re.compile(
    r"""(?:\btg\s*:\s*@|\btelegram\s*:\s*@|tg://resolve\?domain=)([A-Za-z][A-Za-z0-9_]{3,31})(?=[/?#"'<>\s,;:\)]|$)""",
    re.I,
)
_TG_LOW_PRIORITY_HINTS = ("community", "channel", "announcements", "news", "chat", "official", "group")
_NON_PERSONAL_TG_SUFFIXES = (
    "_official",
    "official",
    "_channel",
    "channel",
    "_broadcast",
    "broadcast",
    "_news",
    "news",
    "_announcements",
    "announcements",
    "_announcement",
    "announcement",
    "_community",
    "community",
    "_group",
    "group",
    "_chat",
    "chat",
    "_support",
    "support",
    "_helpdesk",
    "helpdesk",
    "_updates",
    "updates",
    "_alerts",
    "alerts",
    "bot",
    "_bot",
)
_EXPLICIT_TG_MATCH_KINDS = frozenset(
    {
        "links_explicit",
        "x_bio_explicit",
        "website_direct",
        "domain_search_explicit",
        "group_admin_verified",
        "phone_import_verified",
        "mtproto_verified",
    }
)
_GUESSED_TG_MATCH_KINDS = frozenset(
    {
        "founder_handle_confirmed",
        "linkedin_handle_confirmed",
        "x_founder_handle",
        "email_handle_confirmed",
        "instagram_handle_confirmed",
        "guessed",
        "heuristic",
        "stage3b",
        "stage4",
    }
)
_REJECTED_TG_ENTITY_TYPES = frozenset(
    {
        "channel",
        "broadcast",
        "megagroup",
        "supergroup",
        "group",
        "chat",
        "bot",
        "missing",
        "not_found",
        "unknown",
        "deleted",
        "scam",
        "fake",
    }
)
_VALID_TG_ENTITY_TYPES = frozenset({"user", "private", "private_user", "personal", "human"})
_SOFT_TG_REJECTION_REASONS = frozenset(
    {"missing_verification_meta", "unverified_handle", "unverified_guessed_handle"}
)

_X_RESERVED = frozenset(
    {
        "home",
        "search",
        "i",
        "share",
        "intent",
        "explore",
        "hashtag",
        "compose",
        "login",
        "signup",
        "settings",
        "privacy",
        "tos",
    }
)
_X_RE = re.compile(
    r"""https?://(?:www\.)?(?:x|twitter|mobile\.twitter)\.com/@?([A-Za-z0-9_]{1,15})(?=[/?#"'<>\s,;:\)]|$)""",
    re.I,
)

_IG_RESERVED = frozenset(
    {
        "p",
        "reel",
        "reels",
        "stories",
        "explore",
        "accounts",
        "direct",
        "tv",
        "ar",
        "about",
        "legal",
        "privacy",
        "developer",
        "oauth",
    }
)
_IG_RE = re.compile(
    r"""(?:https?://)?(?:www\.)?instagram\.com/([A-Za-z0-9._]{1,30})(?=[/?#"'<>\s,;:\)]|$)""",
    re.I,
)

_HREF_RE = re.compile(r"""<a\b[^>]*\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))[^>]*>(.*?)</a>""", re.I | re.S)
_URL_IN_TEXT_RE = re.compile(r"""https?://[^\s"'<>\]\)]+""", re.I)

_INTERNAL_LINK_KEYWORDS = (
    "contact",
    "get-in-touch",
    "work-with-us",
    "advertise",
    "partner",
    "sponsor",
    "inquiry",
    "about",
    "team",
    "founder",
    "company",
    "impressum",
    "support",
    "terms",
    "privacy",
    "legal",
)
_PROBE_PATHS = ("/contact", "/contact-us", "/about", "/terms")
_CONTACT_FORM_HOSTS = (
    "typeform.com",
    "tally.so",
    "calendly.com",
    "cal.com",
    "jotform.com",
    "forms.gle",
    "docs.google.com/forms",
    "share.hsforms.com",
    "meetings.hubspot.com",
    "fillout.com",
    "paperform.co",
)
_CONTACT_PAGE_TOKENS = (
    "contact",
    "get-in-touch",
    "reach-us",
    "inquiry",
    "advertise",
    "sponsor",
    "partner",
    "work-with-us",
    "feedback",
)
_CONTACT_LINK_PATH_TOKENS = (
    "contact",
    "contact-us",
    "advertise",
    "partners",
    "partnerships",
    "work-with-us",
)
_FORM_BLOCK_RE = re.compile(r"<form\b([^>]*)>(.*?)</form>", re.I | re.S)
_FORM_FIELD_RE = re.compile(
    r"""(?:<textarea\b|<input\b[^>]*\btype\s*=\s*["']?(?:email|text|tel)\b|<input\b[^>]*\bname\s*=\s*["']?(?:email|message|msg|body|comment|inquiry)\b)""",
    re.I,
)
_TITLE_OR_H1_RE = re.compile(r"<(?:title|h1)\b[^>]*>(.*?)</(?:title|h1)>", re.I | re.S)

_DM_TIER3_RE = re.compile(
    r"\b(?:paid\s+social|performance|user\s+acquisition|ua|brand|partnerships?|director|head)\b",
    re.I,
)
_DM_TIER2_RE = re.compile(
    r"\b(?:cmo|chief\s+marketing|head\s+of\s+growth|vp\s+growth|head\s+of\s+marketing|vp\s+marketing|marketing\s+director|growth|marketing)\b",
    re.I,
)
_DM_TIER1_RE = re.compile(r"\b(?:co-?\s*founder|founder|ceo|chief\s+executive|owner)\b", re.I)
_GENERIC_PERSON_NAMES = frozenset(
    {
        "unknown",
        "founder",
        "co-founder",
        "cofounder",
        "ceo",
        "owner",
        "team",
        "admin",
        "marketing",
        "support",
        "info",
        "contact",
        "official",
        "brand",
        "company",
        "none",
        "n/a",
    }
)


def _clean_email_candidate(raw: Any) -> str:
    text = unquote(str(raw or "")).strip()
    if not text:
        return ""
    if text.lower().startswith("mailto:"):
        text = text[7:]
    text = text.split("?", 1)[0].split("#", 1)[0]
    text = text.strip("<>\"'()[]{}.,;: ")
    return text.lower()


def _is_disposable_or_bogus_email(email: str) -> bool:
    if not email or "@" not in email or ".." in email:
        return True
    if not _EMAIL_FULL_RE.fullmatch(email):
        return True
    local, _, host = email.partition("@")
    if not local or not host:
        return True
    if local.startswith(".") or local.endswith(".") or host.startswith(".") or host.endswith("."):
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
    if re.fullmatch(r"[0-9a-f]{16,}", local_norm):
        return True
    return False


def _domain_matches(host: str, target_domain: str) -> bool:
    if not host or not target_domain:
        return False
    return host == target_domain or host.endswith("." + target_domain)


def _safe_urlparse(url: str):
    """Parse URL safely, returning None on malformed netloc/IPv6 ValueError."""
    try:
        return urlparse(url)
    except ValueError:
        return None


def _safe_hostname(parsed) -> str:
    """Return normalized lowercase hostname without www., or empty string on ValueError."""
    if parsed is None:
        return ""
    try:
        return (parsed.hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def _normalize_target_domain(domain: str) -> str:
    raw = str(domain or "").strip().lower().removeprefix("www.")
    if not raw:
        return ""
    if "://" in raw or "/" in raw:
        dom = domain_of(raw)
        if dom:
            return dom
        parsed = _safe_urlparse(raw if "://" in raw else f"https://{raw}")
        return _safe_hostname(parsed)
    return raw


def is_personal_or_exec_email(email: str, domain: str = "") -> bool:
    """Return True for valid non-disposable emails with a personal or exec local-part."""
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
    if not alpha_tokens:
        return False
    if alpha_tokens[0] in _GENERIC_BUCKET_LOCALS:
        return False
    if all(tok in (_GENERIC_BUCKET_LOCALS | {"us", "eu", "uk", "hq", "mail"}) for tok in alpha_tokens):
        return False
    return any(len(tok) >= 3 and tok not in _GENERIC_BUCKET_LOCALS for tok in alpha_tokens)


def _score_email_tuple(email: str, target_domain: str, idx: int) -> tuple[int, int, int] | None:
    clean = _clean_email_candidate(email)
    if _is_disposable_or_bogus_email(clean):
        return None

    local, _, host = clean.partition("@")
    local_base = local.split("+", 1)[0]
    local_norm = re.sub(r"[-_.]+", "", local_base)
    dom_match = _domain_matches(host, target_domain)
    personal = is_personal_or_exec_email(clean, target_domain)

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
    if isinstance(emails, str):
        items: Iterable[str] = [emails]
    elif emails is None:
        items = ()
    else:
        items = emails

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
        if scored is None:
            continue
        if best_rank is None or scored > best_rank:
            best_rank = scored
            best_email = clean

    return best_email


def _is_bio_hub_url(url: str) -> bool:
    raw = str(url or "").strip()
    if not raw:
        return False
    parsed = _safe_urlparse(raw if "://" in raw else f"https://{raw}")
    host = _safe_hostname(parsed)
    if not host:
        return False
    return any(host == hub or host.endswith("." + hub) for hub in BIO_HUB_HOSTS)


def _normalize_http_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        if ":" in raw.split("/", 1)[0]:
            return ""
        raw = "https://" + raw
    parsed = _safe_urlparse(raw)
    if parsed is None or parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    if not _safe_hostname(parsed):
        return ""
    clean = parsed._replace(fragment="").geturl()
    return clean


def _sanitize_project_url(raw_url: Any) -> str:
    """Split glued URLs and strip trailing TLD+http(s) glue into a clean project URL."""
    raw = str(raw_url or "").strip()
    if not raw:
        return ""
    parts = re.split(r"(?i)(?<=.)(?=https?://)", raw, maxsplit=1)
    first = parts[0].strip()
    dom = domain_of(first)
    if not dom:
        return ""
    norm = _normalize_http_url(first)
    if norm:
        parsed = _safe_urlparse(norm)
        host = _safe_hostname(parsed)
        if host == dom and len(parts) == 1:
            return norm
    return f"https://{dom}"


def _url_dedup_key(url: str) -> str:
    parsed = _safe_urlparse(url)
    if parsed is None:
        return ""
    host = _safe_hostname(parsed)
    path = (parsed.path or "").rstrip("/")
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{host}{path}{query}"


def _fetch_html(url: str, http_get_fn: Callable[..., Any] | None = None) -> str:
    try:
        if http_get_fn is None:
            resp = requests.get(
                url,
                headers=HTTP_HEADERS,
                timeout=HTTP_TIMEOUT_S,
                allow_redirects=True,
            )
        else:
            kwargs: dict[str, Any] = {}
            try:
                sig = inspect.signature(http_get_fn)
                params = sig.parameters
                accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                if accepts_var_kw or "headers" in params:
                    kwargs["headers"] = HTTP_HEADERS
                if accepts_var_kw or "timeout" in params:
                    kwargs["timeout"] = HTTP_TIMEOUT_S
            except (TypeError, ValueError):
                kwargs = {"headers": HTTP_HEADERS, "timeout": HTTP_TIMEOUT_S}
            resp = http_get_fn(url, **kwargs)
    except Exception:
        return ""

    if resp is None:
        return ""
    if isinstance(resp, str):
        return resp
    try:
        if hasattr(resp, "status_code"):
            try:
                if int(getattr(resp, "status_code") or 0) >= 400:
                    return ""
            except (TypeError, ValueError):
                pass
        if hasattr(resp, "ok") and getattr(resp, "ok") is False:
            return ""
        return str(getattr(resp, "text", "") or "")
    except Exception:
        return ""


def _is_valid_tg_handle(handle: str) -> bool:
    u = str(handle or "").strip().lstrip("@")
    if not u or len(u) < 4 or len(u) > 32:
        return False
    low = u.lower()
    if low in _TG_RESERVED or any(low.endswith(sfx) for sfx in _NON_PERSONAL_TG_SUFFIXES):
        return False
    return bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", u))


def _is_hard_tg_rejection_reason(reason: str) -> bool:
    clean = str(reason or "").strip()
    return bool(clean and clean != "ok" and clean not in _SOFT_TG_REJECTION_REASONS)


def is_strict_verified_personal_tg(
    handle: str,
    verify_meta: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Strict Private-DM-Only TG guard.

    Rejects public channels, broadcast groups, *bot accounts, deleted/scam/fake
    entities, missing handles (e.g. @ze_wang), and unverified guessed handles
    (e.g. @Nate_Herk) unless backed by verified personal-user metadata.
    """
    raw = str(handle or "").strip()
    if not raw:
        return False, "empty_handle"

    raw_low = raw.lower()
    if any(host in raw_low for host in ("t.me/", "telegram.me/", "telegram.dog/")):
        if any(seg in raw_low for seg in ("/s/", "/+", "/joinchat/", "/c/", "/addlist/")):
            return False, "non_private_invite_or_channel_url"
        cleaned_url = raw.split("?", 1)[0].split("#", 1)[0].rstrip("/")
        raw = cleaned_url.rsplit("/", 1)[-1]

    u = raw.strip().lstrip("@")
    if not u:
        return False, "empty_handle"
    low = u.lower()
    if low in _TG_RESERVED:
        return False, "reserved_tg_handle"
    if low.endswith("bot") or low.endswith("_bot"):
        return False, "bot_handle"
    if any(low.endswith(sfx) for sfx in _NON_PERSONAL_TG_SUFFIXES):
        return False, "non_personal_handle"
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", u):
        return False, "invalid_handle_format"

    if not isinstance(verify_meta, Mapping) or not verify_meta:
        return False, "missing_verification_meta"

    entity_kind = ""
    for k in ("entity_type", "peer_type", "kind", "type"):
        val = str(verify_meta.get(k) or "").strip().lower()
        if val:
            if val in _REJECTED_TG_ENTITY_TYPES:
                return False, f"rejected_entity_type:{val}"
            if not entity_kind:
                entity_kind = val

    if verify_meta.get("is_channel") is True or verify_meta.get("broadcast") is True:
        return False, "public_channel"
    if (
        verify_meta.get("is_group") is True
        or verify_meta.get("megagroup") is True
        or verify_meta.get("is_chat") is True
    ):
        return False, "broadcast_or_group"
    if verify_meta.get("is_bot") is True or verify_meta.get("bot") is True:
        return False, "bot_account"
    if verify_meta.get("deleted") is True or verify_meta.get("is_deleted") is True:
        return False, "deleted_account"
    if verify_meta.get("scam") is True or verify_meta.get("fake") is True:
        return False, "scam_or_fake_account"
    if verify_meta.get("exists") is False or verify_meta.get("verified") is False:
        return False, "unverified_or_missing_handle"

    for cnt_key in ("subscribers", "members", "participants_count"):
        raw_cnt = verify_meta.get(cnt_key)
        if raw_cnt is not None and not isinstance(raw_cnt, bool):
            try:
                if int(raw_cnt) > 0:
                    return False, "public_channel_or_group"
            except (TypeError, ValueError):
                pass
    tme_extra = str(verify_meta.get("tme_extra") or verify_meta.get("extra_text") or "").lower()
    if "subscriber" in tme_extra or "member" in tme_extra:
        return False, "public_channel_or_group"

    strict_mtproto = bool(
        verify_meta.get("mtproto_verified")
        or verify_meta.get("telethon_verified")
        or verify_meta.get("verified_private_user")
    )
    is_guessed = bool(
        verify_meta.get("tg_handle_is_guessed")
        or verify_meta.get("is_guessed")
        or verify_meta.get("guessed")
    )
    match_kind = str(
        verify_meta.get("tg_bridge_match")
        or verify_meta.get("match_kind")
        or verify_meta.get("source")
        or ""
    ).strip().lower()
    if (
        is_guessed
        or match_kind in _GUESSED_TG_MATCH_KINDS
        or match_kind.startswith(("guessed", "heuristic", "stage3b", "stage4"))
    ) and not strict_mtproto:
        return False, "unverified_guessed_handle"

    has_positive_proof = bool(
        strict_mtproto
        or verify_meta.get("verified") is True
        or verify_meta.get("tme_personal_verified") is True
        or entity_kind in _VALID_TG_ENTITY_TYPES
        or match_kind in _EXPLICIT_TG_MATCH_KINDS
    )
    if not has_positive_proof:
        return False, "unverified_handle"

    return True, "ok"


def _extract_emails_from_text(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    unescaped = html_mod.unescape(text or "")
    deobfuscated = _OBFUSCATED_DOT_RE.sub(".", _OBFUSCATED_AT_RE.sub("@", unescaped))

    def _add(cand: str) -> None:
        clean = _clean_email_candidate(cand)
        if not clean or clean in seen or _is_disposable_or_bogus_email(clean):
            return
        seen.add(clean)
        found.append(clean)

    for m in _MAILTO_RE.finditer(unescaped):
        _add(m.group(1))
    for blob in (unescaped, deobfuscated):
        for m in _EMAIL_FIND_RE.finditer(blob):
            _add(m.group(0))
    return found


def _extract_tg_handles_from_text(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    unescaped = html_mod.unescape(text or "")

    for pattern in (_TME_RE, _TG_EXPLICIT_RE):
        for m in pattern.finditer(unescaped):
            handle = m.group(1)
            tail = unescaped[m.end() : m.end() + 2]
            if handle.lower() == "s" and tail.startswith("/"):
                continue
            if not _is_valid_tg_handle(handle):
                continue
            low = handle.lower()
            if low not in seen:
                seen.add(low)
                found.append(handle)
    return found


def _pick_best_tg_handle(handles: Iterable[str]) -> str:
    items = [h for h in handles if _is_valid_tg_handle(h)]
    if not items:
        return ""
    for h in items:
        low = h.lower()
        if not any(tok in low for tok in _TG_LOW_PRIORITY_HINTS):
            return h
    return items[0]


def _extract_x_url_from_text(text: str) -> str:
    unescaped = html_mod.unescape(text or "")
    for m in _X_RE.finditer(unescaped):
        handle = m.group(1)
        if handle.casefold() in _X_RESERVED:
            continue
        return f"https://x.com/{handle}"
    return ""


def _extract_ig_url_from_text(text: str) -> str:
    unescaped = html_mod.unescape(text or "")
    for m in _IG_RE.finditer(unescaped):
        handle = m.group(1).strip(".")
        low = handle.lower()
        if not handle or low in _IG_RESERVED or ".." in handle:
            continue
        if low.endswith((".js", ".css", ".png", ".jpg", ".svg", ".html", ".php")):
            continue
        return f"https://instagram.com/{handle}"
    return ""


def _discover_links_from_html(
    html_text: str,
    base_url: str,
    target_dom: str,
) -> tuple[list[str], list[str]]:
    internal: list[tuple[int, str]] = []
    bio_hubs: list[str] = []
    seen_internal: set[str] = set()
    seen_bio: set[str] = set()

    unescaped = html_mod.unescape(html_text or "")
    for m in _HREF_RE.finditer(unescaped):
        raw_href = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        anchor_text = re.sub(r"<[^>]+>", " ", m.group(4) or "").strip().lower()
        if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        try:
            joined = urljoin(base_url, raw_href)
        except ValueError:
            continue
        abs_url = _normalize_http_url(joined)
        if not abs_url:
            continue

        if _is_bio_hub_url(abs_url):
            bkey = _url_dedup_key(abs_url)
            if bkey not in seen_bio:
                seen_bio.add(bkey)
                bio_hubs.append(abs_url)
            continue

        if not target_dom:
            continue
        parsed = _safe_urlparse(abs_url)
        host = _safe_hostname(parsed)
        if parsed is None or not host or not _domain_matches(host, target_dom):
            continue
        path_low = (parsed.path or "").lower()
        if path_low.endswith(_IMAGE_OR_ASSET_EXTS):
            continue
        if _url_dedup_key(abs_url) == _url_dedup_key(base_url):
            continue

        haystack = f"{path_low} {anchor_text}"
        priority = -1
        for idx, kw in enumerate(_INTERNAL_LINK_KEYWORDS):
            if kw in haystack:
                priority = len(_INTERNAL_LINK_KEYWORDS) - idx
                break
        if priority < 0:
            continue

        ikey = _url_dedup_key(abs_url)
        if ikey not in seen_internal:
            seen_internal.add(ikey)
            internal.append((priority, abs_url))

    for m in _URL_IN_TEXT_RE.finditer(unescaped):
        cand_url = _normalize_http_url(m.group(0).rstrip(".,;:)'\""))
        if cand_url and _is_bio_hub_url(cand_url):
            bkey = _url_dedup_key(cand_url)
            if bkey not in seen_bio:
                seen_bio.add(bkey)
                bio_hubs.append(cand_url)

    internal.sort(key=lambda item: -item[0])
    return [u for _, u in internal[:MAX_DISCOVERED_INTERNAL]], bio_hubs


def _is_external_contact_form_url(url: str) -> bool:
    norm = _normalize_http_url(url)
    if not norm:
        return False
    parsed = _safe_urlparse(norm)
    host = _safe_hostname(parsed)
    if parsed is None:
        return False
    path_low = (parsed.path or "").lower()
    if not host or path_low.endswith(_IMAGE_OR_ASSET_EXTS) or "embed.js" in path_low:
        return False
    for cf_host in _CONTACT_FORM_HOSTS:
        if "/" in cf_host:
            prefix_host, _, prefix_path = cf_host.partition("/")
            if (host == prefix_host or host.endswith("." + prefix_host)) and path_low.startswith(f"/{prefix_path}"):
                return True
        elif host == cf_host or host.endswith("." + cf_host):
            return True
    if host == "airtable.com" or host.endswith(".airtable.com"):
        return "/shr" in path_low or "/pag" in path_low or "form" in path_low
    return False


def _html_has_non_search_form(html_text: str) -> bool:
    for m in _FORM_BLOCK_RE.finditer(html_text or ""):
        attrs = (m.group(1) or "").lower()
        body = m.group(2) or ""
        if 'role="search"' in attrs or "role='search'" in attrs:
            continue
        if re.search(r"""\baction\s*=\s*["']?[^"'\s>]*search""", attrs) and "<textarea" not in body.lower():
            continue
        if 'type="search"' in body.lower() or "type='search'" in body.lower():
            if "<textarea" not in body.lower() and 'type="email"' not in body.lower() and "type='email'" not in body.lower():
                continue
        if _FORM_FIELD_RE.search(body):
            return True
    return False


def _looks_like_soft_404(html_text: str) -> bool:
    for m in _TITLE_OR_H1_RE.finditer(html_text or ""):
        heading = re.sub(r"<[^>]+>", " ", m.group(1) or "").lower()
        if any(tok in heading for tok in ("404", "not found", "page missing", "error")):
            return True
    return False


def _path_has_any_token(url: str, tokens: tuple[str, ...]) -> bool:
    parsed = _safe_urlparse(url)
    if parsed is None:
        return False
    path_low = (parsed.path or "").lower()
    return any(tok in path_low for tok in tokens)


def _extract_contact_form_url(
    fetched_pages: list[tuple[str, str]],
    all_blobs: list[str],
    discovered_internal: list[str],
    root_html: str = "",
    failed_keys: set[str] | None = None,
) -> str:
    # Priority 1: External form / booking host (Typeform, Tally, Calendly, Airtable share form, etc.)
    for blob in all_blobs:
        unescaped = html_mod.unescape(blob or "")
        for m in _HREF_RE.finditer(unescaped):
            raw_href = (m.group(1) or m.group(2) or m.group(3) or "").strip()
            if raw_href and _is_external_contact_form_url(raw_href):
                return _normalize_http_url(raw_href)
        for m in _URL_IN_TEXT_RE.finditer(unescaped):
            cand = m.group(0).rstrip(".,;:)'\"")
            if _is_external_contact_form_url(cand):
                return _normalize_http_url(cand)

    # Priority 2: Fetched internal page matching contact tokens with a real non-search <form>
    for page_url, page_html in fetched_pages:
        if _path_has_any_token(page_url, _CONTACT_PAGE_TOKENS) and _html_has_non_search_form(page_html):
            return page_url

    # Priority 3: Discovered contact/advertise/partner link (verified 200 OK if fetched, or linked on site; never failed 4xx/5xx)
    fetched_map = {_url_dedup_key(u): h for u, h in fetched_pages}
    failed_set = failed_keys or set()
    discovered_keys = {_url_dedup_key(u) for u in discovered_internal}
    for cand_url in discovered_internal:
        if not _path_has_any_token(cand_url, _CONTACT_LINK_PATH_TOKENS):
            continue
        ckey = _url_dedup_key(cand_url)
        if ckey in failed_set:
            continue
        html_body = fetched_map.get(ckey)
        if html_body is not None:
            if not _looks_like_soft_404(html_body):
                return cand_url
        else:
            return cand_url

    # Probed page without root <a> tag: accept only if distinct from homepage & not a 404 page
    root_norm = (root_html or "").strip()
    for page_url, page_html in fetched_pages:
        if _url_dedup_key(page_url) in discovered_keys:
            continue
        if not _path_has_any_token(page_url, _CONTACT_LINK_PATH_TOKENS):
            continue
        if not page_html.strip() or (root_norm and page_html.strip() == root_norm):
            continue
        if not _looks_like_soft_404(page_html):
            return page_url
    return ""


def _extract_whatsapp_url(text: str) -> str:
    raw = str(text or "")
    if not raw:
        return ""
    return whatsapp_url(raw) or whatsapp_url(unquote(raw))


def crawl_domain_and_bio_links(
    project_url: str,
    extra_links: Iterable[str] = (),
    http_get_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Crawl lead domain (up to 4 internal pages) and up to 2 bio-hub URLs."""
    extra_list = [str(u).strip() for u in (extra_links or ()) if str(u or "").strip()]
    norm_root = _normalize_http_url(project_url)
    root_is_bio = _is_bio_hub_url(norm_root) if norm_root else False
    dom = "" if root_is_bio else domain_of(norm_root)

    fetched_keys: set[str] = set()
    failed_keys: set[str] = set()
    page_blobs: list[str] = []
    fetched_pages: list[tuple[str, str]] = []
    discovered_internal_all: list[str] = []
    root_html = ""
    bio_queue: list[str] = []
    seen_bio_keys: set[str] = set()

    def _enqueue_bio(u: str) -> None:
        norm = _normalize_http_url(u)
        if not norm or not _is_bio_hub_url(norm):
            return
        k = _url_dedup_key(norm)
        if k not in seen_bio_keys:
            seen_bio_keys.add(k)
            bio_queue.append(norm)

    if root_is_bio and norm_root:
        _enqueue_bio(norm_root)
    for item in extra_list:
        _enqueue_bio(item)

    internal_count = 0
    if dom and norm_root:
        root_key = _url_dedup_key(norm_root)
        fetched_keys.add(root_key)
        internal_count += 1
        root_html = _fetch_html(norm_root, http_get_fn=http_get_fn)
        if root_html:
            page_blobs.append(root_html)
            fetched_pages.append((norm_root, root_html))
            discovered_internal, discovered_bio = _discover_links_from_html(root_html, norm_root, dom)
        else:
            discovered_internal, discovered_bio = [], []
        discovered_internal_all.extend(discovered_internal)

        for bu in discovered_bio:
            _enqueue_bio(bu)

        internal_queue: list[str] = list(discovered_internal[:MAX_DISCOVERED_INTERNAL])
        parsed_root = _safe_urlparse(norm_root)
        if len(internal_queue) < MAX_DISCOVERED_INTERNAL and parsed_root is not None and parsed_root.scheme and parsed_root.netloc:
            origin = f"{parsed_root.scheme}://{parsed_root.netloc}"
            for suffix in _PROBE_PATHS:
                if internal_count + len(internal_queue) >= MAX_INTERNAL_PAGES:
                    break
                probe_url = f"{origin}{suffix}"
                if _url_dedup_key(probe_url) not in fetched_keys and _url_dedup_key(probe_url) not in {
                    _url_dedup_key(u) for u in internal_queue
                }:
                    internal_queue.append(probe_url)

        for target_url in internal_queue:
            if internal_count >= MAX_INTERNAL_PAGES:
                break
            tkey = _url_dedup_key(target_url)
            if tkey in fetched_keys:
                continue
            fetched_keys.add(tkey)
            internal_count += 1
            html_body = _fetch_html(target_url, http_get_fn=http_get_fn)
            if html_body:
                page_blobs.append(html_body)
                fetched_pages.append((target_url, html_body))
                more_int, more_bio = _discover_links_from_html(html_body, target_url, dom)
                discovered_internal_all.extend(more_int)
                for bu in more_bio:
                    _enqueue_bio(bu)
            else:
                failed_keys.add(tkey)

    bio_fetched = 0
    for bio_url in bio_queue:
        if bio_fetched >= MAX_BIO_HUB_PAGES:
            break
        bkey = _url_dedup_key(bio_url)
        if bkey in fetched_keys:
            continue
        fetched_keys.add(bkey)
        bio_fetched += 1
        bio_html = _fetch_html(bio_url, http_get_fn=http_get_fn)
        if bio_html:
            page_blobs.append(bio_html)

    # Also extract contacts directly from extra_links text without extra HTTP fetches
    all_blobs = page_blobs + extra_list

    emails: list[str] = []
    seen_emails: set[str] = set()
    tg_handles: list[str] = []
    seen_tg: set[str] = set()
    whatsapp = ""
    founder_x = ""
    founder_linkedin = ""
    instagram_url = ""

    for blob in all_blobs:
        for em in _extract_emails_from_text(blob):
            if em not in seen_emails:
                seen_emails.add(em)
                emails.append(em)
        for tg in _extract_tg_handles_from_text(blob):
            if tg.lower() not in seen_tg:
                seen_tg.add(tg.lower())
                tg_handles.append(tg)
        if not whatsapp:
            wa = _extract_whatsapp_url(blob)
            if wa:
                whatsapp = wa
        if not founder_x:
            fx = _extract_x_url_from_text(blob)
            if fx:
                founder_x = fx
        if not founder_linkedin:
            li = linkedin_in_url(blob)
            if li:
                slug = li.rsplit("/", 1)[-1].lower()
                if slug not in {"share", "example", "username", "yourname"}:
                    founder_linkedin = li
        if not instagram_url:
            ig = _extract_ig_url_from_text(blob)
            if ig:
                instagram_url = ig

    tg_username = _pick_best_tg_handle(tg_handles)
    contact_form_url = _extract_contact_form_url(
        fetched_pages,
        all_blobs,
        discovered_internal_all,
        root_html=root_html,
        failed_keys=failed_keys,
    )
    discovered_urls: list[str] = []
    for u in (
        bio_queue[:MAX_BIO_HUB_PAGES]
        + ([f"https://t.me/{tg_username}"] if tg_username else [])
        + [u for u in (whatsapp, founder_x, founder_linkedin, instagram_url, contact_form_url) if u]
    ):
        if u and u not in discovered_urls:
            discovered_urls.append(u)

    return {
        "emails": emails,
        "telegram_username": tg_username,
        "whatsapp": whatsapp,
        "founder_x": founder_x,
        "founder_linkedin": founder_linkedin,
        "instagram_url": instagram_url,
        "contact_form_url": contact_form_url,
        "discovered_links": discovered_urls,
        "pages_fetched": internal_count + bio_fetched,
    }


def _has_personal_tg(row: Mapping[str, Any]) -> str:
    for key in ("username", "telegram_username", "tg_username"):
        raw = str(row.get(key) or "").strip().lstrip("@")
        if _is_valid_tg_handle(raw):
            return raw
    return ""


def _resolve_icp_score(row: Mapping[str, Any]) -> int:
    raw = row.get("icp_score")
    if raw is None or str(raw).strip() == "":
        return 85
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return 85


def _parse_pool_usd(val: Any) -> int:
    if val is None or isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)):
        return max(0, int(val))
    raw = str(val or "").strip()
    if not raw:
        return 0
    cleaned = re.sub(r"[,$\s_]", "", raw)
    try:
        return max(0, int(float(cleaned)))
    except ValueError:
        return 0


def resolve_per_lead_cap_usd(
    row: Mapping[str, Any],
    cfg: Mapping[str, Any] | None = None,
) -> float:
    """Return $0.05 default cap, or $0.15 for super-whales (icp >= 92 or pool_usd >= 10000)."""
    enr_cfg = cfg.get("enrichment") if isinstance(cfg, Mapping) and isinstance(cfg.get("enrichment"), Mapping) else {}
    default_cap = float(enr_cfg.get("per_lead_cap_usd") or PER_LEAD_CAP_USD)
    super_cap = float(enr_cfg.get("super_whale_cap_usd") or SUPER_WHALE_CAP_USD)
    icp_min = int(enr_cfg.get("super_whale_icp_min") or SUPER_WHALE_ICP_MIN)
    pool_min = int(enr_cfg.get("super_whale_pool_min_usd") or SUPER_WHALE_POOL_MIN_USD)

    icp_score = _resolve_icp_score(row)
    pool_usd = _parse_pool_usd(row.get("pool_usd"))
    if icp_score >= icp_min or pool_usd >= pool_min:
        return max(default_cap, super_cap)
    return default_cap


def _extract_cfg_mobile_min_icp(cfg: Mapping[str, Any] | None) -> int | None:
    if not isinstance(cfg, Mapping):
        return None
    for section_key in ("whales", "enrichment"):
        sec = cfg.get(section_key)
        if isinstance(sec, Mapping) and sec.get("mobile_enrich_min_icp") is not None:
            try:
                return int(float(sec["mobile_enrich_min_icp"]))
            except (TypeError, ValueError):
                continue
    return None


def resolve_mobile_enrich_min_icp(
    cfg: Mapping[str, Any] | None = None,
    *,
    min_icp: int | None = None,
) -> int:
    """Return the minimum ICP score required for expensive Tier-1 mobile lookups (default 85)."""
    if min_icp is not None:
        return int(min_icp)
    cfg_val = _extract_cfg_mobile_min_icp(cfg)
    if cfg_val is not None:
        return cfg_val
    return MOBILE_ENRICH_MIN_ICP


def is_mobile_enrich_allowed(
    icp_score: int,
    *,
    cfg: Mapping[str, Any] | None = None,
    is_super_whale: bool = False,
    min_icp: int | None = None,
) -> bool:
    """Enforce Tier-1 Mobile Gate (MOBILE_ENRICH_MIN_ICP = 85)."""
    threshold = resolve_mobile_enrich_min_icp(cfg=cfg, min_icp=min_icp)
    return bool(int(icp_score) >= threshold or is_super_whale)


def _extract_payload_cost(payload: Any, default_cost: float) -> float:
    if isinstance(payload, dict):
        candidates: list[Any] = []
        for meta_key in ("_treg", "_monid", "meta"):
            meta = payload.get(meta_key)
            if isinstance(meta, dict):
                candidates.extend([meta.get("cost_usd"), meta.get("cost")])
        candidates.extend([payload.get("cost_usd"), payload.get("cost")])
        for val in candidates:
            if val is None or val == "":
                continue
            try:
                num = float(val)
                if num > 0:
                    return num
            except (TypeError, ValueError):
                continue
    return default_cost


def _extract_emails_from_treg_payload(payload: Any) -> list[str]:
    if not payload:
        return []
    found: list[str] = []
    seen: set[str] = set()

    def _add_from_str(text: str) -> None:
        for em in _extract_emails_from_text(text):
            if em not in seen:
                seen.add(em)
                found.append(em)

    if isinstance(payload, dict):
        for key in ("work_email", "email", "business_email", "personal_email", "found_email"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                _add_from_str(val)

    for text in walk_strings(payload):
        _add_from_str(text)
    return found


def _unwrap_person_dicts(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("employees", "people", "profiles", "results", "items"):
        val = payload.get(key)
        if isinstance(val, list) and val:
            dicts = [item for item in val if isinstance(item, dict)]
            if dicts:
                return dicts
    for sub_key in ("output", "result", "data"):
        child = payload.get(sub_key)
        if isinstance(child, (dict, list)):
            nested = _unwrap_person_dicts(child)
            if nested:
                return nested
    if any(k in payload for k in ("linkedin", "linkedin_url", "profile_url", "full_name", "first_name", "title", "job_title")):
        return [payload]
    return []


def _extract_person_name(person: dict[str, Any]) -> str:
    for key in ("full_name", "name", "person_name"):
        val = " ".join(str(person.get(key) or "").split()).strip()
        if val:
            return val
    first = " ".join(str(person.get("first_name") or "").split()).strip()
    last = " ".join(str(person.get("last_name") or "").split()).strip()
    return f"{first} {last}".strip()


def _extract_person_role(person: dict[str, Any]) -> str:
    for key in ("role", "role_title", "title", "job_title", "headline", "position", "occupation"):
        val = " ".join(str(person.get(key) or "").split()).strip()
        if val:
            return val
    return ""


def _pick_decision_makers(payload: Any, *, limit: int = MAX_DM_CANDIDATES) -> list[dict[str, str]]:
    people = _unwrap_person_dicts(payload)
    if not people or limit <= 0:
        return []

    scored: list[tuple[int, int, dict[str, Any]]] = []
    for idx, person in enumerate(people):
        title_blob = " ".join(
            str(person.get(k) or "")
            for k in ("title", "job_title", "role", "headline", "position", "occupation")
        ).strip()
        if _DM_TIER1_RE.search(title_blob):
            tier = 3
        elif _DM_TIER2_RE.search(title_blob):
            tier = 2
        elif _DM_TIER3_RE.search(title_blob):
            tier = 1
        else:
            tier = 0
        scored.append((tier, -idx, person))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    picked: list[dict[str, str]] = []
    seen_li: set[str] = set()
    seen_names: set[str] = set()

    for _, _, chosen in scored:
        li_raw = ""
        for key in ("linkedin_url", "linkedin", "profile_url", "url"):
            val = str(chosen.get(key) or "").strip()
            if val:
                li = linkedin_in_url(val)
                if li:
                    li_raw = li
                    break

        person_nm = _extract_person_name(chosen)
        email = rank_and_pick_best_email(_extract_emails_from_treg_payload(chosen))
        role = _extract_person_role(chosen)
        raw_tg = str(
            chosen.get("telegram_username") or chosen.get("tg_username") or chosen.get("username") or ""
        ).strip().lstrip("@")
        tg_handle = raw_tg if _is_valid_tg_handle(raw_tg) else ""
        raw_phone = _normalize_phone_e164(chosen.get("phone") or chosen.get("mobile_phone") or "")

        li_key = li_raw.casefold()
        nm_key = person_nm.casefold()
        if li_key and li_key in seen_li:
            continue
        if nm_key and nm_key in seen_names and not li_key:
            continue
        if not (li_raw or person_nm or email or tg_handle or raw_phone):
            continue

        if li_key:
            seen_li.add(li_key)
        if nm_key:
            seen_names.add(nm_key)

        entry: dict[str, str] = {}
        if li_raw:
            entry["founder_linkedin"] = li_raw
        if person_nm:
            entry["founder_name"] = person_nm
        if email:
            entry["work_email"] = email
        if role:
            entry["role"] = role
        if tg_handle:
            entry["telegram_username"] = tg_handle
        if raw_phone:
            entry["phone"] = raw_phone
        picked.append(entry)
        if len(picked) >= limit:
            break

    return picked


def _pick_best_decision_maker(payload: Any) -> dict[str, str]:
    dms = _pick_decision_makers(payload, limit=1)
    return dms[0] if dms else {}


def _is_generic_or_empty_name(name_val: str, company: str, dom: str) -> bool:
    clean = " ".join(str(name_val or "").split()).strip()
    if not clean:
        return True
    low = clean.casefold()
    if low in _GENERIC_PERSON_NAMES:
        return True
    if company and low == " ".join(company.split()).casefold():
        return True
    if dom:
        dom_low = dom.casefold()
        if low == dom_low or low == dom_low.split(".", 1)[0]:
            return True
    return False


def _merge_bridge_result(out: dict[str, Any], bridged: Any) -> None:
    if not isinstance(bridged, dict):
        return
    tg = _has_personal_tg(bridged)
    if tg:
        _tg_ok, _tg_reason = is_strict_verified_personal_tg(tg, bridged)
        if _is_hard_tg_rejection_reason(_tg_reason):
            out["tg_private_dm_verified"] = False
            out["tg_private_dm_reason"] = _tg_reason
            out["tg_rejected_candidate"] = tg
            tg = ""
    if tg and not _has_personal_tg(out):
        out["username"] = tg
        out["telegram_username"] = tg
        out["tg_username"] = tg
        out["telegram_url"] = bridged.get("telegram_url") or f"https://t.me/{tg}"
        if "tg_handle_is_guessed" in bridged:
            out["tg_handle_is_guessed"] = bool(bridged["tg_handle_is_guessed"])
        if bridged.get("provider"):
            out["provider"] = bridged["provider"]
        for meta_k in (
            "entity_type",
            "peer_type",
            "kind",
            "mtproto_verified",
            "telethon_verified",
            "verified_private_user",
            "tme_personal_verified",
            "verified",
        ):
            if meta_k in bridged and meta_k not in out:
                out[meta_k] = bridged[meta_k]
    if bridged.get("founder_name") and not str(out.get("founder_name") or "").strip():
        out["founder_name"] = str(bridged["founder_name"]).strip()
    for key in ("tg_bridge_match", "contact_channels"):
        if bridged.get(key) and not out.get(key):
            out[key] = bridged[key]
    if isinstance(bridged.get("links"), list):
        existing = [str(u).strip() for u in (out.get("links") or []) if str(u or "").strip()]
        seen = {u.casefold() for u in existing}
        for u in bridged["links"]:
            su = str(u or "").strip()
            if su and su.casefold() not in seen:
                seen.add(su.casefold())
                existing.append(su)
        out["links"] = existing


def _normalize_phone_e164(raw: Any, *, default_country: str = "") -> str:
    """Normalize a phone string or wa.me URL to E.164 '+<digits>', with optional GEO fallback."""
    text = str(raw or "").strip()
    if not text:
        return ""
    wa = _extract_whatsapp_url(text)
    if wa:
        digits = re.sub(r"\D", "", wa)
        if 7 <= len(digits) <= 15:
            return f"+{digits}"
    if re.fullmatch(r"\d{4}[-/]\d{2}[-/]\d{2}(?:[T\s].*)?", text):
        return ""
    digits = re.sub(r"\D", "", text)
    if not digits or len(set(digits)) == 1:
        return ""

    if text.startswith("+"):
        return f"+{digits}" if 7 <= len(digits) <= 15 else ""
    if text.startswith("00") and len(digits) > 9:
        intl = digits[2:]
        return f"+{intl}" if 7 <= len(intl) <= 15 else ""

    cc = str(default_country or "").strip().upper()
    dial = _GEO_CALLING_CODES.get(cc, "")
    if dial:
        if cc in {"RU", "KZ"} and len(digits) == 11 and digits[0] in {"7", "8"}:
            return f"+7{digits[1:]}"
        if cc in {"US", "CA"} and len(digits) == 10 and digits[0] in "23456789":
            return f"+1{digits}"
        if cc in _GEO_ZERO_TRUNK_COUNTRIES and digits.startswith("0"):
            national = digits.lstrip("0")
            if national and 7 <= len(dial) + len(national) <= 15:
                return f"+{dial}{national}"
        if (
            digits.startswith(dial)
            and 9 <= len(digits) <= 15
            and not (cc in {"GB", "UK"} and len(digits) == 10 and digits.startswith(("20", "7")))
        ):
            return f"+{digits}"
        if cc in _GEO_ZERO_TRUNK_COUNTRIES and not digits.startswith(dial) and 8 <= len(digits) <= 10:
            return f"+{dial}{digits}"

    if not (7 <= len(digits) <= 15):
        return ""
    return f"+{digits}"


def _extract_ig_handle(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if "://" not in text and "instagram.com" not in text.lower() and "/" not in text:
        handle = text.lstrip("@").strip(".")
        low = handle.lower()
        if handle and low not in _IG_RESERVED and re.fullmatch(r"[A-Za-z0-9._]{1,30}", handle):
            return handle
        return ""
    ig_url = _extract_ig_url_from_text(text if "://" in text else f"https://{text.lstrip('/')}")
    if not ig_url:
        return ""
    return ig_url.rsplit("/", 1)[-1]


def _unwrap_monid_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    for key in ("output", "result", "data"):
        child = payload.get(key)
        if isinstance(child, dict):
            return child
    return payload


def _invoke_monid(
    caller: Callable[..., Any],
    provider: str,
    endpoint: str,
    *,
    body: dict[str, Any],
) -> dict[str, Any] | None:
    try:
        sig = inspect.signature(caller)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if accepts_var_kw or "body" in params:
            return caller(provider, endpoint, body=body)
        if "data" in params:
            return caller(provider, endpoint, data=body)
        if "input" in params:
            return caller(provider, endpoint, input=body)
        return caller(provider, endpoint, body)
    except Exception:
        return None


def _collect_urls_from_field(val: Any) -> list[str]:
    urls: list[str] = []
    if isinstance(val, str):
        s = val.strip()
        if s:
            for chunk in re.split(r"(?i)(?<=.)(?=https?://)", s):
                for m in _URL_IN_TEXT_RE.finditer(chunk):
                    urls.append(m.group(0).rstrip(".,;:)'\""))
            if not urls:
                norm = _normalize_http_url(s)
                if norm:
                    urls.append(norm)
    elif isinstance(val, dict):
        for k in ("url", "href", "link", "externalUrl", "website"):
            urls.extend(_collect_urls_from_field(val.get(k)))
    elif isinstance(val, (list, tuple)):
        for item in val:
            urls.extend(_collect_urls_from_field(item))
    return urls


_SOCIAL_PROFILE_HOSTS = frozenset(
    {
        "instagram.com",
        "x.com",
        "twitter.com",
        "tiktok.com",
        "youtube.com",
        "youtu.be",
        "facebook.com",
        "fb.com",
        "linkedin.com",
        "reddit.com",
        "t.me",
        "telegram.me",
        "wa.me",
        "api.whatsapp.com",
        "whatsapp.com",
        "t.co",
    }
)


def _is_social_profile_url(url: str) -> bool:
    dom = (domain_of(url) or "").lower().removeprefix("www.")
    if not dom:
        return False
    return any(dom == host or dom.endswith("." + host) for host in _SOCIAL_PROFILE_HOSTS)


def _extract_tiktok_handle_from_row(row: Mapping[str, Any]) -> str:
    for key in ("tiktok_handle", "tiktok", "tiktok_url"):
        raw = str(row.get(key) or "").strip()
        if not raw:
            continue
        if "tiktok.com" in raw.lower():
            m = re.search(r"tiktok\.com/@([A-Za-z0-9._]{2,35})", raw, re.I)
            if m:
                return m.group(1)
        elif "://" not in raw and "/" not in raw:
            h = raw.lstrip("@").strip(".")
            if h and re.fullmatch(r"[A-Za-z0-9._]{2,35}", h):
                return h
    for u in _collect_urls_from_field(row.get("links")):
        if "tiktok.com" in u.lower():
            m = re.search(r"tiktok\.com/@([A-Za-z0-9._]{2,35})", u, re.I)
            if m:
                return m.group(1)
    return ""


def _extract_youtube_channel_from_row(row: Mapping[str, Any]) -> str:
    for key in ("youtube_channel", "youtube_url", "youtube"):
        raw = str(row.get(key) or "").strip()
        if not raw:
            continue
        if "youtube.com" in raw.lower():
            return raw
        if raw.startswith("@") and len(raw) >= 3:
            return raw
    for u in _collect_urls_from_field(row.get("links")):
        if "youtube.com/@" in u.lower() or "youtube.com/channel/" in u.lower():
            return u
    return ""


_TCO_HOSTS = frozenset({"t.co", "www.t.co"})
_TCO_DISALLOWED_DEST_HOSTS = frozenset({"t.co", "x.com", "twitter.com", "mobile.twitter.com"})
_TCO_REDIRECT_CACHE: dict[str, str] = {}
_TCO_REDIRECT_CACHE_LOCK = threading.RLock()
_TCO_REDIRECT_CACHE_MAX = 1024
MAX_TCO_UNWRAPS_PER_BAG = 3


def _is_tco_url(url: str) -> bool:
    parsed = _safe_urlparse(str(url or "").strip())
    if parsed is None or (parsed.scheme or "").lower() not in {"http", "https"}:
        return False
    return (parsed.hostname or "").strip().lower() in _TCO_HOSTS


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        if _is_disallowed_ip(ip_obj.ipv4_mapped):
            return True
    return bool(
        not getattr(ip_obj, "is_global", False)
        or ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_reserved
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
    )


def _classify_safe_public_http_url(url: str) -> tuple[bool, bool]:
    """Return `(is_safe, is_permanent_block)` for outbound URL SSRF validation."""
    parsed = _safe_urlparse(str(url or "").strip())
    if parsed is None or (parsed.scheme or "").lower() not in {"http", "https"}:
        return False, True
    try:
        host = (parsed.hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return False, True
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(
        (".localhost", ".local", ".internal", ".arpa")
    ):
        return False, True
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if _is_disallowed_ip(ip_obj):
            return False, True
        return True, False
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except UnicodeError:
        return False, True
    except OSError:
        return False, False
    if not infos:
        return False, False
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        addr = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(addr)
        except ValueError:
            return False, True
        if _is_disallowed_ip(resolved_ip):
            return False, True
    return True, False


def _is_safe_public_http_url(url: str) -> bool:
    return _classify_safe_public_http_url(url)[0]


def _resolve_tco_redirect(
    url: str,
    *,
    timeout: float = 4.0,
    http_head_fn: Callable[..., Any] | None = None,
) -> str:
    """Safely expand a `t.co` short URL via hop-by-hop HEAD/GET and pre-hop SSRF guards ($0.00)."""
    raw = str(url or "").strip()
    if not _is_tco_url(raw):
        return ""
    clean_url = _normalize_http_url(raw)
    if not clean_url:
        return ""

    if http_head_fn is None:
        with _TCO_REDIRECT_CACHE_LOCK:
            if clean_url in _TCO_REDIRECT_CACHE:
                return _TCO_REDIRECT_CACHE[clean_url]

    def _call_head_fn(fn: Callable[..., Any], target_url: str, rem_timeout: float) -> Any:
        kwargs: dict[str, Any] = {}
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if accepts_var_kw or "allow_redirects" in params:
                kwargs["allow_redirects"] = False
            if accepts_var_kw or "timeout" in params:
                kwargs["timeout"] = rem_timeout
            if accepts_var_kw or "headers" in params:
                kwargs["headers"] = HTTP_HEADERS
        except (TypeError, ValueError):
            kwargs = {"allow_redirects": False, "timeout": rem_timeout, "headers": HTTP_HEADERS}
        return fn(target_url, **kwargs)

    result = ""
    cacheable = False
    cur_url = clean_url
    max_hops = 5
    deadline = time.monotonic() + min(max(0.2, float(timeout)), 4.0)

    for hop in range(max_hops + 1):
        cur_safe, cur_perm_block = _classify_safe_public_http_url(cur_url)
        if not cur_safe:
            result = ""
            cacheable = cur_perm_block
            break

        rem_timeout = deadline - time.monotonic()
        if rem_timeout <= 0:
            result = ""
            cacheable = False
            break

        try:
            if http_head_fn is not None:
                resp = _call_head_fn(http_head_fn, cur_url, rem_timeout)
            else:
                resp = requests.head(
                    cur_url,
                    allow_redirects=False,
                    timeout=rem_timeout,
                    headers=HTTP_HEADERS,
                )
                status = int(getattr(resp, "status_code", 200) or 200)
                if status in (403, 405):
                    rem_get = deadline - time.monotonic()
                    if rem_get <= 0:
                        result = ""
                        cacheable = False
                        break
                    get_resp = requests.get(
                        cur_url,
                        allow_redirects=False,
                        stream=True,
                        timeout=rem_get,
                        headers=HTTP_HEADERS,
                    )
                    try:
                        resp = get_resp
                    finally:
                        try:
                            get_resp.close()
                        except (OSError, AttributeError):
                            pass
        except Exception:
            result = ""
            cacheable = False
            break

        if resp is None:
            result = ""
            cacheable = False
            break

        if isinstance(resp, str):
            norm_str = _normalize_http_url(resp.strip())
            if not norm_str:
                result = ""
                cacheable = True
                break
            str_safe, str_perm_block = _classify_safe_public_http_url(norm_str)
            if str_safe:
                str_host = _safe_hostname(_safe_urlparse(norm_str))
                if str_host and not any(
                    str_host == d or str_host.endswith("." + d) for d in _TCO_DISALLOWED_DEST_HOSTS
                ):
                    result = norm_str
                cacheable = True
            else:
                result = ""
                cacheable = str_perm_block
            break

        status_code = int(getattr(resp, "status_code", 200) or 200)
        if status_code >= 500 or status_code == 429:
            result = ""
            cacheable = False
            break

        headers = getattr(resp, "headers", None) or {}
        if 300 <= status_code < 400:
            loc = str(headers.get("Location") or headers.get("location") or "").strip() if hasattr(headers, "get") else ""
            if not loc:
                result = ""
                cacheable = False
                break
            next_url = _normalize_http_url(urljoin(cur_url, loc))
            if not next_url:
                result = ""
                cacheable = True
                break
            next_safe, next_perm_block = _classify_safe_public_http_url(next_url)
            if not next_safe:
                result = ""
                cacheable = next_perm_block
                break
            if hop >= max_hops:
                result = ""
                cacheable = False
                break
            cur_url = next_url
            continue

        final_raw = str(getattr(resp, "url", "") or cur_url).strip()
        norm_final = _normalize_http_url(final_raw)
        if not norm_final:
            result = ""
            cacheable = True
            break
        final_safe, final_perm_block = _classify_safe_public_http_url(norm_final)
        if not final_safe:
            result = ""
            cacheable = final_perm_block
            break

        final_host = _safe_hostname(_safe_urlparse(norm_final))
        if final_host and not any(
            final_host == d or final_host.endswith("." + d) for d in _TCO_DISALLOWED_DEST_HOSTS
        ):
            result = norm_final
            cacheable = True
        else:
            result = ""
            cacheable = status_code not in (403, 405)
        break

    if http_head_fn is None and cacheable:
        with _TCO_REDIRECT_CACHE_LOCK:
            if len(_TCO_REDIRECT_CACHE) >= _TCO_REDIRECT_CACHE_MAX:
                _TCO_REDIRECT_CACHE.pop(next(iter(_TCO_REDIRECT_CACHE)))
            _TCO_REDIRECT_CACHE[clean_url] = result

    return result


class _SocialContactBag:
    """Shared normalized collector for paid (anyapi) and free (sft) social profiles."""

    def __init__(
        self,
        row: Mapping[str, Any],
        *,
        resolve_tco: bool = True,
        http_get_fn: Callable[..., Any] | None = None,
        tco_resolver_fn: Callable[[str], str] | None = None,
    ) -> None:
        self.row = row
        self.phones: list[str] = []
        self.seen_phones: set[str] = set()
        self.emails: list[str] = []
        self.seen_emails: set[str] = set()
        self.links: list[str] = []
        self.seen_links: set[str] = set()
        self.text_blobs: list[str] = []
        self.sources: list[str] = []
        self.website = ""
        self.total_cost = 0.0
        env_tco = os.getenv("CONTACT_WATERFALL_RESOLVE_TCO", "1").strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }
        self.resolve_tco = bool(resolve_tco) and env_tco and ((http_get_fn is None) or (tco_resolver_fn is not None))
        self._tco_resolver_fn = tco_resolver_fn
        self._tco_unwraps = 0
        self._tco_memo: dict[str, str] = {}

    def _unwrap_tco(self, url: str) -> str:
        if not self.resolve_tco or not _is_tco_url(url):
            return url
        if url in self._tco_memo:
            return self._tco_memo[url] or url
        if self._tco_unwraps >= MAX_TCO_UNWRAPS_PER_BAG:
            return url
        self._tco_unwraps += 1
        resolver = self._tco_resolver_fn or _resolve_tco_redirect
        try:
            resolved = str(resolver(url) or "").strip()
        except Exception:
            resolved = ""
        self._tco_memo[url] = resolved
        return resolved or url

    def add_phone(self, raw_p: Any) -> bool:
        if isinstance(raw_p, dict):
            added = False
            for k in ("phone", "number", "value", "publicPhone", "e164", "raw"):
                if raw_p.get(k) and self.add_phone(raw_p.get(k)):
                    added = True
            return added
        if isinstance(raw_p, (list, tuple)):
            added = False
            for item in raw_p:
                if self.add_phone(item):
                    added = True
            return added
        cc = _infer_row_country_code(
            self.row, domain_of(self.website or str(self.row.get("project_url") or self.row.get("website") or ""))
        )
        norm = _normalize_phone_e164(raw_p, default_country=cc)
        if not norm:
            return False
        key = norm.lstrip("+")
        if key not in self.seen_phones:
            self.seen_phones.add(key)
            self.phones.append(norm)
        return True

    def add_email(self, raw_e: Any) -> bool:
        if isinstance(raw_e, (list, tuple)):
            added = False
            for item in raw_e:
                if self.add_email(item):
                    added = True
            return added
        clean = _clean_email_candidate(raw_e)
        if not clean or _is_disposable_or_bogus_email(clean):
            return False
        if clean not in self.seen_emails:
            self.seen_emails.add(clean)
            self.emails.append(clean)
        return True

    def add_link(self, raw_u: Any) -> bool:
        added = False
        for u in _collect_urls_from_field(raw_u):
            norm = _normalize_http_url(u)
            if not norm:
                continue
            norm = self._unwrap_tco(norm)
            key = norm.casefold()
            if key not in self.seen_links:
                self.seen_links.add(key)
                self.links.append(norm)
            self.text_blobs.append(norm)
            added = True
        return added

    def maybe_set_website(self, raw_u: Any) -> None:
        for u in _collect_urls_from_field(raw_u):
            norm = _normalize_http_url(u)
            if not norm:
                continue
            norm = self._unwrap_tco(norm)
            self.add_link(norm)
            if (
                not self.website
                and not _is_bio_hub_url(norm)
                and not _is_social_profile_url(norm)
                and domain_of(norm)
            ):
                self.website = norm

    def add_bio_urls(self, bio_txt: str) -> bool:
        added = False
        for m in _URL_IN_TEXT_RE.finditer(bio_txt):
            cand = m.group(0).rstrip(".,;:)'\"")
            if cand and self.add_link(cand):
                self.maybe_set_website(cand)
                added = True
        return added

    def ingest_ig_payload(self, payload: Mapping[str, Any]) -> bool:
        ig_data = _unwrap_monid_payload(dict(payload))
        got = False
        if self.add_phone(ig_data.get("publicPhone")):
            got = True
        if self.add_phone(ig_data.get("phones")):
            got = True
        if self.add_email(ig_data.get("publicEmail")):
            got = True
        if self.add_email(ig_data.get("emails")):
            got = True
        if self.add_link(ig_data.get("bioLinks")):
            got = True
        for url_key in ("externalUrl", "external_url", "website"):
            val = ig_data.get(url_key)
            if val and self.add_link(val):
                self.maybe_set_website(val)
                got = True
        bio_txt = ig_data.get("bio") or ig_data.get("biography")
        if isinstance(bio_txt, str) and bio_txt.strip():
            self.text_blobs.append(bio_txt)
            for em in _extract_emails_from_text(bio_txt):
                if self.add_email(em):
                    got = True
            if self.add_bio_urls(bio_txt):
                got = True
        return got

    def ingest_generic_profile(self, payload: Mapping[str, Any]) -> bool:
        data = _unwrap_monid_payload(dict(payload))
        got = False
        if self.add_phone(data.get("phone")) or self.add_phone(data.get("phones")):
            got = True
        if self.add_email(data.get("email")) or self.add_email(data.get("emails")):
            got = True
        for link_key in ("links", "bioLinks"):
            if self.add_link(data.get(link_key)):
                got = True
        for site_key in ("externalUrl", "external_url", "website"):
            val = data.get(site_key)
            if val and self.add_link(val):
                self.maybe_set_website(val)
                got = True
        bio_txt = data.get("bio") or data.get("biography") or data.get("description")
        if isinstance(bio_txt, str) and bio_txt.strip():
            self.text_blobs.append(bio_txt)
            for em in _extract_emails_from_text(bio_txt):
                if self.add_email(em):
                    got = True
            if self.add_bio_urls(bio_txt):
                got = True
        return got

    def has_direct_contact(self) -> bool:
        if self.phones or self.emails:
            return True
        joined = "\n".join(self.text_blobs)
        return bool(_extract_whatsapp_url(joined) or _extract_tg_handles_from_text(joined))

    def to_result(self) -> dict[str, Any]:
        joined_blobs = "\n".join(self.text_blobs)
        wa_found = _extract_whatsapp_url(joined_blobs)
        tg_handles = _extract_tg_handles_from_text(joined_blobs)
        tg_found = _pick_best_tg_handle(tg_handles)
        best_email = rank_and_pick_best_email(self.emails, domain=domain_of(self.website))
        return {
            "phones": self.phones,
            "phone": self.phones[0] if self.phones else "",
            "emails": self.emails,
            "email": best_email,
            "website": self.website,
            "links": self.links,
            "whatsapp": wa_found,
            "telegram_username": tg_found,
            "cost_usd": round(self.total_cost, 6),
            "sources": self.sources,
        }


def fetch_free_social_profile_contacts(
    row: Mapping[str, Any],
    *,
    free_ig_fn: Callable[[str], dict[str, Any] | None] | None = None,
    free_x_fn: Callable[[str], dict[str, Any] | None] | None = None,
    free_tt_fn: Callable[[str], dict[str, Any] | None] | None = None,
    free_yt_fn: Callable[[str], dict[str, Any] | None] | None = None,
    resolve_tco: bool = True,
    http_get_fn: Callable[..., Any] | None = None,
    tco_resolver_fn: Callable[[str], str] | None = None,
    allow_paid_fallback: bool = False,
) -> dict[str, Any]:
    """Layer 0.4 ($0.00 Monid sft): resolve bio, website, email, WA, and TG from free profiles."""
    bag = _SocialContactBag(
        row,
        resolve_tco=resolve_tco,
        http_get_fn=http_get_fn,
        tco_resolver_fn=tco_resolver_fn,
    )
    custom_free = any(fn is not None for fn in (free_ig_fn, free_x_fn, free_tt_fn, free_yt_fn))
    if not custom_free and not is_monid_free_enabled():
        return bag.to_result()

    ig_handle = _extract_ig_handle(row.get("instagram_handle") or row.get("instagram_url") or "")
    if ig_handle and (free_ig_fn is not None or not custom_free):
        ig_caller = free_ig_fn or (
            lambda h: fetch_instagram_profile_free(
                h, lane="contact_waterfall", allow_paid_fallback=allow_paid_fallback
            )
        )
        try:
            raw_ig = ig_caller(ig_handle)
        except Exception:
            raw_ig = None
        if isinstance(raw_ig, Mapping) and raw_ig:
            bag.sources.append("sft:/free/instagram/profile")
            bag.ingest_ig_payload(raw_ig)

    if not (bag.has_direct_contact() and bag.website):
        x_handle = _extract_valid_x_handle_from_row(row)
        if x_handle and (free_x_fn is not None or not custom_free):
            x_caller = free_x_fn or (lambda h: fetch_x_profile_free(h, lane="contact_waterfall"))
            try:
                raw_x = x_caller(x_handle)
            except Exception:
                raw_x = None
            if isinstance(raw_x, Mapping) and raw_x:
                bag.sources.append("sft:/free/x/profile")
                bag.ingest_generic_profile(raw_x)

    if not (bag.has_direct_contact() and bag.website):
        tt_handle = _extract_tiktok_handle_from_row(row)
        if tt_handle and (free_tt_fn is not None or not custom_free):
            tt_caller = free_tt_fn or (
                lambda h: fetch_tiktok_profile_free(
                    h, lane="contact_waterfall", allow_paid_fallback=allow_paid_fallback
                )
            )
            try:
                raw_tt = tt_caller(tt_handle)
            except Exception:
                raw_tt = None
            if isinstance(raw_tt, Mapping) and raw_tt:
                bag.sources.append("sft:/free/tiktok/profile")
                bag.ingest_generic_profile(raw_tt)

    if not (bag.has_direct_contact() and bag.website):
        yt_chan = _extract_youtube_channel_from_row(row)
        if yt_chan and (free_yt_fn is not None or not custom_free):
            yt_caller = free_yt_fn or (lambda c: fetch_youtube_channel_free(c, lane="contact_waterfall"))
            try:
                raw_yt = yt_caller(yt_chan)
            except Exception:
                raw_yt = None
            if isinstance(raw_yt, Mapping) and raw_yt:
                bag.sources.append("sft:/free/youtube/channel")
                bag.ingest_generic_profile(raw_yt)

    return bag.to_result()


def fetch_fb_ig_business_contacts(
    row: Mapping[str, Any],
    monid_fn: Callable[..., Any] | None = None,
    *,
    free_ig_fn: Callable[[str], dict[str, Any] | None] | None = None,
    resolve_tco: bool = True,
    http_get_fn: Callable[..., Any] | None = None,
    tco_resolver_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Layer 0.5 (monid): extract phone, website, links, and email from FB Page & IG profile.

    - Facebook Page (`fb_page_id` or `fb_page_url`): calls `anyapi` `/facebook.page_contact`
      with `route="giraffe"`.
    - Instagram Profile (`instagram_handle` or `instagram_url`): tries free `sft`
      `/free/instagram/profile` first (when `free_ig_fn` is passed or `monid_fn is None`
      and free social is enabled); falls back to paid `anyapi` `/instagram.profile_contact`
      (`octopus` -> `chameleon`) when direct contact (phone/email/WA/TG) is still missing.
    """
    bag = _SocialContactBag(
        row,
        resolve_tco=resolve_tco,
        http_get_fn=http_get_fn,
        tco_resolver_fn=tco_resolver_fn,
    )
    use_paid_monid = (monid_fn is not None) or check_monid_ready()
    use_free_ig = (free_ig_fn is not None) or (monid_fn is None and is_monid_free_enabled())
    if not use_paid_monid and not use_free_ig:
        return bag.to_result()
    caller = monid_fn if monid_fn is not None else run_monid

    # 1) Facebook Page contact
    fb_target = str(row.get("fb_page_url") or row.get("fb_page_id") or "").strip()
    if fb_target and use_paid_monid:
        raw_fb = _invoke_monid(
            caller,
            "anyapi",
            "/facebook.page_contact",
            body={"page": fb_target, "route": "giraffe"},
        )
        if isinstance(raw_fb, dict) and raw_fb:
            bag.total_cost += _extract_payload_cost(raw_fb, COST_MONID_FB_CONTACT_USD)
            bag.sources.append("facebook.page_contact:giraffe")
            fb_data = _unwrap_monid_payload(raw_fb)
            bag.maybe_set_website(fb_data.get("website"))
            bag.add_link(fb_data.get("links"))
            for cand_u in bag.links:
                if not bag.website and not _is_bio_hub_url(cand_u) and not _is_social_profile_url(cand_u) and domain_of(cand_u):
                    bag.website = cand_u
                    break
            bag.add_phone(fb_data.get("phone"))
            bag.add_phone(fb_data.get("phones"))
            bag.add_email(fb_data.get("email"))
            bag.add_email(fb_data.get("emails"))
            if isinstance(fb_data.get("about"), str):
                bag.text_blobs.append(fb_data["about"])

    # 2) Instagram Profile contact ($0 sft free-first -> paid anyapi octopus -> chameleon)
    ig_handle = _extract_ig_handle(row.get("instagram_handle") or row.get("instagram_url") or "")
    if ig_handle:
        ig_direct_from_free = False
        if use_free_ig:
            ig_free_caller = free_ig_fn or (
                lambda h: fetch_instagram_profile_free(
                    h, lane="contact_waterfall", allow_paid_fallback=False
                )
            )
            try:
                raw_free_ig = ig_free_caller(ig_handle)
            except Exception:
                raw_free_ig = None
            if isinstance(raw_free_ig, Mapping) and raw_free_ig:
                bag.sources.append("sft:/free/instagram/profile")
                bag.ingest_ig_payload(raw_free_ig)
                ig_direct_from_free = bag.has_direct_contact()

        if not ig_direct_from_free and use_paid_monid:
            raw_oct = _invoke_monid(
                caller,
                "anyapi",
                "/instagram.profile_contact",
                body={"handle": ig_handle, "route": "octopus"},
            )
            oct_got = False
            if isinstance(raw_oct, dict) and raw_oct:
                bag.total_cost += _extract_payload_cost(raw_oct, COST_MONID_IG_OCTOPUS_USD)
                bag.sources.append("instagram.profile_contact:octopus")
                oct_got = bag.ingest_ig_payload(raw_oct)

            if not oct_got:
                raw_cham = _invoke_monid(
                    caller,
                    "anyapi",
                    "/instagram.profile_contact",
                    body={"handle": ig_handle, "route": "chameleon"},
                )
                if isinstance(raw_cham, dict) and raw_cham:
                    bag.total_cost += _extract_payload_cost(raw_cham, COST_MONID_IG_CHAMELEON_USD)
                    bag.sources.append("instagram.profile_contact:chameleon")
                    bag.ingest_ig_payload(raw_cham)

    return bag.to_result()


def _extract_phones_with_hints_from_payload(
    payload: Any,
    *,
    default_country: str = "",
) -> list[tuple[str, str]]:
    """Extract ordered unique (phone_e164, line_type_hint) tuples from treg phone payloads."""
    if not payload:
        return []
    found: list[tuple[str, str]] = []
    seen_digits: set[str] = set()
    _skip_keys = frozenset({"_treg", "meta", "request_parameters", "id", "uuid", "timestamp", "created_at", "took_ms"})
    _phone_keys = frozenset(
        {
            "phone",
            "phones",
            "phone_number",
            "phone_numbers",
            "employee_phone",
            "mobile_phone",
            "mobile_phones",
            "mobile",
            "direct_phone",
            "direct_phones",
            "number",
            "e164",
            "telephone",
            "telephone_number",
            "formatted_telephone_number",
            "publicphone",
            "value",
        }
    )

    def _add(raw_val: Any, hint: str = "") -> None:
        norm = _normalize_phone_e164(raw_val, default_country=default_country)
        if not norm:
            return
        dkey = norm.lstrip("+")
        if dkey not in seen_digits:
            seen_digits.add(dkey)
            found.append((norm, hint.strip().upper()))

    def _walk(node: Any, inherited_hint: str = "") -> None:
        if isinstance(node, dict):
            local_hint = str(
                node.get("employee_phone_type")
                or node.get("line_type")
                or node.get("telephone_number_type")
                or node.get("line")
                or node.get("type")
                or node.get("kind")
                or inherited_hint
                or ""
            ).strip()
            for k, v in node.items():
                kl = str(k).lower()
                if kl in _skip_keys:
                    continue
                if kl in _phone_keys:
                    if isinstance(v, (str, int)):
                        _add(v, local_hint)
                    elif isinstance(v, dict):
                        sub_hint = str(
                            v.get("line_type")
                            or v.get("telephone_number_type")
                            or v.get("line")
                            or v.get("type")
                            or v.get("kind")
                            or local_hint
                            or ""
                        ).strip()
                        for pk in ("value", "number", "phone", "e164", "raw", "formatted"):
                            if v.get(pk):
                                _add(v.get(pk), sub_hint)
                        _walk(v, sub_hint)
                    elif isinstance(v, list):
                        for item in v:
                            if isinstance(item, (str, int)):
                                _add(item, local_hint)
                            else:
                                _walk(item, local_hint)
                elif isinstance(v, (dict, list)):
                    _walk(v, inherited_hint)
        elif isinstance(node, list):
            for item in node:
                _walk(item, inherited_hint)

    _walk(payload)
    # Prefer entries explicitly hinted as mobile first when multiple candidates exist
    found.sort(key=lambda item: (0 if "MOBILE" in item[1] else (2 if item[1] in _HLR_DROP_TYPES else 1)))
    return found


def _parse_hlr_line_type(payload: Any) -> str:
    if isinstance(payload, tuple):
        status = payload[0] if payload else None
        body = payload[1] if len(payload) > 1 else None
        if isinstance(status, int) and status >= 400:
            return ""
        payload = body
    if not isinstance(payload, dict):
        return ""
    containers: list[dict[str, Any]] = [payload]
    for sub in ("output", "result", "data"):
        child = payload.get(sub)
        if isinstance(child, dict):
            containers.append(child)
    for cont in containers:
        results = cont.get("results")
        if isinstance(results, list) and results and isinstance(results[0], dict):
            cont = results[0]
        for key in ("telephone_number_type", "line_type", "number_type", "type"):
            val = cont.get(key)
            if isinstance(val, str) and val.strip():
                return re.sub(r"[\s\-]+", "_", val.strip().upper())
    return ""


def validate_phone_hlr(
    phone: str,
    treg_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Free HLR line-type check via hlrlookup.people.phone.validate ($0).

    Drops numbers explicitly classified as LANDLINE or TOLL_FREE.
    Keeps MOBILE, FIXED_LINE_OR_MOBILE, or unknown.
    """
    e164 = _normalize_phone_e164(phone)
    digits_no_plus = e164.lstrip("+")
    if not digits_no_plus:
        return {"phone": "", "line_type": "INVALID", "keep": False, "raw": None}

    active_treg = treg_fn if treg_fn is not None else (treg_call if check_treg_ready() else None)
    if active_treg is None:
        return {"phone": e164, "line_type": "UNKNOWN", "keep": True, "raw": None}

    try:
        sig = inspect.signature(active_treg)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        call_kw: dict[str, Any] = {}
        if accepts_var_kw or "method" in params:
            call_kw["method"] = "POST"
        if accepts_var_kw or "data" in params:
            call_kw["data"] = {"telephone_number": digits_no_plus}
        resp = active_treg("hlrlookup.people.phone.validate", **call_kw)
    except Exception:
        resp = None

    line_type = _parse_hlr_line_type(resp)
    if not line_type:
        return {"phone": e164, "line_type": "UNKNOWN", "keep": True, "raw": resp}
    keep = line_type not in _HLR_DROP_TYPES
    return {"phone": e164, "line_type": line_type, "keep": keep, "raw": resp}


def _parse_contactout_phone_available(payload: Any) -> bool | None:
    if not isinstance(payload, dict):
        return None
    containers: list[dict[str, Any]] = [payload]
    for sub in ("output", "result", "data", "profile"):
        child = payload.get(sub)
        if isinstance(child, dict):
            containers.append(child)
            prof = child.get("profile")
            if isinstance(prof, dict):
                containers.append(prof)
    for cont in containers:
        for key in ("available", "has_phone", "phone_available", "hasPhone", "phone"):
            if key in cont and isinstance(cont[key], bool):
                return cont[key]
        status = cont.get("phone_status") or cont.get("status")
        if isinstance(status, str):
            low = status.strip().lower()
            if low in {"unavailable", "none", "not_found", "false", "no"}:
                return False
            if low in {"available", "found", "true", "yes"}:
                return True
    return None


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
        pos_count = sum(
            1 for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        )
        has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        if has_var_pos or pos_count >= 3:
            res = budget_guard_fn(provider, endpoint, float(est_cost))
        elif pos_count == 2:
            res = budget_guard_fn(provider, float(est_cost))
        elif any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
            res = budget_guard_fn(provider=provider, endpoint=endpoint, estimated_cost=float(est_cost))
        else:
            kw: dict[str, Any] = {}
            pnames = {p.name for p in params}
            if "provider" in pnames:
                kw["provider"] = provider
            if "endpoint" in pnames:
                kw["endpoint"] = endpoint
            if "estimated_cost" in pnames:
                kw["estimated_cost"] = float(est_cost)
            res = budget_guard_fn(**kw)
    except Exception as exc:
        logger.debug("budget_guard_fn failed: %s", exc)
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
            logger.debug("cost_record_fn fallback failed: %s", exc)
    except Exception as exc:
        logger.debug("cost_record_fn failed: %s", exc)


def _call_treg_with_cap(
    active_treg: Callable[..., Any],
    endpoint: str,
    *,
    max_cost: float | None = None,
    **call_kw: Any,
) -> Any:
    try:
        sig = inspect.signature(active_treg)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if max_cost is not None and (accepts_var_kw or "headers" in params):
            cap_str = f"{max(0.0001, max_cost):.5f}"
            call_kw = {**call_kw, "headers": {"X-Treg-Route-Max-Cost": cap_str}}
        filtered_kw = call_kw if accepts_var_kw else {k: v for k, v in call_kw.items() if k in params}
    except (TypeError, ValueError):
        filtered_kw = call_kw
    return active_treg(endpoint, **filtered_kw)


def _build_secondary_contact_json(
    dm: Mapping[str, Any],
    *,
    extra_candidates: list[Mapping[str, Any]] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "name": str(dm.get("founder_name") or dm.get("name") or "").strip(),
        "role": str(dm.get("role") or dm.get("role_title") or dm.get("title") or "").strip(),
        "founder_linkedin": str(dm.get("founder_linkedin") or "").strip(),
        "phone": str(dm.get("phone") or "").strip(),
        "telegram_username": str(dm.get("telegram_username") or dm.get("username") or "").strip().lstrip("@"),
        "whatsapp": str(dm.get("whatsapp") or "").strip(),
        "fallback_after_days": SECONDARY_DM_FALLBACK_DAYS,
    }
    if extra_candidates:
        alternates: list[dict[str, Any]] = []
        for extra in extra_candidates:
            if not isinstance(extra, Mapping):
                continue
            alternates.append({
                "name": str(extra.get("founder_name") or extra.get("name") or "").strip(),
                "role": str(extra.get("role") or extra.get("role_title") or extra.get("title") or "").strip(),
                "founder_linkedin": str(extra.get("founder_linkedin") or "").strip(),
                "phone": str(extra.get("phone") or "").strip(),
                "telegram_username": str(extra.get("telegram_username") or extra.get("username") or "").strip().lstrip("@"),
                "whatsapp": str(extra.get("whatsapp") or "").strip(),
            })
        if alternates:
            payload["alternates"] = alternates
    return json.dumps(payload, ensure_ascii=False)


def _add_dm_candidate(dm_candidates: list[dict[str, str]], cand: Mapping[str, Any]) -> None:
    if not isinstance(cand, Mapping):
        return
    li = linkedin_in_url(cand.get("founder_linkedin") or cand.get("linkedin_url") or "")
    name = " ".join(str(cand.get("founder_name") or cand.get("name") or "").split()).strip()
    role = " ".join(str(cand.get("role") or cand.get("role_title") or cand.get("title") or "").split()).strip()
    raw_email = _clean_email_candidate(cand.get("work_email") or cand.get("email") or "")
    email = "" if (not raw_email or _is_disposable_or_bogus_email(raw_email)) else raw_email
    phone = _normalize_phone_e164(cand.get("phone") or "")
    tg = str(cand.get("telegram_username") or cand.get("username") or "").strip().lstrip("@")
    wa = _extract_whatsapp_url(cand.get("whatsapp") or "")

    if not any((li, name, email, phone)):
        return

    li_key = li.casefold()
    nm_key = name.casefold()
    for existing in dm_candidates:
        ex_li = existing.get("founder_linkedin", "").casefold()
        ex_nm = existing.get("founder_name", "").casefold()
        if (li_key and ex_li and li_key == ex_li) or (nm_key and ex_nm and nm_key == ex_nm):
            if li and not existing.get("founder_linkedin"):
                existing["founder_linkedin"] = li
            if name and not existing.get("founder_name"):
                existing["founder_name"] = name
            if role and not existing.get("role"):
                existing["role"] = role
            if email and not existing.get("work_email"):
                existing["work_email"] = email
            if phone and not existing.get("phone"):
                existing["phone"] = phone
            if tg and not existing.get("telegram_username"):
                existing["telegram_username"] = tg
            if wa and not existing.get("whatsapp"):
                existing["whatsapp"] = wa
            return

    if len(dm_candidates) >= MAX_DM_CANDIDATES:
        return

    entry: dict[str, str] = {}
    if li:
        entry["founder_linkedin"] = li
    if name:
        entry["founder_name"] = name
    if role:
        entry["role"] = role
    if email:
        entry["work_email"] = email
    if phone:
        entry["phone"] = phone
    if tg:
        entry["telegram_username"] = tg
    if wa:
        entry["whatsapp"] = wa
    dm_candidates.append(entry)


_EMAIL_VERIFY_VALID_STATUSES = frozenset({"valid", "deliverable", "ok", "safe", "verified"})
_EMAIL_VERIFY_INVALID_STATUSES = frozenset(
    {
        "invalid",
        "undeliverable",
        "bounce",
        "bounced",
        "hard_bounce",
        "disposable",
        "bad",
        "dead",
        "mailbox_not_found",
        "rejected",
    }
)
_EMAIL_VERIFY_CATCHALL_STATUSES = frozenset(
    {"catch_all", "catch-all", "catchall", "accept_all", "accept-all", "risky", "role"}
)


def _parse_email_verify_status(payload: Any) -> str:
    """Normalize `treg.people.email.verify` payload into valid|catch_all|invalid|unknown."""
    if not isinstance(payload, Mapping):
        return "unknown"
    containers: list[Mapping[str, Any]] = []
    for sub_k in ("output", "data", "result"):
        sub = payload.get(sub_k)
        if isinstance(sub, Mapping):
            containers.append(sub)
    containers.append(payload)

    for box in containers:
        for key in ("status", "result", "verdict", "deliverability", "state", "email_status"):
            val = box.get(key)
            if isinstance(val, str) and val.strip():
                low = val.strip().lower()
                if low in _EMAIL_VERIFY_VALID_STATUSES:
                    return "valid"
                if low in _EMAIL_VERIFY_INVALID_STATUSES:
                    return "invalid"
                if low in _EMAIL_VERIFY_CATCHALL_STATUSES:
                    return "catch_all"
        for bkey in ("valid", "verified", "is_valid", "deliverable"):
            bval = box.get(bkey)
            if isinstance(bval, bool):
                return "valid" if bval else "invalid"
    return "unknown"


def verify_email_treg(
    email: str,
    *,
    lead_key: str,
    active_treg: Callable[..., Any],
    remaining_fn: Callable[[], float],
    budget_guard_fn: Callable[..., Any] | None = None,
    cost_record_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Verify an email address via pay-per-call `treg.people.email.verify`."""
    clean = _clean_email_candidate(email)
    if not clean or active_treg is None:
        return {"email": clean, "status": "unknown", "verified": False, "reject": False, "cost": 0.0}
    rem = max(0.0, float(remaining_fn()))
    if rem + 1e-9 < COST_TREG_EMAIL_VERIFY_USD or not _check_budget_guard(
        budget_guard_fn, "treg", COST_TREG_EMAIL_VERIFY_USD, endpoint="treg.people.email.verify"
    ):
        return {"email": clean, "status": "unknown", "verified": False, "reject": False, "cost": 0.0}

    try:
        resp = _call_treg_with_cap(
            active_treg,
            "treg.people.email.verify",
            max_cost=rem,
            method="POST",
            data={"email": clean},
        )
    except Exception:
        resp = None

    status = _parse_email_verify_status(resp)
    explicit_cost = _extract_payload_cost(resp, 0.0)
    cost = _extract_payload_cost(resp, COST_TREG_EMAIL_VERIFY_USD) if (status != "unknown" or explicit_cost > 0) else 0.0
    if cost > 0:
        _record_cost_event(
            cost_record_fn,
            provider="treg",
            endpoint="treg.people.email.verify",
            lead_key=lead_key,
            cost_usd=cost,
            hit=(status != "unknown"),
        )
    return {
        "email": clean,
        "status": status,
        "verified": status == "valid",
        "reject": status == "invalid",
        "cost": round(cost, 6),
    }


def _split_first_last_name(full_name: str) -> tuple[str, str]:
    parts = [p for p in str(full_name or "").strip().split() if p]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], " ".join(parts[1:])


def run_treg_email_cascade(
    dm_candidates: list[dict[str, str]],
    *,
    dom: str,
    lead_key: str,
    active_treg: Callable[..., Any],
    remaining_fn: Callable[[], float],
    budget_guard_fn: Callable[..., Any] | None = None,
    cost_record_fn: Callable[..., Any] | None = None,
    fallback_name: str = "",
    fallback_linkedin: str = "",
) -> dict[str, Any]:
    """Run 100% pay-per-call treg email cascade ahead of expensive mobile lookups.

    Order:
      1) `apollo.people.bulk_enrich` (email-only batch of up to 3 DMs, never requests phones)
      2) `findymail.search.name` / `findymail.search.business-profile`
      3) `treg.people.email.find` (routed waterfall capped by X-Treg-Route-Max-Cost)
      + `treg.people.email.verify` on every discovered candidate (rejecting invalid/bounces).
    """
    if active_treg is None:
        return {
            "email": "",
            "emails": [],
            "email_source": "",
            "email_verified": False,
            "email_verify_status": "",
            "rejected_invalid_emails": [],
            "cost": 0.0,
        }

    targets: list[dict[str, str]] = [dict(d) for d in (dm_candidates or [])[:MAX_DM_CANDIDATES]]
    if not targets:
        fb_li = linkedin_in_url(fallback_linkedin or "")
        fb_nm = str(fallback_name or "").strip()
        if fb_li or (fb_nm and dom):
            targets.append({"founder_linkedin": fb_li, "founder_name": fb_nm})
    if not targets:
        return {
            "email": "",
            "emails": [],
            "email_source": "",
            "email_verified": False,
            "email_verify_status": "",
            "rejected_invalid_emails": [],
            "cost": 0.0,
        }

    spent = 0.0
    found_emails: list[str] = []
    rejected_invalid: set[str] = set()
    accepted_email = ""
    email_source = ""
    email_verified = False
    email_verify_status = ""

    def _rem() -> float:
        return max(0.0, float(remaining_fn()) - spent)

    def _accept_or_verify(cands: list[str], source_ep: str, *, pre_verified: bool = False) -> bool:
        nonlocal spent, accepted_email, email_source, email_verified, email_verify_status
        filtered = [e for e in cands if e and e not in rejected_invalid]
        picked = rank_and_pick_best_email(filtered, domain=dom)
        if not picked:
            return False
        if pre_verified:
            accepted_email = picked
            email_source = source_ep
            email_verified = True
            email_verify_status = "valid"
            found_emails.extend(filtered)
            return True
        v_res = verify_email_treg(
            picked,
            lead_key=lead_key,
            active_treg=active_treg,
            remaining_fn=_rem,
            budget_guard_fn=budget_guard_fn,
            cost_record_fn=cost_record_fn,
        )
        spent += float(v_res.get("cost") or 0.0)
        if v_res.get("reject"):
            rejected_invalid.add(picked)
            return False
        accepted_email = picked
        email_source = source_ep
        email_verified = bool(v_res.get("verified"))
        email_verify_status = str(v_res.get("status") or "unknown")
        found_emails.extend(filtered)
        return True

    # E1: apollo.people.bulk_enrich (email-only; never requests phone reveals)
    apollo_details: list[dict[str, str]] = []
    for dm_item in targets:
        dm_li = linkedin_in_url(dm_item.get("founder_linkedin") or "")
        dm_nm = str(dm_item.get("founder_name") or "").strip()
        first_nm, last_nm = _split_first_last_name(dm_nm)
        detail: dict[str, str] = {}
        if dm_li:
            detail["linkedin_url"] = dm_li
        if first_nm:
            detail["first_name"] = first_nm
        if last_nm:
            detail["last_name"] = last_nm
        if dom:
            detail["domain"] = dom
        if detail.get("linkedin_url") or (detail.get("first_name") and detail.get("domain")):
            apollo_details.append(detail)

    if (
        apollo_details
        and _rem() + 1e-9 >= COST_APOLLO_BULK_ENRICH_USD
        and _check_budget_guard(
            budget_guard_fn, "treg", COST_APOLLO_BULK_ENRICH_USD, endpoint="apollo.people.bulk_enrich"
        )
    ):
        try:
            ap_resp = _call_treg_with_cap(
                active_treg,
                "apollo.people.bulk_enrich",
                max_cost=_rem(),
                method="POST",
                data={"details": apollo_details},
            )
        except Exception:
            ap_resp = None
        ap_emails = _extract_emails_from_treg_payload(ap_resp)
        ap_explicit_cost = _extract_payload_cost(ap_resp, 0.0)
        ap_cost = (
            _extract_payload_cost(ap_resp, COST_APOLLO_BULK_ENRICH_USD)
            if (ap_emails or ap_explicit_cost > 0)
            else 0.0
        )
        if ap_cost > 0:
            spent += ap_cost
            _record_cost_event(
                cost_record_fn,
                provider="treg",
                endpoint="apollo.people.bulk_enrich",
                lead_key=lead_key,
                cost_usd=ap_cost,
                hit=bool(ap_emails),
            )
        if ap_emails and _accept_or_verify(ap_emails, "apollo.people.bulk_enrich"):
            return {
                "email": accepted_email,
                "emails": found_emails,
                "email_source": email_source,
                "email_verified": email_verified,
                "email_verify_status": email_verify_status,
                "rejected_invalid_emails": sorted(rejected_invalid),
                "cost": round(spent, 6),
            }

    primary = targets[0]
    p_li = linkedin_in_url(primary.get("founder_linkedin") or "")
    p_name = str(primary.get("founder_name") or "").strip()

    # E2: findymail.search.name (or findymail.search.business-profile when only LinkedIn exists)
    fm_ep = ""
    fm_body: dict[str, Any] = {}
    if p_name and dom:
        fm_ep = "findymail.search.name"
        fm_body = {"name": p_name, "domain": dom}
    elif p_li:
        fm_ep = "findymail.search.business-profile"
        fm_body = {"linkedin_url": p_li}

    if (
        fm_ep
        and _rem() + 1e-9 >= COST_FINDYMAIL_EMAIL_USD
        and _check_budget_guard(budget_guard_fn, "treg", COST_FINDYMAIL_EMAIL_USD, endpoint=fm_ep)
    ):
        try:
            fm_resp = _call_treg_with_cap(
                active_treg,
                fm_ep,
                max_cost=_rem(),
                method="POST",
                data=fm_body,
            )
        except Exception:
            fm_resp = None
        fm_emails = _extract_emails_from_treg_payload(fm_resp)
        fm_explicit_cost = _extract_payload_cost(fm_resp, 0.0)
        fm_cost = (
            _extract_payload_cost(fm_resp, COST_FINDYMAIL_EMAIL_USD)
            if (fm_emails or fm_explicit_cost > 0)
            else 0.0
        )
        if fm_cost > 0:
            spent += fm_cost
            _record_cost_event(
                cost_record_fn,
                provider="treg",
                endpoint=fm_ep,
                lead_key=lead_key,
                cost_usd=fm_cost,
                hit=bool(fm_emails),
            )
        fm_pre_verified = bool(
            isinstance(fm_resp, Mapping)
            and (
                fm_resp.get("verified") is True
                or (isinstance(fm_resp.get("contact"), Mapping) and fm_resp["contact"].get("verified") is True)
            )
        )
        if fm_emails and _accept_or_verify(fm_emails, fm_ep, pre_verified=fm_pre_verified):
            return {
                "email": accepted_email,
                "emails": found_emails,
                "email_source": email_source,
                "email_verified": email_verified,
                "email_verify_status": email_verify_status,
                "rejected_invalid_emails": sorted(rejected_invalid),
                "cost": round(spent, 6),
            }

    # E3: treg.people.email.find (routed pay-per-call waterfall across 33 providers)
    tr_body: dict[str, str] = {}
    if p_li:
        tr_body["linkedin_url"] = p_li
    if p_name:
        tr_body["full_name"] = p_name
    if dom:
        tr_body["domain"] = dom

    if (
        (tr_body.get("linkedin_url") or (tr_body.get("full_name") and tr_body.get("domain")))
        and _rem() + 1e-9 >= COST_TREG_EMAIL_FIND_USD
        and _check_budget_guard(
            budget_guard_fn, "treg", COST_TREG_EMAIL_FIND_USD, endpoint="treg.people.email.find"
        )
    ):
        try:
            tr_resp = _call_treg_with_cap(
                active_treg,
                "treg.people.email.find",
                max_cost=_rem(),
                method="POST",
                data=tr_body,
            )
        except Exception:
            tr_resp = None
        tr_emails = _extract_emails_from_treg_payload(tr_resp)
        tr_explicit_cost = _extract_payload_cost(tr_resp, 0.0)
        tr_cost = (
            _extract_payload_cost(tr_resp, COST_TREG_EMAIL_FIND_USD)
            if (tr_emails or tr_explicit_cost > 0)
            else 0.0
        )
        if tr_cost > 0:
            spent += tr_cost
            _record_cost_event(
                cost_record_fn,
                provider="treg",
                endpoint="treg.people.email.find",
                lead_key=lead_key,
                cost_usd=tr_cost,
                hit=bool(tr_emails),
            )
        tr_pre_verified = bool(
            isinstance(tr_resp, Mapping)
            and isinstance(tr_resp.get("output"), Mapping)
            and tr_resp["output"].get("verified") is True
        )
        if tr_emails:
            _accept_or_verify(tr_emails, "treg.people.email.find", pre_verified=tr_pre_verified)

    return {
        "email": accepted_email,
        "emails": found_emails,
        "email_source": email_source,
        "email_verified": email_verified,
        "email_verify_status": email_verify_status,
        "rejected_invalid_emails": sorted(rejected_invalid),
        "cost": round(spent, 6),
    }


def _run_phone_waterfall_for_dm(
    dm: dict[str, str],
    *,
    dom: str,
    lead_key: str,
    active_treg: Callable[..., Any],
    remaining_fn: Callable[[], float],
    is_super_whale: bool,
    hlr_cache: dict[str, dict[str, Any]],
    budget_guard_fn: Callable[..., Any] | None = None,
    cost_record_fn: Callable[..., Any] | None = None,
    icp_score: int = 0,
    cfg: Mapping[str, Any] | None = None,
    batch_budget_remaining_fn: Callable[[], float] | None = None,
    co_budget_remaining: list[float] | None = None,
    default_country: str = "",
    jev_fit: float = 0.0,
    mobile_enrich_min_icp: int | None = None,
) -> dict[str, Any]:
    """Run Layer 1 phone waterfall + free HLR mobile filter for one DM.

    Tier-1 Mobile Gate (`MOBILE_ENRICH_MIN_ICP = 85`):
    - Expensive multi-credit mobile lookups (`treg.people.phone.find`, and
      `contactout.people.contact.phone` under Wave C config) require Tier-1 ICP >= 85
      (or super-whale).
    - Free ContactOut pre-check (`contactout.people.phone.available`, $0) only runs
      when `founder_linkedin` is present.
    - If `available=False`: still tries `crawl4ai` ($0.00095) and caps
      `treg.people.phone.find` at <= $0.01 unless super-whale.
    """
    dm_li = linkedin_in_url(dm.get("founder_linkedin") or "")
    dm_name = str(dm.get("founder_name") or "").strip()
    dm_email = str(dm.get("work_email") or "").strip()
    if not (dm_li or (dm_name and dom) or dm_email):
        return {"phone": "", "line_type": "", "cost": 0.0, "mobile_gate_blocked": False}

    spent = 0.0
    mobile_gate_blocked = False
    mobile_allowed = is_mobile_enrich_allowed(
        icp_score,
        cfg=cfg,
        is_super_whale=is_super_whale,
        min_icp=mobile_enrich_min_icp,
    )

    def _pick_first_mobile(candidates: list[tuple[str, str]]) -> tuple[str, str]:
        for cand_phone, line_hint in candidates:
            digits = cand_phone.lstrip("+")
            if digits in hlr_cache:
                hlr = hlr_cache[digits]
            else:
                hlr = validate_phone_hlr(cand_phone, treg_fn=active_treg)
                hlr_cache[digits] = hlr
            if not hlr.get("keep"):
                continue
            hlr_type = str(hlr.get("line_type") or "UNKNOWN").upper()
            if hlr_type == "UNKNOWN" and line_hint and line_hint.upper() in _HLR_DROP_TYPES:
                continue
            return str(hlr["phone"]), hlr_type
        return "", ""

    # a) Free ContactOut availability pre-check ($0) when LinkedIn URL is known
    co_avail: bool | None = None
    co_explicit_false = False
    if dm_li:
        try:
            co_resp = _call_treg_with_cap(
                active_treg,
                "contactout.people.phone.available",
                query={"profile": dm_li},
            )
            co_avail = _parse_contactout_phone_available(co_resp)
            if co_avail is False:
                co_explicit_false = True
        except Exception as exc:
            logger.debug("contactout phone availability pre-check failed: %s", exc)

    # b) Sub-1c explicit phone providers (crawl4ai $0.00095 -> blitzapi $0.001 -> quickenrich $0.004834;
    #    misses are free on Treg; runs across all leads within per-lead budget cap)
    if dm_li:
        c4_query: dict[str, str] = {"linkedin": dm_li}
    elif dm_name and dom:
        c4_query = {"name": dm_name, "domain": dom}
    else:
        c4_query = {"email": dm_email}

    cheap_phone_steps: list[tuple[str, float, dict[str, Any]]] = [
        ("crawl4ai.people.phone.find", COST_CRAWL4AI_PHONE_USD, {"query": c4_query}),
    ]
    if dm_li:
        cheap_phone_steps.append(
            (
                "blitzapi.people.phone.find",
                COST_BLITZAPI_PHONE_USD,
                {"method": "POST", "data": {"person_linkedin_url": dm_li}},
            )
        )
    name_parts = [p for p in dm_name.split(None, 1) if p]
    if dm_li:
        cheap_phone_steps.append(
            ("quickenrich.people.phone.find", COST_QUICKENRICH_PHONE_USD, {"query": {"linkedin_url": dm_li}})
        )
    elif len(name_parts) == 2 and dom:
        cheap_phone_steps.append(
            (
                "quickenrich.people.phone.find",
                COST_QUICKENRICH_PHONE_USD,
                {"query": {"company_url": dom, "first_name": name_parts[0], "last_name": name_parts[1]}},
            )
        )

    for cheap_ep, cheap_est_cost, cheap_kw in cheap_phone_steps:
        rem_after_prev = max(0.0, remaining_fn() - spent)
        if rem_after_prev + 1e-9 < cheap_est_cost:
            continue
        if not _check_budget_guard(budget_guard_fn, "treg", cheap_est_cost, endpoint=cheap_ep):
            continue
        try:
            cheap_resp = _call_treg_with_cap(
                active_treg,
                cheap_ep,
                max_cost=rem_after_prev,
                **cheap_kw,
            )
        except Exception:
            cheap_resp = None
        cheap_cands = _extract_phones_with_hints_from_payload(cheap_resp, default_country=default_country)
        cheap_cost = (
            _extract_payload_cost(cheap_resp, cheap_est_cost)
            if (cheap_cands or _extract_payload_cost(cheap_resp, 0.0) > 0)
            else 0.0
        )
        if cheap_cost > 0:
            spent += cheap_cost
            _record_cost_event(
                cost_record_fn,
                provider="treg",
                endpoint=cheap_ep,
                lead_key=lead_key,
                cost_usd=cheap_cost,
                hit=bool(cheap_cands),
            )
        if cheap_cands:
            mob_phone, mob_type = _pick_first_mobile(cheap_cands)
            if mob_phone:
                return {
                    "phone": mob_phone,
                    "line_type": mob_type,
                    "cost": round(spent, 6),
                    "mobile_gate_blocked": False,
                }

    # c) treg.people.phone.find (POST, routed multi-credit mobile waterfall — Tier-1 ICP >= 85 gate)
    rem_for_treg = max(0.0, remaining_fn() - spent)
    if co_explicit_false and not is_super_whale:
        rem_for_treg = min(rem_for_treg, CONTACTOUT_NEG_TREG_CAP_USD)

    if not mobile_allowed:
        mobile_gate_blocked = True
    elif rem_for_treg + 1e-9 >= COST_TREG_PHONE_MIN_USD and _check_budget_guard(
        budget_guard_fn, "treg", min(rem_for_treg, COST_TREG_PHONE_MIN_USD), endpoint="treg.people.phone.find"
    ):
        if dm_li:
            treg_body: dict[str, Any] = {"linkedin_url": dm_li}
        elif dm_name and dom:
            treg_body = {"domain": dom, "full_name": dm_name}
            if dm_email:
                treg_body["email"] = dm_email
        else:
            treg_body = {"email": dm_email}

        try:
            tr_resp = _call_treg_with_cap(
                active_treg,
                "treg.people.phone.find",
                max_cost=rem_for_treg,
                method="POST",
                data=treg_body,
            )
        except Exception:
            tr_resp = None
        tr_cands = _extract_phones_with_hints_from_payload(tr_resp, default_country=default_country)
        tr_cost = _extract_payload_cost(tr_resp, COST_TREG_PHONE_MIN_USD) if (tr_cands or _extract_payload_cost(tr_resp, 0.0) > 0) else 0.0
        if tr_cost > 0:
            spent += tr_cost
            _record_cost_event(
                cost_record_fn,
                provider="treg",
                endpoint="treg.people.phone.find",
                lead_key=lead_key,
                cost_usd=tr_cost,
                hit=bool(tr_cands),
            )
        if tr_cands:
            mob_phone, mob_type = _pick_first_mobile(tr_cands)
            if mob_phone:
                return {
                    "phone": mob_phone,
                    "line_type": mob_type,
                    "cost": round(spent, 6),
                    "mobile_gate_blocked": False,
                }

    # d) ContactOut verified fallback ($0.25/hit): ONLY when ContactOut pre-check confirmed phone exists
    enr_cfg = cfg.get("enrichment") if isinstance(cfg, Mapping) and isinstance(cfg.get("enrichment"), Mapping) else {}
    fg_cfg = cfg.get("follower_graph") if isinstance(cfg, Mapping) and isinstance(cfg.get("follower_graph"), Mapping) else {}
    raw_co_cap = enr_cfg.get("contactout_verified_cap_usd", CONTACTOUT_VERIFIED_PHONE_CAP_USD)
    co_cap = CONTACTOUT_VERIFIED_PHONE_CAP_USD if raw_co_cap is None else max(0.0, float(raw_co_cap))
    co_lead_rem_ok = co_budget_remaining is None or (len(co_budget_remaining) > 0 and co_budget_remaining[0] + 1e-9 >= co_cap)
    batch_rem_ok = batch_budget_remaining_fn is None or (max(0.0, batch_budget_remaining_fn() - spent) + 1e-9 >= co_cap)
    allow_all_fit = bool(enr_cfg.get("contactout_for_all_fit_leads", fg_cfg.get("contactout_for_all_fit_leads", False))) and float(jev_fit or 0.0) >= 1.5
    cfg_mobile_min = _extract_cfg_mobile_min_icp(cfg)
    explicit_mobile_min = mobile_enrich_min_icp if mobile_enrich_min_icp is not None else cfg_mobile_min
    co_min_icp = (
        max(CONTACTOUT_VERIFIED_MIN_ICP, int(explicit_mobile_min))
        if explicit_mobile_min is not None
        else CONTACTOUT_VERIFIED_MIN_ICP
    )
    if co_avail is True and icp_score < co_min_icp and not allow_all_fit:
        mobile_gate_blocked = True
    if (
        co_avail is True
        and dm_li
        and co_cap > 0.0
        and co_lead_rem_ok
        and (icp_score >= co_min_icp or allow_all_fit)
        and batch_rem_ok
        and _check_budget_guard(budget_guard_fn, "treg", co_cap, endpoint="contactout.people.contact.phone")
    ):
        try:
            co_phone_resp = _call_treg_with_cap(
                active_treg,
                "contactout.people.contact.phone",
                max_cost=co_cap,
                query={"profile": dm_li, "email_type": "none", "include_phone": "true"},
            )
        except Exception:
            co_phone_resp = None
        co_cands = _extract_phones_with_hints_from_payload(co_phone_resp, default_country=default_country)
        co_cost = _extract_payload_cost(co_phone_resp, co_cap) if (co_cands or _extract_payload_cost(co_phone_resp, 0.0) > 0) else 0.0
        # Always reserve the single per-company ContactOut attempt slot even on empty/timeout response.
        if co_budget_remaining is not None and len(co_budget_remaining) > 0:
            co_budget_remaining[0] = max(0.0, co_budget_remaining[0] - max(co_cost, co_cap))
        if co_cost > 0:
            spent += co_cost
            _record_cost_event(
                cost_record_fn,
                provider="treg",
                endpoint="contactout.people.contact.phone",
                lead_key=lead_key,
                cost_usd=co_cost,
                hit=bool(co_cands),
            )
        if co_cands:
            mob_phone, mob_type = _pick_first_mobile(co_cands)
            if mob_phone:
                return {
                    "phone": mob_phone,
                    "line_type": mob_type,
                    "cost": round(spent, 6),
                    "mobile_gate_blocked": False,
                }

    return {
        "phone": "",
        "line_type": "",
        "cost": round(spent, 6),
        "mobile_gate_blocked": mobile_gate_blocked,
    }


def _make_bridge_budget_guard(
    *,
    paid_enabled: bool,
    remaining_fn: Callable[[], float],
    budget_guard_fn: Callable[..., Any] | None,
) -> Callable[[str, str, float], bool]:
    def _guard(provider: str, endpoint: str, est_cost: float) -> bool:
        if not paid_enabled:
            return False
        if remaining_fn() + 1e-9 < float(est_cost):
            return False
        return _check_budget_guard(budget_guard_fn, provider, float(est_cost), endpoint=endpoint)

    return _guard


_X_ROUTE_RESERVED = _X_RESERVED | frozenset(
    {
        "status",
        "notifications",
        "messages",
        "about",
        "help",
        "jobs",
        "download",
        "account",
        "oauth",
        "logout",
    }
)
_X_ROUTE_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_X_ROUTE_HOSTS = frozenset({"x.com", "twitter.com", "mobile.twitter.com", "mobile.x.com"})


def is_cold_email_enabled() -> bool:
    """Cold Email (Warmbly) is OFF by default until explicitly enabled via CRMTG_COLD_EMAIL_ENABLED=1."""
    return str(os.environ.get("CRMTG_COLD_EMAIL_ENABLED", "") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _is_us_or_nanp_phone(raw: Any, *, default_country: str = "") -> bool:
    """Return True if raw phone/WA URL/JID is a US/Canada NANP (+1) number, including 001/+001/0111 exit prefixes."""
    text = str(raw or "").strip()
    if not text:
        return False
    if is_us_phone(text):
        return True
    if "@" in text and not text.lower().startswith(("http://", "https://")):
        text = text.split("@", 1)[0].strip()
    wa_u = _extract_whatsapp_url(text)
    if wa_u:
        if is_us_phone(wa_u):
            return True
        text = wa_u.rsplit("/", 1)[-1]
    digits = re.sub(r"\D", "", text)
    if not digits:
        return False
    stripped = digits
    while stripped.startswith("00") and len(stripped) > 10:
        stripped = stripped[2:]
    if stripped.startswith("011") and len(stripped) > 10:
        stripped = stripped[3:]
    if stripped.startswith("1") and len(stripped) == 11:
        return True
    norm = _normalize_phone_e164(text, default_country=default_country)
    if norm and is_us_phone(norm):
        return True
    return False


def _normalize_valid_x_handle(raw: Any, *, allow_bare: bool = True) -> str:
    """Extract and validate a clean X/Twitter handle (without '@'), rejecting reserved paths and invalid handles."""
    text = str(raw or "").strip()
    if not text:
        return ""
    low = text.lower()
    if "://" in text or low.startswith(
        ("x.com/", "www.x.com/", "twitter.com/", "www.twitter.com/", "mobile.twitter.com/", "mobile.x.com/")
    ):
        parsed = _safe_urlparse(text if "://" in text else f"https://{text}")
        if parsed is None or _safe_hostname(parsed) not in _X_ROUTE_HOSTS:
            return ""
        parts = [seg for seg in (parsed.path or "").split("/") if seg]
        if not parts:
            return ""
        cand = parts[0].strip().lstrip("@")
        if cand and cand.lower() not in _X_ROUTE_RESERVED and _X_ROUTE_HANDLE_RE.fullmatch(cand):
            return cand
        return ""
    if text.startswith("@"):
        cand = text[1:].strip()
        if cand and cand.lower() not in _X_ROUTE_RESERVED and _X_ROUTE_HANDLE_RE.fullmatch(cand):
            return cand
        return ""
    if allow_bare:
        cand = text.strip()
        if cand and cand.lower() not in _X_ROUTE_RESERVED and _X_ROUTE_HANDLE_RE.fullmatch(cand):
            return cand
    return ""


def _extract_valid_x_handle_from_row(row: Mapping[str, Any]) -> str:
    """Resolve the best valid X handle from a lead row across explicit X fields and social contacts."""
    for key in (
        "x_handle",
        "founder_x",
        "twitter_handle",
        "founder_twitter",
        "x_url",
        "twitter_url",
        "twitter",
    ):
        handle = _normalize_valid_x_handle(row.get(key), allow_bare=True)
        if handle:
            return handle
    prof_url = x_profile_url(dict(row)) if isinstance(row, Mapping) else ""
    if prof_url:
        handle = _normalize_valid_x_handle(prof_url, allow_bare=False)
        if handle:
            return handle
    for key in ("manual_action_url", "social_url"):
        handle = _normalize_valid_x_handle(row.get(key), allow_bare=False)
        if handle:
            return handle
    return ""


def _resolve_verified_personal_tg_handle(row: Mapping[str, Any]) -> tuple[str, str]:
    """Return (clean_tg_handle, reason) if row holds a verified personal Telegram DM handle, else ('', reason)."""
    if row.get("tg_private_dm_verified") is False:
        reason = str(row.get("tg_private_dm_reason") or "tg_private_dm_unverified").strip()
        return "", reason

    candidates: list[str] = []
    seen_cands: set[str] = set()
    for key in ("username", "telegram_username", "tg_username", "telegram_url"):
        raw = str(row.get(key) or "").strip()
        if raw and raw.casefold() not in seen_cands:
            seen_cands.add(raw.casefold())
            candidates.append(raw)
    if not candidates:
        return "", ""

    verify_meta: dict[str, Any] = dict(row)
    if row.get("tg_private_dm_verified") is True and "verified" not in verify_meta:
        verify_meta["verified"] = True

    first_reason = ""
    for candidate in candidates:
        ok, reason = is_strict_verified_personal_tg(candidate, verify_meta)
        if ok:
            clean = candidate
            if any(host in clean.lower() for host in ("t.me/", "telegram.me/", "telegram.dog/")):
                clean = clean.split("?", 1)[0].split("#", 1)[0].rstrip("/").rsplit("/", 1)[-1]
            clean = clean.strip().lstrip("@")
            return clean, "ok"
        if not first_reason:
            first_reason = reason
    return "", first_reason


def _resolve_wa_confirmed_non_us_phone(row: Mapping[str, Any]) -> tuple[str, str]:
    """Return (e164_phone, reason) if row has a WA-confirmed non-US phone, else ('', reason)."""
    if row.get("wa_skipped_us") is True:
        return "", "us_phone_wa_blocked"

    raw_dom = domain_of(str(row.get("project_url") or row.get("website") or "")) or str(
        row.get("company_domain") or row.get("domain") or ""
    )
    row_cc = _infer_row_country_code(row, raw_dom)

    wa_url = _extract_whatsapp_url(row.get("whatsapp") or "")
    wa_jid = str(row.get("wa_jid") or "").strip()
    raw_phone = str(row.get("phone") or "").strip()

    jid_phone = ""
    if wa_jid:
        jid_digits = re.sub(r"\D", "", wa_jid.split("@", 1)[0])
        if 7 <= len(jid_digits) <= 15:
            jid_phone = f"+{jid_digits}"

    wa_phone = ""
    if wa_url:
        wa_phone = _normalize_phone_e164(wa_url)
    elif jid_phone:
        wa_phone = jid_phone
    elif raw_phone:
        wa_phone = _normalize_phone_e164(raw_phone, default_country=row_cc)

    if (
        (wa_url and _is_us_or_nanp_phone(wa_url))
        or (wa_jid and _is_us_or_nanp_phone(wa_jid))
        or (not wa_url and not wa_jid and raw_phone and _is_us_or_nanp_phone(raw_phone, default_country=row_cc))
        or (wa_phone and _is_us_or_nanp_phone(wa_phone, default_country=row_cc))
    ):
        us_blocked = False
        try:
            from app.whatsapp_gateway import is_us_cold_wa_blocked

            us_blocked = bool(is_us_cold_wa_blocked(wa_phone or wa_url or raw_phone)[0])
        except ImportError:
            us_blocked = str(os.getenv("CRMTG_BLOCK_US_COLD_WA") or "0").strip().lower() in (
                "1",
                "true",
                "yes",
                "on",
            )
        if us_blocked:
            return "", "us_phone_wa_blocked"

    if row.get("wa_verified") is False or row.get("wa_exists") is False:
        return "", "wa_not_confirmed"

    wa_confirmed = bool(
        row.get("wa_verified") is True
        or row.get("wa_exists") is True
        or bool(jid_phone)
        or bool(wa_url)
    )
    if wa_confirmed and wa_phone:
        return wa_phone, "ok"
    if raw_phone:
        return "", "wa_unverified_phone"
    return "", ""


def resolve_preferred_outreach_route(
    row: Mapping[str, Any],
    *,
    cold_email_enabled: bool | None = None,
) -> dict[str, Any]:
    """Resolve December 3-channel outreach route (Cold Email / Warmbly OFF by default until February).

    Priority:
      1. ``telegram_dm`` — verified personal Telegram DM handle.
      2. ``whatsapp_non_us`` — WA-confirmed non-US phone (strictly excludes US/NANP ``+1``).
      3. ``x_dm_sidecar`` — valid X/Twitter handle for Maritime X-Sidecar DM.
      4. Email-only fallback:
         - When Cold Email is OFF (default / ``CRMTG_COLD_EMAIL_ENABLED`` unset or falsy):
           ``channel_route = "email_backlog"`` and ``needs_messenger_bridge = True`` (never routes to active Warmbly).
         - When ``CRMTG_COLD_EMAIL_ENABLED=1`` (or ``cold_email_enabled=True``):
           ``channel_route = "warmbly_email"`` and ``needs_messenger_bridge = False``.
      5. No routable channel: ``channel_route = "none"``, ``needs_messenger_bridge = True``.
    """
    eff_cold_email = is_cold_email_enabled() if cold_email_enabled is None else bool(cold_email_enabled)
    data: Mapping[str, Any] = row if isinstance(row, Mapping) else {}

    tg_handle, tg_reason = _resolve_verified_personal_tg_handle(data)
    wa_phone, wa_reason = _resolve_wa_confirmed_non_us_phone(data)
    x_handle = _extract_valid_x_handle_from_row(data)

    raw_dom = domain_of(str(data.get("project_url") or data.get("website") or "")) or str(
        data.get("company_domain") or data.get("domain") or ""
    )
    email_status = str(data.get("email_verify_status") or "").strip().lower()
    if email_status in _EMAIL_VERIFY_INVALID_STATUSES:
        valid_email = ""
    else:
        valid_email = rank_and_pick_best_email(
            [str(data.get("work_email") or "").strip(), str(data.get("email") or "").strip()],
            domain=raw_dom,
        )

    active_channels: list[str] = []
    if tg_handle:
        active_channels.append("telegram_dm")
    if wa_phone:
        active_channels.append("whatsapp_non_us")
    if x_handle:
        active_channels.append("x_dm_sidecar")
    if valid_email and eff_cold_email:
        active_channels.append("warmbly_email")

    if tg_handle:
        return {
            "channel_route": "telegram_dm",
            "needs_messenger_bridge": False,
            "email_backlog": False,
            "cold_email_enabled": eff_cold_email,
            "active_channels": active_channels,
            "route_target": f"@{tg_handle}",
            "route_reason": "verified_personal_tg",
        }

    if wa_phone:
        return {
            "channel_route": "whatsapp_non_us",
            "needs_messenger_bridge": False,
            "email_backlog": False,
            "cold_email_enabled": eff_cold_email,
            "active_channels": active_channels,
            "route_target": wa_phone,
            "route_reason": "wa_confirmed_non_us",
        }

    if x_handle:
        return {
            "channel_route": "x_dm_sidecar",
            "needs_messenger_bridge": False,
            "email_backlog": False,
            "cold_email_enabled": eff_cold_email,
            "active_channels": active_channels,
            "route_target": f"@{x_handle}",
            "route_reason": "valid_x_handle_sidecar",
        }

    if valid_email:
        if eff_cold_email:
            return {
                "channel_route": "warmbly_email",
                "needs_messenger_bridge": False,
                "email_backlog": False,
                "cold_email_enabled": True,
                "active_channels": active_channels,
                "route_target": valid_email,
                "route_reason": "cold_email_enabled_warmbly",
            }
        return {
            "channel_route": "email_backlog",
            "needs_messenger_bridge": True,
            "email_backlog": True,
            "cold_email_enabled": False,
            "active_channels": active_channels,
            "route_target": valid_email,
            "route_reason": "cold_email_disabled_email_backlog",
        }

    fallback_reason = wa_reason or tg_reason or "no_routable_contact"
    return {
        "channel_route": "none",
        "needs_messenger_bridge": True,
        "email_backlog": False,
        "cold_email_enabled": eff_cold_email,
        "active_channels": active_channels,
        "route_target": "",
        "route_reason": fallback_reason,
    }


def _merge_monid_social_contacts(
    out: dict[str, Any],
    social_res: Mapping[str, Any],
    *,
    links_list: list[str],
    email_pool: list[str],
    project_url: str,
    dom: str,
    row_cc: str,
    http_get_fn: Callable[..., Any] | None,
    active_treg: Callable[..., Any] | None,
    hlr_cache: dict[str, dict[str, Any]],
) -> tuple[str, str, str, bool]:
    """Merge Layer 0.4/0.5 social profile contacts into lead row and crawl newly found links."""
    monid_cost = float(social_res.get("cost_usd") or 0.0)
    unlocked = False
    email_pool.extend(social_res.get("emails") or [])
    new_links_from_monid: list[str] = []
    seen_existing_links = {u.casefold() for u in links_list}
    for u in social_res.get("links") or []:
        if u and u.casefold() not in seen_existing_links:
            seen_existing_links.add(u.casefold())
            links_list.append(u)
            new_links_from_monid.append(u)

    discovered_site = _sanitize_project_url(social_res.get("website") or "")
    if discovered_site and not project_url:
        project_url = discovered_site
        out["project_url"] = discovered_site
        dom = dom or root_company_domain(discovered_site) or domain_of(discovered_site)
        if dom and not str(out.get("company_domain") or "").strip():
            out["company_domain"] = dom
        row_cc = row_cc or _infer_row_country_code(out, dom or domain_of(discovered_site))
        if monid_cost > 0:
            unlocked = True

    if (discovered_site or any(_is_bio_hub_url(u) for u in new_links_from_monid)) and not (
        _has_personal_tg(out) or _extract_whatsapp_url(out.get("whatsapp") or "")
    ):
        extra_crawled = crawl_domain_and_bio_links(
            discovered_site if discovered_site else "",
            extra_links=new_links_from_monid,
            http_get_fn=http_get_fn,
        )
        email_pool.extend(extra_crawled.get("emails") or [])
        if not str(out.get("founder_x") or "").strip() and extra_crawled.get("founder_x"):
            out["founder_x"] = extra_crawled["founder_x"]
        if not linkedin_in_url(out.get("founder_linkedin") or "") and extra_crawled.get("founder_linkedin"):
            out["founder_linkedin"] = extra_crawled["founder_linkedin"]
        if not str(out.get("contact_form_url") or "").strip() and extra_crawled.get("contact_form_url"):
            out["contact_form_url"] = extra_crawled["contact_form_url"]
        if not _extract_whatsapp_url(out.get("whatsapp") or "") and extra_crawled.get("whatsapp"):
            out["whatsapp"] = extra_crawled["whatsapp"]
            extra_wa_digits = re.sub(r"\D", "", extra_crawled["whatsapp"])
            if extra_wa_digits and not str(out.get("phone") or "").strip():
                out["phone"] = f"+{extra_wa_digits}"
        if not _has_personal_tg(out) and extra_crawled.get("telegram_username"):
            out["username"] = extra_crawled["telegram_username"]
            out["telegram_username"] = extra_crawled["telegram_username"]
        for disc_u in extra_crawled.get("discovered_links") or []:
            if disc_u and disc_u.casefold() not in seen_existing_links:
                seen_existing_links.add(disc_u.casefold())
                links_list.append(disc_u)

    if social_res.get("whatsapp") and not _extract_whatsapp_url(out.get("whatsapp") or ""):
        out["whatsapp"] = social_res["whatsapp"]
        wa_digits = re.sub(r"\D", "", social_res["whatsapp"])
        if wa_digits and not str(out.get("phone") or "").strip():
            out["phone"] = f"+{wa_digits}"
        if monid_cost > 0:
            unlocked = True
    if social_res.get("telegram_username") and not _has_personal_tg(out):
        out["username"] = social_res["telegram_username"]
        out["telegram_username"] = social_res["telegram_username"]
        if monid_cost > 0:
            unlocked = True

    if social_res.get("phones") and not str(out.get("phone") or "").strip():
        for monid_phone in social_res["phones"]:
            digits = monid_phone.lstrip("+")
            if active_treg is not None:
                if digits in hlr_cache:
                    hlr = hlr_cache[digits]
                else:
                    hlr = validate_phone_hlr(monid_phone, treg_fn=active_treg)
                    hlr_cache[digits] = hlr
                if not hlr.get("keep"):
                    continue
                out["phone"] = str(hlr["phone"])
                out["phone_line_type"] = str(hlr.get("line_type") or "UNKNOWN")
            else:
                out["phone"] = monid_phone
            if monid_cost > 0:
                unlocked = True
            break

    return project_url, dom, row_cc, unlocked


def enrich_lead_contacts(
    row: dict[str, Any],
    *,
    allow_paid_tier2: bool = True,
    budget_usd: list[float] | None = None,
    http_get_fn: Callable[..., Any] | None = None,
    treg_fn: Callable[..., Any] | None = None,
    monid_fn: Callable[..., Any] | None = None,
    free_social_fn: Callable[[Mapping[str, Any]], dict[str, Any]] | None = None,
    dm_finder_fn: Callable[[str, str], dict[str, Any]] | None = None,
    dm_multi_finder_fn: Callable[..., list[dict[str, Any]]] | None = None,
    tg_bridge_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    budget_guard_fn: Callable[..., Any] | None = None,
    cost_record_fn: Callable[..., Any] | None = None,
    cfg: Mapping[str, Any] | None = None,
    waha_check_fn: Callable[..., dict[str, Any]] | None = None,
    strict_private_tg: bool = False,
    mobile_enrich_min_icp: int | None = None,
    cold_email_enabled: bool | None = None,
) -> dict[str, Any]:
    """Run multi-layer contact waterfall on a single lead row without mutating input."""
    out = dict(row)
    cfg_strict_tg = False
    if isinstance(cfg, Mapping):
        for _sec_k in ("whales", "enrichment"):
            _sec = cfg.get(_sec_k)
            if isinstance(_sec, Mapping) and _sec.get("strict_private_tg") is True:
                cfg_strict_tg = True
                break
    eff_strict_private_tg = bool(strict_private_tg or cfg_strict_tg)

    for _pre_tg_k in ("username", "telegram_username", "tg_username"):
        _pre_raw = str(out.get(_pre_tg_k) or "").strip()
        if not _pre_raw:
            continue
        _pre_ok, _pre_reason = is_strict_verified_personal_tg(_pre_raw, out)
        if _is_hard_tg_rejection_reason(_pre_reason) or (eff_strict_private_tg and not _pre_ok):
            out["tg_rejected_candidate"] = _pre_raw.lstrip("@")
            out["tg_private_dm_verified"] = False
            out["tg_private_dm_reason"] = _pre_reason
            out["username"] = ""
            out["telegram_username"] = ""
            out["tg_username"] = ""
            if str(out.get("telegram_url") or "").strip():
                out["telegram_url"] = ""
            break

    custom_mode = any(
        fn is not None
        for fn in (monid_fn, treg_fn, http_get_fn, dm_finder_fn, dm_multi_finder_fn, tg_bridge_fn)
    )
    raw_links = out.get("links")
    if isinstance(raw_links, (list, tuple)):
        links_list = [str(u).strip() for u in raw_links if str(u or "").strip()]
    elif isinstance(raw_links, str) and raw_links.strip():
        links_list = [raw_links.strip()]
    else:
        links_list = []

    raw_project_url = str(out.get("project_url") or out.get("website") or out.get("site") or out.get("url") or "").strip()
    clean_project_url = _sanitize_project_url(raw_project_url)
    project_url = clean_project_url or raw_project_url
    if clean_project_url and str(out.get("project_url") or "").strip() and out.get("project_url") != clean_project_url:
        out["project_url"] = clean_project_url
    raw_dom = domain_of(project_url) or domain_of(str(out.get("domain") or out.get("company_domain") or ""))
    dom = root_company_domain(raw_dom) or raw_dom
    if dom and not str(out.get("company_domain") or "").strip():
        out["company_domain"] = dom
    row_cc = _infer_row_country_code(out, dom or raw_dom)
    company = str(out.get("company") or out.get("project") or out.get("name") or "").strip()
    lead_key = str(out.get("id") or dom or company or "lead").strip()

    email_pool: list[str] = []
    for key in ("work_email", "email"):
        val = str(out.get(key) or "").strip()
        if val:
            email_pool.append(val)

    # --- Tier 1: free local crawl ---
    crawled = crawl_domain_and_bio_links(project_url, extra_links=links_list, http_get_fn=http_get_fn)
    if (
        dom
        and raw_dom
        and dom != raw_dom
        and not (
            crawled.get("telegram_username")
            or crawled.get("whatsapp")
            or crawled.get("founder_linkedin")
            or crawled.get("contact_form_url")
        )
    ):
        root_crawled = crawl_domain_and_bio_links(f"https://{dom}", http_get_fn=http_get_fn)
        crawled["emails"] = list(crawled.get("emails") or []) + list(root_crawled.get("emails") or [])
        for ck in ("founder_x", "founder_linkedin", "whatsapp", "telegram_username", "instagram_url", "contact_form_url"):
            if not crawled.get(ck) and root_crawled.get(ck):
                crawled[ck] = root_crawled[ck]
        crawled["discovered_links"] = list(crawled.get("discovered_links") or []) + list(
            root_crawled.get("discovered_links") or []
        )
    email_pool.extend(crawled.get("emails") or [])

    if not str(out.get("contact_form_url") or "").strip() and crawled.get("contact_form_url"):
        out["contact_form_url"] = crawled["contact_form_url"]

    best_tier1_email = rank_and_pick_best_email(email_pool, domain=dom)
    if best_tier1_email:
        out["work_email"] = best_tier1_email
        out["email"] = best_tier1_email

    existing_x = x_profile_url(out)
    if not str(out.get("founder_x") or "").strip():
        if existing_x:
            out["founder_x"] = existing_x
        elif crawled.get("founder_x"):
            out["founder_x"] = crawled["founder_x"]
    if not linkedin_in_url(out.get("founder_linkedin") or "") and crawled.get("founder_linkedin"):
        out["founder_linkedin"] = crawled["founder_linkedin"]
    raw_wa_in = str(out.get("whatsapp") or "").strip()
    raw_phone_in = str(out.get("phone") or "").strip()
    existing_wa = _extract_whatsapp_url(raw_wa_in)
    if not existing_wa and ("wa.me/" in raw_phone_in.lower() or "whatsapp" in raw_phone_in.lower()):
        existing_wa = _extract_whatsapp_url(raw_phone_in)
    if not existing_wa and crawled.get("whatsapp"):
        existing_wa = _extract_whatsapp_url(crawled["whatsapp"])
    if existing_wa:
        out["whatsapp"] = existing_wa
        wa_digits = re.sub(r"\D", "", existing_wa)
        if wa_digits and not str(out.get("phone") or "").strip():
            out["phone"] = f"+{wa_digits}"
    if not str(out.get("instagram_url") or "").strip() and crawled.get("instagram_url"):
        out["instagram_url"] = crawled["instagram_url"]

    existing_tg = _has_personal_tg(out)
    if not existing_tg and crawled.get("telegram_username"):
        tg_handle = crawled["telegram_username"]
        out["username"] = tg_handle
        out["telegram_username"] = tg_handle
        out.setdefault("tg_bridge_match", "website_direct")
        out.setdefault("tg_handle_is_guessed", False)
    elif existing_tg:
        if not str(out.get("username") or "").strip():
            out["username"] = existing_tg
        if not str(out.get("telegram_username") or "").strip():
            out["telegram_username"] = existing_tg

    lead_cost = 0.0
    tier2_unlocked_contact = False
    lead_cap = resolve_per_lead_cap_usd(out, cfg=cfg)
    max_for_lead = min(lead_cap, float(budget_usd[0])) if budget_usd is not None and len(budget_usd) > 0 else lead_cap
    icp_score = _resolve_icp_score(out)
    is_super_whale = icp_score >= SUPER_WHALE_ICP_MIN or _parse_pool_usd(out.get("pool_usd")) >= SUPER_WHALE_POOL_MIN_USD

    def _remaining() -> float:
        return max(0.0, max_for_lead - lead_cost)

    active_treg = treg_fn if treg_fn is not None else (treg_call if check_treg_ready() else None)
    hlr_cache: dict[str, dict[str, Any]] = {}

    # --- Layer 0.4 (Monid Free Social sft, $0.00): independent of paid budget/tier2 ---
    has_free_social_target = bool(
        _extract_ig_handle(out.get("instagram_handle") or out.get("instagram_url") or "")
        or _extract_valid_x_handle_from_row(out)
        or _extract_tiktok_handle_from_row(out)
        or _extract_youtube_channel_from_row(out)
    )
    if (
        has_free_social_target
        and (free_social_fn is not None or (not custom_mode and is_monid_free_enabled()))
        and not (_has_personal_tg(out) or _extract_whatsapp_url(out.get("whatsapp") or ""))
    ):
        free_res = (
            free_social_fn(out)
            if free_social_fn is not None
            else fetch_free_social_profile_contacts(
                out,
                http_get_fn=http_get_fn,
                allow_paid_fallback=False,
            )
        )
        if isinstance(free_res, Mapping) and free_res:
            project_url, dom, row_cc, _ = _merge_monid_social_contacts(
                out,
                free_res,
                links_list=links_list,
                email_pool=email_pool,
                project_url=project_url,
                dom=dom,
                row_cc=row_cc,
                http_get_fn=http_get_fn,
                active_treg=active_treg,
                hlr_cache=hlr_cache,
            )

    # --- Layer 0.5 (monid): FB Page & IG Business Contact when TG/WA still missing ---
    has_fb_or_ig = bool(
        str(out.get("fb_page_url") or out.get("fb_page_id") or "").strip()
        or _extract_ig_handle(out.get("instagram_handle") or out.get("instagram_url") or "")
    )
    monid_allowed = allow_paid_tier2 and ((monid_fn is not None) or (not custom_mode and check_monid_ready()))
    budget_ok_monid = budget_usd is None or (len(budget_usd) > 0 and budget_usd[0] > 0.0)
    if (
        has_fb_or_ig
        and monid_allowed
        and budget_ok_monid
        and not (_has_personal_tg(out) or _extract_whatsapp_url(out.get("whatsapp") or ""))
    ):
        has_fb_target = bool(str(out.get("fb_page_url") or out.get("fb_page_id") or "").strip())
        est_monid_cost = COST_MONID_FB_CONTACT_USD if has_fb_target else COST_MONID_IG_CHAMELEON_USD
        monid_ep_hint = "anyapi:/facebook.page_contact" if has_fb_target else "anyapi:/instagram.profile_contact"
        if _remaining() + 1e-9 >= est_monid_cost and _check_budget_guard(
            budget_guard_fn, "monid", est_monid_cost, endpoint=monid_ep_hint
        ):
            fb_ig = fetch_fb_ig_business_contacts(out, monid_fn=monid_fn, http_get_fn=http_get_fn)
            monid_cost = float(fb_ig.get("cost_usd") or 0.0)
            if monid_cost > 0:
                lead_cost += monid_cost
                _record_cost_event(
                    cost_record_fn,
                    provider="monid",
                    endpoint=",".join(fb_ig.get("sources") or ["monid"]),
                    lead_key=lead_key,
                    cost_usd=monid_cost,
                    hit=bool(
                        fb_ig.get("phone")
                        or fb_ig.get("email")
                        or fb_ig.get("whatsapp")
                        or fb_ig.get("telegram_username")
                        or fb_ig.get("website")
                    ),
                )
            project_url, dom, row_cc, unlocked_monid = _merge_monid_social_contacts(
                out,
                fb_ig,
                links_list=links_list,
                email_pool=email_pool,
                project_url=project_url,
                dom=dom,
                row_cc=row_cc,
                http_get_fn=http_get_fn,
                active_treg=active_treg,
                hlr_cache=hlr_cache,
            )
            if unlocked_monid:
                tier2_unlocked_contact = True

    # --- Tier 1 DM lookup (supports up to MAX_DM_CANDIDATES = 3 decision makers) ---
    dm_candidates: list[dict[str, str]] = []
    if linkedin_in_url(out.get("founder_linkedin") or "") or (
        str(out.get("founder_name") or "").strip()
        and not _is_generic_or_empty_name(str(out.get("founder_name") or ""), company, dom)
    ):
        _add_dm_candidate(
            dm_candidates,
            {
                "founder_linkedin": out.get("founder_linkedin") or "",
                "founder_name": out.get("founder_name") or "",
                "role": out.get("role") or "",
                "work_email": out.get("work_email") or "",
            },
        )

    need_dm_lookup = (
        (not linkedin_in_url(out.get("founder_linkedin") or ""))
        or (dm_multi_finder_fn is not None and len(dm_candidates) < MAX_DM_CANDIDATES)
        or (
            not custom_mode
            and not out.get("secondary_contact_json")
            and len(dm_candidates) < MAX_DM_CANDIDATES
            and not (_has_personal_tg(out) or _extract_whatsapp_url(out.get("whatsapp") or ""))
        )
    )
    if need_dm_lookup and (company or dom):
        dm_rows: list[dict[str, Any]] = []
        if dm_multi_finder_fn is not None:
            try:
                sig = inspect.signature(dm_multi_finder_fn)
                if "limit" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    res_multi = dm_multi_finder_fn(company, dom, limit=MAX_DM_CANDIDATES)
                else:
                    res_multi = dm_multi_finder_fn(company, dom)
                if isinstance(res_multi, list):
                    dm_rows = [r for r in res_multi if isinstance(r, dict)]
                elif isinstance(res_multi, dict) and res_multi:
                    dm_rows = [res_multi]
            except Exception:
                dm_rows = []
        elif dm_finder_fn is not None:
            try:
                res_one = dm_finder_fn(company, dom) or {}
                if isinstance(res_one, list):
                    dm_rows = [r for r in res_one if isinstance(r, dict)]
                elif isinstance(res_one, dict) and res_one:
                    dm_rows = [res_one]
            except Exception:
                dm_rows = []
        else:
            dm_search_allowed = (
                allow_paid_tier2
                and (_remaining() + 1e-9 >= COST_CRAWL4AI_SEARCH_USD)
                and _check_budget_guard(
                    budget_guard_fn,
                    "treg",
                    COST_CRAWL4AI_SEARCH_USD,
                    endpoint="crawl4ai.web.search",
                )
            )
            multi_fn = getattr(_treg_enrich_mod, "find_company_decision_makers", None)
            if callable(multi_fn):
                if dm_search_allowed:
                    base_dm_treg = treg_fn if treg_fn is not None else (treg_call if check_treg_ready() else None)

                    def _dm_search_treg_wrapper(ep: str, **call_kw: Any) -> Any:
                        if base_dm_treg is None:
                            return None
                        if _remaining() + 1e-9 < COST_CRAWL4AI_SEARCH_USD:
                            return None
                        if not _check_budget_guard(
                            budget_guard_fn,
                            "treg",
                            COST_CRAWL4AI_SEARCH_USD,
                            endpoint=str(ep or "crawl4ai.web.search"),
                        ):
                            return None
                        res_s = base_dm_treg(ep, **call_kw)
                        if isinstance(res_s, dict):
                            s_cost = _extract_payload_cost(res_s, COST_CRAWL4AI_SEARCH_USD)
                            if s_cost > 0:
                                nonlocal lead_cost
                                lead_cost += s_cost
                                _record_cost_event(
                                    cost_record_fn,
                                    provider="treg",
                                    endpoint=str(ep or "crawl4ai.web.search"),
                                    lead_key=lead_key,
                                    cost_usd=s_cost,
                                    hit=bool(res_s),
                                )
                        return res_s

                    try:
                        sig = inspect.signature(multi_fn)
                        kw: dict[str, Any] = {"limit": MAX_DM_CANDIDATES}
                        if "treg_fn" in sig.parameters or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                        ):
                            kw["treg_fn"] = _dm_search_treg_wrapper
                        if base_dm_treg is not None:
                            res_multi = multi_fn(company, dom, **kw)
                            if isinstance(res_multi, list):
                                dm_rows = [r for r in res_multi if isinstance(r, dict)]
                    except Exception:
                        dm_rows = []
            elif find_company_decision_maker is not _ORIG_FIND_DM or (
                dm_search_allowed and treg_fn is None and check_treg_ready()
            ):
                try:
                    res_one = find_company_decision_maker(company, dom) or {}
                    if isinstance(res_one, dict) and res_one:
                        dm_rows = [res_one]
                    if find_company_decision_maker is _ORIG_FIND_DM and check_treg_ready():
                        lead_cost += COST_CRAWL4AI_SEARCH_USD
                        _record_cost_event(
                            cost_record_fn,
                            provider="treg",
                            endpoint="crawl4ai.web.search",
                            lead_key=lead_key,
                            cost_usd=COST_CRAWL4AI_SEARCH_USD,
                            hit=bool(dm_rows),
                        )
                except Exception:
                    dm_rows = []

        for dm_found in dm_rows[:MAX_DM_CANDIDATES]:
            _add_dm_candidate(dm_candidates, dm_found)
            dm_email = str(dm_found.get("work_email") or "").strip()
            if dm_email:
                email_pool.append(dm_email)
            dm_site = _sanitize_project_url(dm_found.get("project_url") or "")
            if dm_site and not project_url:
                project_url = dm_site
                out["project_url"] = dm_site
                dom = dom or root_company_domain(dm_site) or domain_of(dm_site)
                if dom and not str(out.get("company_domain") or "").strip():
                    out["company_domain"] = dom

        if dm_candidates:
            primary_dm = dm_candidates[0]
            if primary_dm.get("founder_linkedin") and not linkedin_in_url(out.get("founder_linkedin") or ""):
                out["founder_linkedin"] = primary_dm["founder_linkedin"]
            if primary_dm.get("founder_name") and not str(out.get("founder_name") or "").strip():
                out["founder_name"] = primary_dm["founder_name"]
            if primary_dm.get("telegram_username") and not _has_personal_tg(out):
                dm_tg = _has_personal_tg({"username": primary_dm["telegram_username"]})
                if dm_tg:
                    out["username"] = dm_tg
                    out["telegram_username"] = dm_tg
                    out["tg_username"] = dm_tg
                    out["telegram_url"] = f"https://t.me/{dm_tg}"
                    out["provider"] = "telegram"

    best_tier1_email = rank_and_pick_best_email(email_pool, domain=dom)
    if best_tier1_email:
        out["work_email"] = best_tier1_email
        out["email"] = best_tier1_email

    bridge_fn = bridge_lead_to_telegram if tg_bridge_fn is None else tg_bridge_fn
    _bridge_budget_guard = _make_bridge_budget_guard(
        paid_enabled=bool(allow_paid_tier2),
        remaining_fn=_remaining,
        budget_guard_fn=budget_guard_fn,
    )

    def _bridge_cost_record(
        *,
        provider: str,
        endpoint: str,
        lead_key: str = lead_key,
        cost_usd: float = 0.0,
        hit: bool = False,
    ) -> None:
        nonlocal lead_cost
        if cost_usd > 0:
            lead_cost += float(cost_usd)
        _record_cost_event(
            cost_record_fn,
            provider=provider,
            endpoint=endpoint,
            lead_key=lead_key,
            cost_usd=float(cost_usd),
            hit=bool(hit),
        )

    def _run_bridge(row_in: dict[str, Any]) -> Any:
        if tg_bridge_fn is not None:
            return bridge_fn(row_in)
        bridge_allow_paid = bool(
            allow_paid_tier2
            and (budget_usd is None or (len(budget_usd) > 0 and _remaining() > 0.0))
        )
        try:
            sig = inspect.signature(bridge_fn)
            params = sig.parameters
            if "allow_paid" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                return bridge_fn(
                    row_in,
                    allow_paid=bridge_allow_paid,
                    budget_guard_fn=_bridge_budget_guard,
                    cost_record_fn=_bridge_cost_record,
                    treg_fn=treg_fn,
                    monid_fn=monid_fn,
                )
        except (TypeError, ValueError):
            pass
        return bridge_fn(row_in)

    try:
        bridged = _run_bridge(out)
        _merge_bridge_result(out, bridged)
        if dm_candidates and _has_personal_tg(out):
            dm_candidates[0]["telegram_username"] = _has_personal_tg(out)
            if out.get("tg_bridge_match"):
                dm_candidates[0]["tg_bridge_match"] = str(out["tg_bridge_match"])
            if "tg_handle_is_guessed" in out:
                dm_candidates[0]["tg_handle_is_guessed"] = "1" if out["tg_handle_is_guessed"] else "0"
    except Exception as exc:
        logger.debug("tier1 tg_bridge failed: %s", exc)

    def _build_dm_bridge_row(dm_item: Mapping[str, str]) -> dict[str, Any]:
        dm_row = {
            k: v
            for k, v in out.items()
            if k
            not in {
                "username",
                "telegram_username",
                "tg_username",
                "telegram_url",
                "tg_bridge_match",
                "tg_handle_is_guessed",
                "founder_x",
                "founder_twitter",
                "x_url",
                "twitter_url",
                "twitter",
                "instagram_url",
                "instagram_handle",
                "instagram",
                "founder_linkedin",
                "linkedin_url",
                "linkedin",
                "founder_name",
                "name",
                "work_email",
                "email",
                "links",
            }
        }
        if dm_item.get("founder_name"):
            dm_row["founder_name"] = dm_item["founder_name"]
            dm_row["name"] = dm_item["founder_name"]
        if dm_item.get("founder_linkedin"):
            dm_row["founder_linkedin"] = dm_item["founder_linkedin"]
            dm_row["links"] = [dm_item["founder_linkedin"]]
        if dm_item.get("work_email"):
            dm_row["work_email"] = dm_item["work_email"]
            dm_row["email"] = dm_item["work_email"]
        if dm_item.get("role"):
            dm_row["role"] = dm_item["role"]
        return dm_row

    def _apply_primary_dm_fields(primary_dm: Mapping[str, str]) -> None:
        if primary_dm.get("founder_linkedin"):
            out["founder_linkedin"] = primary_dm["founder_linkedin"]
        if primary_dm.get("founder_name"):
            out["founder_name"] = primary_dm["founder_name"]
        if primary_dm.get("role"):
            out["role"] = primary_dm["role"]
        if primary_dm.get("work_email"):
            email_pool.append(primary_dm["work_email"])
        dm_tg = _has_personal_tg({"username": primary_dm.get("telegram_username") or ""})
        if dm_tg:
            out["username"] = dm_tg
            out["telegram_username"] = dm_tg
            out["tg_username"] = dm_tg
            out["telegram_url"] = f"https://t.me/{dm_tg}"
            out["provider"] = "telegram"
            if primary_dm.get("tg_bridge_match"):
                out["tg_bridge_match"] = primary_dm["tg_bridge_match"]
            if "tg_handle_is_guessed" in primary_dm:
                out["tg_handle_is_guessed"] = primary_dm["tg_handle_is_guessed"] in ("1", "true", True)
        if primary_dm.get("phone"):
            out["phone"] = primary_dm["phone"]
            if primary_dm.get("phone_line_type"):
                out["phone_line_type"] = primary_dm["phone_line_type"]

    def _rebalance_dm_candidates() -> None:
        if not dm_candidates:
            return
        best_idx = max(
            range(len(dm_candidates)),
            key=lambda idx: (
                1 if _is_valid_tg_handle(dm_candidates[idx].get("telegram_username") or "") else 0,
                1 if _extract_whatsapp_url(dm_candidates[idx].get("whatsapp") or "") else 0,
                1 if str(dm_candidates[idx].get("phone") or "").strip() else 0,
                -idx,
            ),
        )
        if best_idx != 0:
            chosen = dm_candidates.pop(best_idx)
            dm_candidates.insert(0, chosen)
            _apply_primary_dm_fields(dm_candidates[0])
        elif dm_candidates[0].get("phone") and not str(out.get("phone") or "").strip():
            out["phone"] = dm_candidates[0]["phone"]
            if dm_candidates[0].get("phone_line_type"):
                out["phone_line_type"] = dm_candidates[0]["phone_line_type"]
        if len(dm_candidates) > 2:
            tail = sorted(
                dm_candidates[1:],
                key=lambda item: (
                    1 if _is_valid_tg_handle(item.get("telegram_username") or "") else 0,
                    1 if _extract_whatsapp_url(item.get("whatsapp") or "") else 0,
                    1 if str(item.get("phone") or "").strip() else 0,
                ),
                reverse=True,
            )
            dm_candidates[1:] = tail

    # --- Tier 2: paid treg email + phone waterfall + HLR filter ---
    has_tg = bool(_has_personal_tg(out))
    has_wa = bool(_extract_whatsapp_url(out.get("whatsapp") or ""))
    has_personal_email = is_personal_or_exec_email(str(out.get("work_email") or ""), dom)
    budget_ok = budget_usd is None or (len(budget_usd) > 0 and budget_usd[0] + 1e-9 >= COST_CRAWL4AI_PHONE_USD)

    if (
        allow_paid_tier2
        and budget_ok
        and icp_score >= 70
        and not (has_tg or has_wa)
    ):
        if active_treg is not None:
            unlocked_identity = False
            li_url = linkedin_in_url(out.get("founder_linkedin") or "")
            existing_dm_count = len(dm_candidates)

            # Step 2A-1: Multi-DM employee lookup (up to 3 roles: Founder/CEO, CMO/Growth, Paid Social/Performance)
            # Runs whenever TG & WA are still missing and < 3 DMs found, EVEN if primary li_url is populated!
            if (
                not (_has_personal_tg(out) or _extract_whatsapp_url(out.get("whatsapp") or ""))
                and len(dm_candidates) < MAX_DM_CANDIDATES
                and dom
            ):
                emp_dms: list[dict[str, str]] = []
                if _remaining() + 1e-9 >= COST_LIMADATA_EMP_USD and _check_budget_guard(
                    budget_guard_fn, "treg", COST_LIMADATA_EMP_USD, endpoint="limadata.people.employees.search"
                ):
                    try:
                        lima_payload = _call_treg_with_cap(
                            active_treg,
                            "limadata.people.employees.search",
                            max_cost=_remaining(),
                            method="POST",
                            data={"company_domains": [dom], "limit": 6},
                        )
                    except Exception:
                        lima_payload = None
                    emp_dms = _pick_decision_makers(lima_payload, limit=MAX_DM_CANDIDATES)
                    lima_cost = (
                        _extract_payload_cost(lima_payload, COST_LIMADATA_EMP_USD)
                        if (emp_dms or _extract_payload_cost(lima_payload, 0.0) > 0)
                        else 0.0
                    )
                    if lima_cost > 0:
                        lead_cost += lima_cost
                        _record_cost_event(
                            cost_record_fn,
                            provider="treg",
                            endpoint="limadata.people.employees.search",
                            lead_key=lead_key,
                            cost_usd=lima_cost,
                            hit=bool(emp_dms),
                        )

                if (
                    not emp_dms
                    and _remaining() + 1e-9 >= COST_LEADMAGIC_EMP_USD
                    and _check_budget_guard(
                        budget_guard_fn, "treg", COST_LEADMAGIC_EMP_USD, endpoint="leadmagic.x.employee-finder"
                    )
                ):
                    try:
                        emp_payload = _call_treg_with_cap(
                            active_treg,
                            "leadmagic.x.employee-finder",
                            max_cost=_remaining(),
                            method="POST",
                            data={"company_domain": dom, "limit": 6},
                        )
                    except Exception:
                        emp_payload = None
                    emp_dms = _pick_decision_makers(emp_payload, limit=MAX_DM_CANDIDATES)
                    emp_cost = (
                        _extract_payload_cost(emp_payload, COST_LEADMAGIC_EMP_USD)
                        if (emp_dms or _extract_payload_cost(emp_payload, 0.0) > 0)
                        else 0.0
                    )
                    if emp_cost > 0:
                        lead_cost += emp_cost
                        _record_cost_event(
                            cost_record_fn,
                            provider="treg",
                            endpoint="leadmagic.x.employee-finder",
                            lead_key=lead_key,
                            cost_usd=emp_cost,
                            hit=bool(emp_dms),
                        )

                for dm_found in emp_dms:
                    _add_dm_candidate(dm_candidates, dm_found)
                    dm_email = str(dm_found.get("work_email") or "").strip()
                    if dm_email:
                        email_pool.append(dm_email)

                dm_info = emp_dms[0] if emp_dms else {}
                if dm_info.get("founder_linkedin") and not linkedin_in_url(out.get("founder_linkedin") or ""):
                    out["founder_linkedin"] = dm_info["founder_linkedin"]
                    unlocked_identity = True
                    tier2_unlocked_contact = True
                if dm_info.get("founder_name"):
                    if not str(out.get("founder_name") or "").strip():
                        out["founder_name"] = dm_info["founder_name"]
                        unlocked_identity = True
                    if _is_generic_or_empty_name(str(out.get("name") or ""), company, dom):
                        out["name"] = dm_info["founder_name"]
                if dm_info.get("work_email"):
                    unlocked_identity = True
                    tier2_unlocked_contact = True

            # Step 2A-2: 100% pay-per-call treg email cascade ahead of expensive mobile lookups:
            # apollo.people.bulk_enrich -> findymail -> treg.people.email.find + treg.people.email.verify
            best_email_so_far = rank_and_pick_best_email(email_pool, domain=dom)
            has_good_email_now = is_personal_or_exec_email(best_email_so_far, dom)
            if not has_good_email_now:
                cascade_res = run_treg_email_cascade(
                    dm_candidates,
                    dom=dom,
                    lead_key=lead_key,
                    active_treg=active_treg,
                    remaining_fn=_remaining,
                    budget_guard_fn=budget_guard_fn,
                    cost_record_fn=cost_record_fn,
                    fallback_name=str(out.get("founder_name") or "").strip(),
                    fallback_linkedin=linkedin_in_url(out.get("founder_linkedin") or "") or li_url,
                )
                lead_cost += float(cascade_res.get("cost") or 0.0)
                if cascade_res.get("emails"):
                    email_pool.extend(cascade_res["emails"])
                if cascade_res.get("email"):
                    picked_cascade = str(cascade_res["email"])
                    if dm_candidates and not dm_candidates[0].get("work_email"):
                        dm_candidates[0]["work_email"] = picked_cascade
                    if cascade_res.get("email_source"):
                        out["email_source"] = cascade_res["email_source"]
                    out["email_verified"] = bool(cascade_res.get("email_verified"))
                    if cascade_res.get("email_verify_status"):
                        out["email_verify_status"] = str(cascade_res["email_verify_status"])
                    if picked_cascade != best_tier1_email or is_personal_or_exec_email(picked_cascade, dom):
                        unlocked_identity = True
                        tier2_unlocked_contact = True
                elif cascade_res.get("rejected_invalid_emails"):
                    out["email_verify_status"] = "invalid"
                    out["email_verified"] = False

            if unlocked_identity and not _has_personal_tg(out):
                try:
                    bridged2 = _run_bridge(out)
                    _merge_bridge_result(out, bridged2)
                    if _has_personal_tg(out):
                        tier2_unlocked_contact = True
                        if dm_candidates:
                            dm_candidates[0]["telegram_username"] = _has_personal_tg(out)
                            if out.get("tg_bridge_match"):
                                dm_candidates[0]["tg_bridge_match"] = str(out["tg_bridge_match"])
                            if "tg_handle_is_guessed" in out:
                                dm_candidates[0]["tg_handle_is_guessed"] = (
                                    "1" if out["tg_handle_is_guessed"] else "0"
                                )
                except Exception as exc:
                    logger.debug("tier2 tg_bridge failed: %s", exc)

        # Bridge newly discovered 2nd and 3rd DMs until TG is found (works even if active_treg is None)
        if not _has_personal_tg(out) and len(dm_candidates) > 1:
            for dm_item in dm_candidates[1:MAX_DM_CANDIDATES]:
                if _is_valid_tg_handle(dm_item.get("telegram_username") or ""):
                    tier2_unlocked_contact = True
                    break
                try:
                    bridged_dm = _run_bridge(_build_dm_bridge_row(dm_item))
                except Exception as exc:
                    logger.debug("tier2 multi-dm tg_bridge failed: %s", exc)
                    bridged_dm = None
                if isinstance(bridged_dm, dict):
                    dm_tg = _has_personal_tg(bridged_dm)
                    if dm_tg:
                        _dm_tg_ok, _dm_tg_reason = is_strict_verified_personal_tg(dm_tg, bridged_dm)
                        if _is_hard_tg_rejection_reason(_dm_tg_reason):
                            continue
                        dm_item["telegram_username"] = dm_tg
                        if bridged_dm.get("tg_bridge_match"):
                            dm_item["tg_bridge_match"] = str(bridged_dm["tg_bridge_match"])
                        if "tg_handle_is_guessed" in bridged_dm:
                            dm_item["tg_handle_is_guessed"] = (
                                "1" if bridged_dm["tg_handle_is_guessed"] else "0"
                            )
                        tier2_unlocked_contact = True
                        break

        _rebalance_dm_candidates()

        if active_treg is not None:
            # Step 2B: Layer 1 Phone Waterfall + HLR Filter (for up to MAX_DM_CANDIDATES = 3 DMs)
            # Only runs if TG, WA, and mobile phone are still missing.
            if not (
                _has_personal_tg(out)
                or _extract_whatsapp_url(out.get("whatsapp") or "")
                or str(out.get("phone") or "").strip()
            ):
                if not dm_candidates:
                    fallback_name = str(out.get("founder_name") or "").strip()
                    fallback_email = rank_and_pick_best_email(email_pool, domain=dom)
                    if fallback_name and not _is_generic_or_empty_name(fallback_name, company, dom):
                        _add_dm_candidate(
                            dm_candidates,
                            {"founder_name": fallback_name, "work_email": fallback_email},
                        )
                    elif fallback_email and is_personal_or_exec_email(fallback_email, dom):
                        _add_dm_candidate(dm_candidates, {"work_email": fallback_email})

                enr_cfg = cfg.get("enrichment") if isinstance(cfg, Mapping) and isinstance(cfg.get("enrichment"), Mapping) else {}
                raw_co_cap = enr_cfg.get("contactout_verified_cap_usd", CONTACTOUT_VERIFIED_PHONE_CAP_USD)
                base_co_cap = CONTACTOUT_VERIFIED_PHONE_CAP_USD if raw_co_cap is None else max(0.0, float(raw_co_cap))
                co_lead_budget = [base_co_cap]
                any_mobile_gate_blocked = False
                for dm_item in dm_candidates[:MAX_DM_CANDIDATES]:
                    if dm_item.get("phone"):
                        continue
                    company_has_phone = any(bool(d.get("phone")) for d in dm_candidates)
                    wf_res = _run_phone_waterfall_for_dm(
                        dm_item,
                        dom=dom,
                        lead_key=lead_key,
                        active_treg=active_treg,
                        remaining_fn=_remaining,
                        is_super_whale=is_super_whale,
                        hlr_cache=hlr_cache,
                        budget_guard_fn=budget_guard_fn,
                        cost_record_fn=cost_record_fn,
                        icp_score=icp_score,
                        cfg=cfg,
                        batch_budget_remaining_fn=(
                            (lambda: max(0.0, float(budget_usd[0]) - lead_cost))
                            if (budget_usd is not None and len(budget_usd) > 0)
                            else None
                        ),
                        co_budget_remaining=[0.0] if company_has_phone else co_lead_budget,
                        default_country=row_cc,
                        jev_fit=float(out.get("jev_fit") or 0.0),
                        mobile_enrich_min_icp=mobile_enrich_min_icp,
                    )
                    lead_cost += float(wf_res.get("cost") or 0.0)
                    if wf_res.get("mobile_gate_blocked"):
                        any_mobile_gate_blocked = True
                    if wf_res.get("phone"):
                        dm_item["phone"] = str(wf_res["phone"])
                        dm_item["phone_line_type"] = str(wf_res.get("line_type") or "UNKNOWN")
                        tier2_unlocked_contact = True

                _rebalance_dm_candidates()
                if any_mobile_gate_blocked and not str(out.get("phone") or "").strip():
                    out["mobile_gate_blocked"] = True
                    out["mobile_gate_min_icp"] = resolve_mobile_enrich_min_icp(
                        cfg=cfg, min_icp=mobile_enrich_min_icp
                    )

    # Persist 2nd DM into secondary_contact_json (+ 3rd+ DM alternates when present)
    if len(dm_candidates) >= 2:
        _rebalance_dm_candidates()
        out["secondary_contact_json"] = _build_secondary_contact_json(
            dm_candidates[1],
            extra_candidates=dm_candidates[2:MAX_DM_CANDIDATES],
        )

    # --- Layer 2 ($0 WAHA Core): verify WhatsApp existence for resolved phones (unblocked for +1 US unless CRMTG_BLOCK_US_COLD_WA=1) ---
    resolved_phone = _normalize_phone_e164(out.get("phone") or "", default_country=row_cc)
    if resolved_phone:
        us_cold_blocked = False
        is_nanp_num = is_us_phone(resolved_phone) or _is_us_or_nanp_phone(
            out.get("phone") or "", default_country=row_cc
        )
        if is_nanp_num:
            try:
                from app.whatsapp_gateway import is_us_cold_wa_blocked

                us_cold_blocked = bool(is_us_cold_wa_blocked(resolved_phone)[0])
            except ImportError:
                us_cold_blocked = str(os.getenv("CRMTG_BLOCK_US_COLD_WA") or "0").strip().lower() in (
                    "1",
                    "true",
                    "yes",
                    "on",
                )
        if us_cold_blocked:
            out["wa_skipped_us"] = True
            out["wa_verified"] = False
        else:
            checker = check_whatsapp_exists if waha_check_fn is None else waha_check_fn
            try:
                waha_res = checker(resolved_phone)
            except Exception as exc:
                logger.debug("WAHA check failed for %s: %s", resolved_phone, exc)
                waha_res = {
                    "phone": resolved_phone,
                    "exists": None,
                    "jid": "",
                    "checked": False,
                    "error": f"request_error:{type(exc).__name__}",
                }
            if isinstance(waha_res, Mapping) and waha_res.get("checked") is True:
                if waha_res.get("exists") is True:
                    out["wa_verified"] = True
                    out["wa_jid"] = str(waha_res.get("jid") or f"{resolved_phone.lstrip('+')}@c.us")
                    if not _extract_whatsapp_url(out.get("whatsapp") or ""):
                        out["whatsapp"] = f"https://wa.me/{resolved_phone.lstrip('+')}"
                else:
                    out["wa_verified"] = False
                    out["wa_exists"] = False
            elif waha_check_fn is not None or str(os.getenv("WAHA_BASE_URL") or "").strip():
                out["wa_verified"] = False
                if isinstance(waha_res, Mapping) and waha_res.get("error"):
                    out["wa_check_error"] = str(waha_res["error"])

    actual_spent = round(lead_cost, 6)
    if budget_usd is not None and len(budget_usd) > 0 and actual_spent > 0:
        budget_usd[0] = max(0.0, round(budget_usd[0] - actual_spent, 6))
    lead_cost = actual_spent

    # --- Final canonicalization + Strict Private-DM-Only TG Guard ---
    final_email = rank_and_pick_best_email(email_pool, domain=dom)
    out["work_email"] = final_email
    out["email"] = final_email
    out["lead_cost"] = round(lead_cost, 6)

    final_tg = _has_personal_tg(out)
    if final_tg:
        _final_tg_ok, _final_tg_reason = is_strict_verified_personal_tg(final_tg, out)
        out["tg_private_dm_verified"] = bool(_final_tg_ok)
        out["tg_private_dm_reason"] = _final_tg_reason
        if _is_hard_tg_rejection_reason(_final_tg_reason) or (eff_strict_private_tg and not _final_tg_ok):
            out["tg_rejected_candidate"] = final_tg
            out["username"] = ""
            out["telegram_username"] = ""
            out["tg_username"] = ""
            if str(out.get("telegram_url") or "").strip():
                out["telegram_url"] = ""
            final_tg = ""

    seen_links: set[str] = set()
    merged_links: list[str] = []

    def _add_link(url: Any) -> None:
        su = str(url or "").strip()
        if not su or not su.lower().startswith(("http://", "https://")):
            return
        key = su.casefold()
        if key not in seen_links:
            seen_links.add(key)
            merged_links.append(su)

    for existing_u in links_list + (out.get("links") if isinstance(out.get("links"), list) else []):
        _add_link(existing_u)
    _add_link(project_url)
    for disc_u in crawled.get("discovered_links") or []:
        _add_link(disc_u)
    if final_tg:
        _add_link(f"https://t.me/{final_tg}")
    for key in ("whatsapp", "founder_x", "founder_linkedin", "instagram_url", "telegram_url", "contact_form_url"):
        _add_link(out.get(key))
    out["links"] = merged_links

    has_any_contact = bool(
        final_tg
        or _extract_whatsapp_url(out.get("whatsapp") or "")
        or str(out.get("phone") or "").strip()
        or x_profile_url(out)
        or _extract_valid_x_handle_from_row(out)
        or str(out.get("founder_x") or "").strip()
        or linkedin_in_url(out.get("founder_linkedin") or "")
        or str(out.get("instagram_url") or "").strip()
        or str(out.get("contact_form_url") or "").strip()
        or final_email
    )
    if tier2_unlocked_contact:
        out["contact_waterfall_tier"] = "tier2"
    elif has_any_contact:
        out["contact_waterfall_tier"] = "tier1"
    else:
        out["contact_waterfall_tier"] = "none"

    route_info = resolve_preferred_outreach_route(out, cold_email_enabled=cold_email_enabled)
    out["channel_route"] = route_info["channel_route"]
    out["needs_messenger_bridge"] = route_info["needs_messenger_bridge"]
    out["email_backlog"] = route_info["email_backlog"]
    out["active_channels"] = list(route_info["active_channels"])
    out["route_target"] = route_info["route_target"]
    out["route_reason"] = route_info["route_reason"]
    out["outreach_route"] = route_info

    return out


def _stdlib_load_dotenv(env_path: Path) -> None:
    if (os.getenv("CRMTG_E2E_SANDBOX") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return
    if (os.getenv("CRMTG_SKIP_DOTENV") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return
    if not env_path.is_file():
        return
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            os.environ.setdefault(key, val)


def _load_env() -> None:
    env_path = ROOT / ".env"
    try:
        try:
            from leadgen import vps_autonomous_replenish
        except ImportError:
            import vps_autonomous_replenish
        vps_autonomous_replenish._load_dotenv_if_allowed(env_path)
    except Exception:
        _stdlib_load_dotenv(env_path)


def main(argv: list[str] | None = None) -> int:
    _load_env()

    parser = argparse.ArgumentParser(description="Two-tier contact waterfall enrichment for JSONL leads")
    parser.add_argument("--input", required=True, help="Input JSONL path")
    parser.add_argument("--output", required=True, help="Output JSONL path")
    parser.add_argument("--max-budget-usd", type=float, default=0.10, help="Total paid Tier-2 USD cap")
    parser.add_argument("--no-paid-tier2", action="store_true", help="Disable paid treg Tier-2 fallback")
    args = parser.parse_args(argv)

    in_path = Path(args.input)
    rows: list[dict[str, Any]] = []
    if in_path.is_file():
        for line in in_path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)

    initial_budget = max(0.0, float(args.max_budget_usd))
    budget = [initial_budget]
    enriched = [
        enrich_lead_contacts(
            row,
            allow_paid_tier2=not args.no_paid_tier2,
            budget_usd=budget,
        )
        for row in rows
    ]

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        for row in enriched:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    t1 = sum(1 for r in enriched if r.get("contact_waterfall_tier") == "tier1")
    t2 = sum(1 for r in enriched if r.get("contact_waterfall_tier") == "tier2")
    t0 = sum(1 for r in enriched if r.get("contact_waterfall_tier") == "none")
    spent = max(0.0, round(initial_budget - budget[0], 6))
    print(
        f"contact_waterfall: total={len(enriched)} tier1={t1} tier2={t2} none={t0} spent=${spent:.5f}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
