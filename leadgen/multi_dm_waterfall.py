#!/usr/bin/env python3
"""Role-diverse Multi-DM Decision-Maker Waterfall with verified Email & 5-step Phone/WA gate.

Discovers 2-3 decision-makers per qualified company:
  - DM #1: Economic Buyer (Founder, Co-Founder, CEO, Owner, President)
  - DM #2: Operational Champion (CMO, Head of Growth, VP Marketing, Head of UA,
           Growth Lead, Creative Strategist, Performance Marketing, Marketing Director;
           or 2nd Co-Founder if <15 staff)
  - DM #3 (optional): Next distinct Economic Buyer or Operational Champion

Verified treg endpoint cascade:
  - Identity: apollo.people.search ($0) -> blitzapi.people.waterfall-icp ($0.001)
              -> blitzapi.people.employee-finder ($0.001) -> serper.web.search X-Ray ($0.001)
  - Email:    site_contacts ($0) -> blitzapi.people.email.find ($0.001)
              -> findymail.search.name / findymail.search.business-profile ($0.0198)
              -> apollo.people.bulk_enrich ($0.026)
  - Verify:   millionverifier.people.email.verify ($0.00178) / treg.people.email.verify ($0.00075)
              -> bounceban.people.email.verify.waterfall ($0.004) ONLY on catch_all/unknown
  - Phone/WA: blitzapi.people.phone.find ($0.001, ONLY verified LPRs!) -> toll-free reject
              -> hlrlookup.people.phone.validate ($0 FREE, mobile-only!) -> optional wa_probe_fn
              (NEVER scrapes footer wa.me support buttons; NEVER fakes is_on_whatsapp=True)
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
import inspect
import re
from typing import Any
from urllib.parse import unquote

try:
    from leadgen.lead_helpers import (
        _is_disposable_or_bogus_email,
        _is_personal_or_exec_email,
        domain_of,
        email_of_text,
        linkedin_in_url,
        normalize_e164,
        root_company_domain,
        x_profile_url,
    )
    from leadgen.treg_client import call_with_cost
except ImportError:  # pragma: no cover - direct script execution fallback
    from lead_helpers import (  # type: ignore[no-redef]
        _is_disposable_or_bogus_email,
        _is_personal_or_exec_email,
        domain_of,
        email_of_text,
        linkedin_in_url,
        normalize_e164,
        root_company_domain,
        x_profile_url,
    )
    from treg_client import call_with_cost  # type: ignore[no-redef]

EST_COST_APOLLO_SEARCH = 0.0
EST_COST_BLITZ_SEARCH = 0.001
EST_COST_SERPER_SEARCH = 0.001
EST_COST_BLITZ_EMAIL = 0.001
EST_COST_TREG_EMAIL_FIND = 0.00099
EST_COST_FINDYMAIL = 0.0198
EST_COST_APOLLO_BULK_ENRICH = 0.026
EST_COST_MILLIONVERIFIER = 0.00178
EST_COST_TREG_EMAIL_VERIFY = 0.00075
EST_COST_FILTRAT_CATCHALL = 0.0009
EST_COST_BOUNCEBAN = 0.004
EST_COST_BLITZ_PHONE = 0.001
EST_COST_TREG_PHONE_FIND = 0.001
TREG_PHONE_ROUTE_MAX_COST = 0.015
EST_COST_HLR_VALIDATE = 0.0
EST_COST_HLR_NETWORK = 0.003304
EST_COST_TRESTLE_CONTACT_VERIFY = 0.03
EST_COST_TRESTLE_PHONE_VERIFY = 0.015

_BANNED_IG_HANDLES: frozenset[str] = frozenset(
    {
        "p", "reel", "reels", "explore", "stories", "popular", "about",
        "accounts", "directory", "legal", "tv", "tags", "locations",
        "developer", "privacy", "terms", "help", "press", "web", "direct",
    }
)
_LOOKALIKE_ORG_NOISE_RE = re.compile(
    r"\b(?:center|clinic|hospital|care\s+management|agency|pants|restaurant|cafe|"
    r"bakery|realty|mortgage|insurance|plumbing|roofing|dental|church|school|"
    r"university|college|consulting|staffing|recruiting|her\.ceo|runlayer|wildfang)\b",
    re.I,
)
_COMPANY_LI_URL_RE = re.compile(r"(?:https?://)?(?:[a-z]+\.)?linkedin\.com/company/([A-Za-z0-9._-]+)", re.I)

_WIRELESS_CARRIER_RE = re.compile(
    r"\b(?:wireless|t-?mobile|at&t\s+mobility|cingular|sprint|us\s+cellular|cricket|"
    r"metro\s*pcs|metro\s+by\s+t-?mobile|mint\s+mobile|visible|boost\s+mobile|"
    r"rogers\s+wireless|bell\s+mobility|telus\s+mobility|vodafone|o2\b|three\b|ee\s+limited|"
    r"orange|telefonica|telekom|mobilfunk|cellular)\b",
    re.I,
)
_VOIP_OR_WIRELINE_CARRIER_RE = re.compile(
    r"\b(?:voip|twilio|bandwidth|ringcentral|google\s+voice|comcast|charter|spectrum|"
    r"cox\s+communications|centurylink|lumen|level\s*3|onvoy|sinch|telnyx|vonage|"
    r"magicjack|textnow|textfree|peerless|inteliquent|landline|wireline)\b",
    re.I,
)


def _email_matches_company_domain(email: str, company_domain: str) -> bool:
    """Reject off-domain emails (e.g. fsastore.com matched to liveoptimum.co)."""
    if not email or "@" not in email:
        return False
    clean_co = root_company_domain(company_domain)
    if not clean_co:
        return True
    em_dom = root_company_domain(email.rsplit("@", 1)[-1])
    return bool(em_dom and em_dom == clean_co)

_ECONOMIC_BUYER_RE = re.compile(
    r"\b(?:co[\s\-]?founder|founder|ceo|chief\s+executive|owner|president|managing\s+partner)\b",
    re.I,
)
_OPERATIONAL_CHAMPION_RE = re.compile(
    r"\b(?:cmo|chief\s+marketing|head\s+of\s+growth|vp\s+(?:of\s+)?marketing|vp\s+(?:of\s+)?growth|"
    r"head\s+of\s+ua|user\s+acquisition|growth\s+lead|head\s+of\s+marketing|creative\s+strategist|"
    r"performance\s+marketing|paid\s+(?:social|acquisition|media)|marketing\s+director|"
    r"growth\s+director|director\s+of\s+marketing|director\s+of\s+growth|head\s+of\s+brand|"
    r"head\s+of\s+content|head\s+of\s+social|ecommerce\s+director|ecom\s+director)\b",
    re.I,
)
_EXCLUDE_ROLE_RE = re.compile(
    r"\b(?:assistant|executive\s+assistant|intern|internship|advisor|board\s+member|"
    r"investor|recruiter|talent\s+acquisition|human\s+resources|\bhr\b|accountant|"
    r"bookkeeper|customer\s+support|customer\s+service|helpdesk|receptionist)\b",
    re.I,
)

_SUPPORT_OR_TOLLFREE_PREFIXES = (
    "1800", "1822", "1833", "1844", "1855", "1866", "1877", "1888",
    "44800", "44808", "44300", "44845", "44870",
    "611800", "611300", "49800", "33800", "34900", "31800",
    "971800", "966800", "7800",
)

_IG_URL_RE = re.compile(r"(?:https?://)?(?:www\.)?instagram\.com/([A-Za-z0-9._]{2,32})", re.I)
_TG_HANDLE_RE = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{4,32})", re.I)


def classify_dm_role(title: str) -> str:
    """Classify a title into economic_buyer, operational_champion, or other."""
    t = " ".join(str(title or "").split()).strip()
    if not t:
        return "other"
    if _EXCLUDE_ROLE_RE.search(t):
        return "other"
    if _ECONOMIC_BUYER_RE.search(t):
        return "economic_buyer"
    if _OPERATIONAL_CHAMPION_RE.search(t):
        return "operational_champion"
    return "other"


def is_toll_free_or_support_phone(phone_e164: str) -> bool:
    """Return True for toll-free, repeating, sequential, or malformed phone numbers."""
    norm = normalize_e164(phone_e164)
    if not norm:
        return True
    digits = re.sub(r"\D", "", norm)
    if not (7 <= len(digits) <= 15):
        return True
    if len(set(digits)) == 1 or digits.startswith("1234567"):
        return True
    return digits.startswith(_SUPPORT_OR_TOLLFREE_PREFIXES)


def _clean_domain(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    host = domain_of(text)
    if host:
        return host
    cleaned = re.sub(r"^https?://", "", text, flags=re.I)
    cleaned = cleaned.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    cleaned = cleaned.lower().removeprefix("www.").rstrip(".")
    return cleaned if "." in cleaned else ""


def _invoke_treg(
    treg_fn: Callable[..., Any] | None,
    endpoint: str,
    *,
    method: str = "POST",
    data: dict[str, Any] | None = None,
    query: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    est_cost_usd: float = 0.0,
) -> tuple[int | None, dict[str, Any] | None, float]:
    if treg_fn is None:
        return call_with_cost(endpoint, method=method, data=data, query=query, headers=headers)
    try:
        sig = inspect.signature(treg_fn)
        params = sig.parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kw: dict[str, Any] = {}
        if has_varkw or "method" in params:
            kw["method"] = method
        if (has_varkw or "data" in params) and data is not None:
            kw["data"] = data
        if (has_varkw or "query" in params) and query is not None:
            kw["query"] = query
        if (has_varkw or "headers" in params) and headers is not None:
            kw["headers"] = headers
        res = treg_fn(endpoint, **kw)
    except Exception:
        return None, None, 0.0
    if isinstance(res, tuple):
        if len(res) >= 3:
            st = int(res[0]) if res[0] is not None else None
            body = res[1] if isinstance(res[1], dict) else None
            return st, body, max(0.0, float(res[2] or 0.0))
        if len(res) == 2:
            st = int(res[0]) if res[0] is not None else None
            body = res[1] if isinstance(res[1], dict) else None
            charged = est_cost_usd if (st is not None and st < 400 and body is not None) else 0.0
            return st, body, charged
    if isinstance(res, Mapping):
        return 200, dict(res), est_cost_usd
    return None, None, 0.0


def _split_name(full_name: str, first_name: str = "", last_name: str = "") -> tuple[str, str, str]:
    fn = str(first_name or "").strip()
    ln = str(last_name or "").strip()
    if "***" in ln or "*" in ln:
        ln = ""
    full = " ".join(str(full_name or "").split()).strip()
    if not full:
        full = " ".join(p for p in (fn, ln) if p).strip()
    elif not fn:
        parts = full.split()
        fn = parts[0]
        ln = " ".join(parts[1:]) if len(parts) > 1 else ""
    return full, fn, ln


def _clean_ig_url(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    m = _IG_URL_RE.search(raw)
    if m:
        handle = m.group(1).strip("._")
        if handle and handle.lower() not in _BANNED_IG_HANDLES:
            return f"https://instagram.com/{handle}"
    if "://" not in raw and "/" not in raw and re.fullmatch(r"@?[A-Za-z0-9._]{2,32}", raw):
        clean_h = raw.lstrip("@").strip("._")
        if clean_h and clean_h.lower() not in _BANNED_IG_HANDLES:
            return f"https://instagram.com/{clean_h}"
    return ""


def _clean_tg_handle(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    m = _TG_HANDLE_RE.search(raw)
    if m:
        return m.group(1)
    bare = raw.lstrip("@")
    if re.fullmatch(r"[A-Za-z0-9_]{4,32}", bare):
        return bare
    return ""


def _normalize_person_candidate(raw: Mapping[str, Any], *, source: str) -> dict[str, Any] | None:
    first = str(raw.get("first_name") or "").strip()
    last = str(raw.get("last_name") or "").strip()
    full_in = str(raw.get("full_name") or raw.get("name") or "").strip()
    full, fn, ln = _split_name(full_in, first, last)

    title = str(raw.get("title") or raw.get("job_title") or raw.get("role") or raw.get("headline") or "").strip()
    if not title:
        exps = raw.get("experiences")
        if isinstance(exps, list):
            for exp in exps:
                if isinstance(exp, Mapping) and exp.get("job_is_current"):
                    title = str(exp.get("job_title") or "").strip()
                    if title:
                        break
    li = linkedin_in_url(raw.get("linkedin_url") or raw.get("linkedin") or raw.get("founder_linkedin") or "")
    email = email_of_text(raw.get("email") or raw.get("work_email") or "")
    if email and not _is_personal_or_exec_email(email):
        email = ""
    x_url = x_profile_url(raw)
    tg = _clean_tg_handle(raw.get("tg") or raw.get("telegram") or raw.get("username") or "")
    ig = _clean_ig_url(raw.get("ig") or raw.get("instagram") or raw.get("instagram_url") or "")

    role_class = classify_dm_role(title)
    if role_class == "other":
        return None
    if not (full or li or email):
        return None
    return {
        "apollo_id": str(raw.get("id") or "").strip() if source == "apollo" else "",
        "name": full,
        "first_name": fn,
        "last_name": ln,
        "role": title,
        "role_class": role_class,
        "source": source,
        "linkedin": li,
        "email": email,
        "x": x_url,
        "tg": tg,
        "ig": ig,
    }


def _dedup_key_for_candidate(cand: Mapping[str, Any]) -> str:
    li = str(cand.get("linkedin") or "").lower().rstrip("/")
    if li:
        slug = unquote(li.rsplit("/in/", 1)[-1]).strip("/")
        return f"li:{slug}"
    em = str(cand.get("email") or "").lower().strip()
    if em:
        return f"em:{em}"
    nm = re.sub(r"[^a-z0-9]+", "", str(cand.get("name") or "").lower())
    if nm:
        return f"nm:{nm}"
    aid = str(cand.get("apollo_id") or "").strip()
    return f"ap:{aid}" if aid else ""


def _merge_candidate(existing: dict[str, Any], incoming: Mapping[str, Any]) -> None:
    for field in ("apollo_id", "linkedin", "email", "x", "tg", "ig", "last_name", "first_name"):
        if not existing.get(field) and incoming.get(field):
            existing[field] = incoming[field]
    if len(str(incoming.get("name") or "")) > len(str(existing.get("name") or "")):
        existing["name"] = incoming["name"]
    if existing.get("role_class") == "other" and incoming.get("role_class") != "other":
        existing["role_class"] = incoming["role_class"]
        existing["role"] = incoming["role"]


def _add_candidate(pool: list[dict[str, Any]], idx_map: dict[str, int], cand: dict[str, Any] | None) -> None:
    if not cand:
        return
    key = _dedup_key_for_candidate(cand)
    if not key:
        return
    li_key = f"li:{unquote(cand['linkedin'].lower().rsplit('/in/', 1)[-1]).strip('/')}" if cand.get("linkedin") else ""
    em_key = f"em:{cand['email'].lower()}" if cand.get("email") else ""
    nm_key = f"nm:{re.sub(r'[^a-z0-9]+', '', cand.get('name', '').lower())}" if cand.get("name") else ""
    for k in (key, li_key, em_key, nm_key):
        if k and k in idx_map:
            target = pool[idx_map[k]]
            _merge_candidate(target, cand)
            for mk in (key, li_key, em_key, nm_key):
                if mk:
                    idx_map[mk] = idx_map[k]
            return
    # Fuzzy same-company duplicate collapse: e.g. Apollo "Gleb" (no last name/LI) vs Serper "Gleb Safronov" (same role_class).
    cand_fn = str(cand.get("first_name") or "").strip().lower()
    cand_ln = str(cand.get("last_name") or "").strip().lower()
    cand_rc = str(cand.get("role_class") or "other")
    if cand_fn and len(cand_fn) >= 3 and cand_rc != "other":
        for existing_idx, existing in enumerate(pool):
            ex_fn = str(existing.get("first_name") or "").strip().lower()
            ex_ln = str(existing.get("last_name") or "").strip().lower()
            ex_rc = str(existing.get("role_class") or "other")
            if ex_fn == cand_fn and ex_rc == cand_rc and (not ex_ln or not cand_ln or ex_ln == cand_ln):
                _merge_candidate(existing, cand)
                for mk in (key, li_key, em_key, nm_key):
                    if mk:
                        idx_map[mk] = existing_idx
                return
    pos = len(pool)
    pool.append(cand)
    for k in (key, li_key, em_key, nm_key):
        if k:
            idx_map[k] = pos


def _seed_from_site_contacts(
    site_contacts: Mapping[str, Any] | None,
    pool: list[dict[str, Any]],
    idx_map: dict[str, int],
) -> None:
    if not isinstance(site_contacts, Mapping):
        return
    # Explicitly NEVER import site_contacts["whatsapp"] or site_contacts["phone"] (footer support buttons!)
    if site_contacts.get("founder_name") or site_contacts.get("founder_linkedin"):
        cand = _normalize_person_candidate(
            {
                "name": site_contacts.get("founder_name") or "",
                "role": site_contacts.get("role") or "Founder",
                "linkedin_url": site_contacts.get("founder_linkedin") or "",
                "email": site_contacts.get("work_email") or "",
                "founder_x": site_contacts.get("founder_x") or "",
                "tg": site_contacts.get("username") or site_contacts.get("tg") or "",
                "ig": site_contacts.get("ig") or site_contacts.get("instagram_url") or "",
            },
            source="site_contacts",
        )
        _add_candidate(pool, idx_map, cand)
    for key in ("team", "decision_makers"):
        team = site_contacts.get(key)
        if isinstance(team, list):
            for member in team:
                if isinstance(member, Mapping):
                    _add_candidate(pool, idx_map, _normalize_person_candidate(member, source="site_contacts"))


def _parse_serper_xray_result(item: Mapping[str, Any]) -> dict[str, Any] | None:
    li = linkedin_in_url(item.get("link") or item.get("url") or "")
    if not li:
        return None
    title_raw = str(item.get("title") or "").replace("| LinkedIn", "").strip()
    snippet = str(item.get("snippet") or "").strip()
    parts = [p.strip() for p in re.split(r"\s+[\-–—|]\s+", title_raw) if p.strip()]
    name = parts[0] if parts else ""
    role = " - ".join(parts[1:]) if len(parts) > 1 else ""
    if classify_dm_role(role) == "other" and classify_dm_role(snippet) != "other":
        m = re.search(
            r"(co[\s\-]?founder|founder|ceo|owner|president|cmo|head\s+of\s+growth|"
            r"vp\s+(?:of\s+)?marketing|head\s+of\s+ua|growth\s+lead|creative\s+strategist|"
            r"performance\s+marketing|marketing\s+director)",
            snippet,
            re.I,
        )
        if m:
            role = m.group(1)
    if not name or not role:
        return None
    return _normalize_person_candidate({"name": name, "role": role, "linkedin_url": li}, source="serper_xray")


def _is_reachable_dm(c: Mapping[str, Any]) -> bool:
    return bool(c.get("linkedin")) or bool(c.get("email")) or (
        bool(c.get("first_name")) and bool(c.get("last_name"))
    )


def _short_company_anchor(company: str, domain: str) -> str:
    clean = " ".join(str(company or "").split()).strip()
    clean_dom = _clean_domain(domain)
    dom_stem = re.sub(r"[^a-z0-9]+", "", clean_dom.split(".", 1)[0].lower()) if clean_dom else ""
    parts = [p.strip() for p in re.split(r"\s*(?::|\s[-–—|]\s)\s*", clean) if p.strip()]
    if dom_stem and len(dom_stem) >= 4:
        for seg in parts:
            seg_alnum = re.sub(r"[^a-z0-9]+", "", seg.lower())
            if dom_stem in seg_alnum:
                return seg
    if parts:
        return parts[0]
    return clean or clean_dom


def _extract_company_linkedin_from_serper(
    payload: Mapping[str, Any] | None,
    anchor_company: str,
    domain: str,
) -> str:
    if not isinstance(payload, Mapping):
        return ""
    organic = payload.get("organic") or []
    if not isinstance(organic, list):
        return ""
    clean_dom = _clean_domain(domain)
    dom_stem = re.sub(r"[^a-z0-9]+", "", clean_dom.split(".", 1)[0].lower()) if clean_dom else ""
    co_tok = re.sub(r"[^a-z0-9]+", " ", anchor_company.lower()).strip()
    for hit in organic:
        if not isinstance(hit, Mapping):
            continue
        link = str(hit.get("link") or "").strip()
        m = _COMPANY_LI_URL_RE.search(link)
        if not m:
            continue
        slug = m.group(1).strip("/").lower()
        slug_alnum = re.sub(r"[^a-z0-9]+", "", slug)
        blob = f"{hit.get('title') or ''} {hit.get('snippet') or ''}".lower()
        blob_alnum = re.sub(r"[^a-z0-9]+", "", blob)
        if (clean_dom and clean_dom in blob) or (
            dom_stem and len(dom_stem) >= 3 and (dom_stem in slug_alnum or dom_stem in blob_alnum)
        ) or (co_tok and len(co_tok) >= 4 and co_tok in blob):
            return f"https://www.linkedin.com/company/{m.group(1).strip('/')}"
    return ""


def _role_matches_company_strict(role: str, snippet: str, anchor_company: str, domain: str) -> bool:
    """Reject lookalike companies like `Sleep Cycle Center` or `Sweat Pants Agency`."""
    clean_dom = _clean_domain(domain)
    dom_stem = clean_dom.split(".", 1)[0].lower() if clean_dom else ""
    co_tok = re.sub(r"[^a-z0-9]+", " ", anchor_company.lower()).strip()
    role_snip_low = f"{role or ''} {snippet or ''}".lower()
    if clean_dom and clean_dom in role_snip_low:
        return True
    role_match = bool(
        (dom_stem and len(dom_stem) >= 3 and dom_stem in role_snip_low)
        or (co_tok and len(co_tok) >= 3 and co_tok in role_snip_low)
    )
    if not role_match:
        return False
    # Check org tail after `at`/`@`/`of` (or full role string) for lookalike brand collisions.
    anchor_low = anchor_company.lower()
    m_org = re.search(r"(?:\bat\b|@|\bof\b|,)\s*([^|;\n]{2,80})", str(role or ""), re.I)
    org_text = (m_org.group(1) if m_org else str(role or "")).strip()
    noise_match = _LOOKALIKE_ORG_NOISE_RE.search(org_text)
    if noise_match and noise_match.group(0).lower() not in anchor_low:
        return False
    # For short single-word brands (<=6 chars, e.g. `her`, `sweat`, `jope`), require full domain
    # or exact word match in role/snippet not paired with a different domain/brand.
    if co_tok and " " not in co_tok and len(co_tok) <= 6:
        if dom_stem and len(dom_stem) >= 4 and dom_stem in role_snip_low:
            return bool(re.search(rf"\b{re.escape(dom_stem)}\b", role_snip_low))
        return bool(re.search(rf"\b{re.escape(co_tok)}\b", role_snip_low))
    return True


def _select_role_diverse_dms(
    pool: list[dict[str, Any]],
    *,
    max_dms: int,
    headcount: int | None,
) -> list[dict[str, Any]]:
    def _quality(c: Mapping[str, Any]) -> tuple[int, int, int, int, int]:
        return (
            1 if _is_reachable_dm(c) else 0,
            1 if c.get("linkedin") else 0,
            1 if c.get("email") else 0,
            1 if c.get("last_name") else 0,
            1 if c.get("x") or c.get("tg") else 0,
        )

    buyers = sorted([c for c in pool if c.get("role_class") == "economic_buyer"], key=_quality, reverse=True)
    champs = sorted([c for c in pool if c.get("role_class") == "operational_champion"], key=_quality, reverse=True)
    r_buyers = [c for c in buyers if _is_reachable_dm(c)]
    r_champs = [c for c in champs if _is_reachable_dm(c)]

    selected: list[dict[str, Any]] = []
    used_keys: set[str] = set()

    def _pick(c: dict[str, Any]) -> None:
        dk = _dedup_key_for_candidate(c)
        if dk and dk not in used_keys and len(selected) < max_dms:
            used_keys.add(dk)
            selected.append(c)

    if r_buyers:
        _pick(r_buyers[0])
    elif buyers:
        _pick(buyers[0])

    # Role-diverse pair: prefer reachable champion; don't let a stub displace a reachable buyer.
    if r_champs:
        _pick(r_champs[0])
    elif len(r_buyers) > 1:
        _pick(r_buyers[1])
    elif champs:
        _pick(champs[0])
    elif len(buyers) > 1 and (headcount is None or headcount < 15 or not champs):
        _pick(buyers[1])

    # Fill remaining slots preferring reachable candidates before falling back to stubs.
    reachable_rest = (r_champs[1:] + r_buyers[1:]) if r_buyers else r_champs
    stub_rest = [c for c in (champs + buyers) if not _is_reachable_dm(c)]
    for c in reachable_rest + stub_rest:
        if len(selected) >= max_dms:
            break
        _pick(c)
    return selected


def _normalize_mv_result(payload: Mapping[str, Any] | None) -> str:
    if not isinstance(payload, Mapping):
        return ""
    for box in (payload, payload.get("output") if isinstance(payload.get("output"), Mapping) else {}):
        raw = str(box.get("result") or box.get("verdict") or box.get("status") or "").strip().lower()
        if raw:
            return raw
    return ""


def verify_email_cascade(
    email: str,
    *,
    treg_fn: Callable[..., Any] | None = None,
    remaining_budget: float = 0.05,
) -> tuple[str, float]:
    """Verify email via MillionVerifier (or treg fallback) + BounceBan ONLY on catch_all/unknown."""
    clean = str(email or "").strip().lower()
    if not clean or _is_disposable_or_bogus_email(clean):
        return "invalid", 0.0

    spent = 0.0
    verdict = ""
    if remaining_budget >= EST_COST_MILLIONVERIFIER - 1e-9:
        st, payload, cost = _invoke_treg(
            treg_fn,
            "millionverifier.people.email.verify",
            method="GET",
            query={"email": clean, "timeout": "10"},
            est_cost_usd=EST_COST_MILLIONVERIFIER,
        )
        spent += cost
        if st is not None and st < 400:
            verdict = _normalize_mv_result(payload)

    if not verdict and (remaining_budget - spent) >= EST_COST_TREG_EMAIL_VERIFY - 1e-9:
        st2, payload2, cost2 = _invoke_treg(
            treg_fn,
            "treg.people.email.verify",
            method="POST",
            data={"email": clean},
            est_cost_usd=EST_COST_TREG_EMAIL_VERIFY,
        )
        spent += cost2
        if st2 is not None and st2 < 400:
            verdict = _normalize_mv_result(payload2)

    if verdict in {"ok", "valid", "deliverable", "safe"}:
        return "valid", round(spent, 6)
    if verdict in {"invalid", "undeliverable", "disposable", "bad"}:
        return "invalid", round(spent, 6)
    if verdict not in {"catch_all", "catchall", "accept_all", "unknown", "unverified", "risky"}:
        return "unknown", round(spent, 6)

    # Resolve catch-all / risky / unknown via non-BYOK Filtrat ($0.0009) first!
    if (remaining_budget - spent) >= EST_COST_FILTRAT_CATCHALL - 1e-9:
        st_f, payload_f, cost_f = _invoke_treg(
            treg_fn,
            "filtrat.people.email.verify.resolve_catchall",
            method="POST",
            data={"email": clean, "resolve_catchall": True},
            est_cost_usd=EST_COST_FILTRAT_CATCHALL,
        )
        spent += cost_f
        if st_f is not None and st_f < 400 and isinstance(payload_f, Mapping):
            f_status = str(payload_f.get("status") or payload_f.get("result") or "").strip().lower()
            ca_resolved = bool(payload_f.get("catchall_resolved"))
            if f_status in {"verified", "valid", "deliverable", "ok"}:
                return ("catchall_verified" if ca_resolved or verdict in {"catch_all", "catchall", "accept_all", "risky"} else "valid"), round(spent, 6)
            if f_status in {"invalid", "undeliverable", "bounce", "bounced", "disposable"}:
                return "invalid", round(spent, 6)

    if verdict == "risky":
        return "risky", round(spent, 6)

    # Call BounceBan ONLY as fallback on remaining catch_all / unknown!
    if (remaining_budget - spent) >= EST_COST_BOUNCEBAN - 1e-9:
        st_bb, payload_bb, cost_bb = _invoke_treg(
            treg_fn,
            "bounceban.people.email.verify.waterfall",
            method="GET",
            query={"email": clean, "timeout": "80"},
            est_cost_usd=EST_COST_BOUNCEBAN,
        )
        spent += cost_bb
        if st_bb is not None and st_bb < 400 and isinstance(payload_bb, Mapping):
            bb_res = str(payload_bb.get("result") or "").strip().lower()
            try:
                score = float(payload_bb.get("score")) if payload_bb.get("score") is not None else -1.0
            except (TypeError, ValueError):
                score = -1.0
            if bb_res == "deliverable" or (score >= 80 and bb_res not in {"undeliverable", "invalid"}):
                return "catchall_verified_bb", round(spent, 6)
            if bb_res in {"undeliverable", "invalid"}:
                return "invalid", round(spent, 6)
            if bb_res == "risky":
                return "risky", round(spent, 6)

    if verdict in {"catch_all", "catchall", "accept_all"}:
        return "risky", round(spent, 6)
    return "unknown", round(spent, 6)


def _extract_phone_from_payload(payload: Mapping[str, Any] | None) -> str:
    if not isinstance(payload, Mapping):
        return ""
    containers: list[Mapping[str, Any]] = []
    out = payload.get("output")
    if isinstance(out, Mapping):
        containers.append(out)
    containers.append(payload)
    for box in containers:
        for key in ("phone", "mobile", "phone_number", "mobile_phone", "direct_phone"):
            val = box.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        phones = box.get("phones")
        if isinstance(phones, list):
            for entry in phones:
                if isinstance(entry, str) and entry.strip():
                    return entry.strip()
                if isinstance(entry, Mapping):
                    for pk in ("number", "phone", "e164", "sanitized_number"):
                        pval = str(entry.get(pk) or "").strip()
                        if pval:
                            return pval
    return ""


def _social_hit_matches_dm(handle_or_url: str, title: str, dm_name: str) -> bool:
    """Reject unrelated X/IG handles or brand pages whose handle/title lack the DM's name."""
    import unicodedata

    def _tokens(txt: str) -> list[str]:
        folded = unicodedata.normalize("NFKD", str(txt or "")).encode("ascii", "ignore").decode("ascii").lower()
        return [t for t in re.split(r"[^a-z0-9]+", folded) if len(t) >= 3]

    dm_tokens = _tokens(dm_name)
    if not dm_tokens:
        return False
    handle = str(handle_or_url or "").rstrip("/").rsplit("/", 1)[-1].lstrip("@")
    handle_alnum = re.sub(r"[^a-z0-9]+", "", handle.lower())
    title_tokens = set(_tokens(title))
    return any(tok in handle_alnum or tok in title_tokens for tok in dm_tokens)


def _discover_founder_ig_x(
    dm: Mapping[str, Any],
    company: str,
    domain: str,
    *,
    treg_fn: Callable[..., Any] | None = None,
    remaining_budget: float = 0.01,
) -> tuple[str, str, float]:
    """Find personal X / Instagram handles for a DM via 1 cheap Serper query ($0.001)."""
    if (dm.get("x") and dm.get("ig")) or remaining_budget < EST_COST_SERPER_SEARCH - 1e-9:
        return str(dm.get("x") or ""), str(dm.get("ig") or ""), 0.0
    name = " ".join(str(dm.get("name") or "").split()).strip()
    if not name or not (dm.get("last_name") or " " in name) or not (company or domain):
        return str(dm.get("x") or ""), str(dm.get("ig") or ""), 0.0
    anchor = _short_company_anchor(company, domain)
    q = f'"{name}" "{anchor}" (site:x.com OR site:twitter.com OR site:instagram.com)'
    st, payload, cost = _invoke_treg(
        treg_fn,
        "serper.web.search",
        method="POST",
        data={"q": q, "gl": "us", "hl": "en"},
        est_cost_usd=EST_COST_SERPER_SEARCH,
    )
    found_x = str(dm.get("x") or "")
    found_ig = str(dm.get("ig") or "")
    if st is not None and st < 400 and isinstance(payload, Mapping):
        organic = payload.get("organic") or []
        if isinstance(organic, list):
            for hit in organic:
                if not isinstance(hit, Mapping):
                    continue
                link = str(hit.get("link") or "").strip()
                title = str(hit.get("title") or "").strip()
                if not link:
                    continue
                if not found_x and ("x.com/" in link.lower() or "twitter.com/" in link.lower()):
                    cand_x = x_profile_url({"x_url": link})
                    if cand_x and "/status/" not in link.lower() and _social_hit_matches_dm(cand_x, title, name):
                        found_x = cand_x
                if not found_ig and "instagram.com/" in link.lower():
                    low_l = link.lower()
                    if any(seg in low_l for seg in ("/p/", "/reel/", "/reels/", "/explore/", "/stories/")):
                        continue
                    cand_ig = _clean_ig_url(link)
                    if cand_ig and _social_hit_matches_dm(cand_ig, title, name):
                        found_ig = cand_ig
    return found_x, found_ig, round(cost, 6)


def verify_lpr_phone_and_wa(
    linkedin_url: str,
    *,
    role_class: str,
    treg_fn: Callable[..., Any] | None = None,
    wa_probe_fn: Callable[[str], Any] | None = None,
    remaining_budget: float = 0.02,
    full_name: str = "",
    first_name: str = "",
    last_name: str = "",
    domain: str = "",
    email: str = "",
    route_max_cost: float = TREG_PHONE_ROUTE_MAX_COST,
    verify_owner_trestle: bool = False,
) -> tuple[str, str, dict[str, Any], float]:
    """5-step anti-garbage personal phone & WhatsApp verification for qualified LPRs only.

    Phone discovery uses the routed `treg.people.phone.find` (26 providers, capped via
    `X-Treg-Route-Max-Cost: 0.015`) with fallback to `blitzapi.people.phone.find`.
    US `MOBILE_OR_LANDLINE` numbers run `hlrlookup.people.phone.network` ($0.0033 MNP)
    to resolve live current carrier when ambiguous or ported.
    Returns `(usable_phone_e164, whatsapp_url, whatsapp_verif, cost_usd)`.
    """
    empty_verif: dict[str, Any] = {
        "phone_e164": "",
        "carrier_type": "",
        "carrier_name": "",
        "current_carrier_name": "",
        "is_ported": None,
        "hlr_mnp_checked": False,
        "is_mobile": False,
        "is_support_rejected": False,
        "wa_check_status": "not_checked",
        "wa_usable": False,
        "is_on_whatsapp": None,
    }
    has_identity = bool(linkedin_url or email or (domain and first_name and last_name))
    # Step 1: ONLY for qualified LPRs (Founder/CMO/Growth) with clean identity fields
    if role_class not in {"economic_buyer", "operational_champion"} or not has_identity:
        if not has_identity:
            empty_verif["wa_check_status"] = "skipped_no_identity"
        return "", "", empty_verif, 0.0
    if remaining_budget < EST_COST_BLITZ_PHONE - 1e-9:
        empty_verif["wa_check_status"] = "skipped_budget"
        return "", "", empty_verif, 0.0

    # Build strict non-empty identity dict (avoid 422 invalid_identity on treg router).
    id_body: dict[str, str] = {}
    if linkedin_url:
        id_body["linkedin_url"] = linkedin_url
    if domain:
        id_body["domain"] = domain
    if first_name:
        id_body["first_name"] = first_name
    if last_name:
        id_body["last_name"] = last_name
    if full_name:
        id_body["full_name"] = full_name
    if email:
        id_body["email"] = email

    eff_cap = min(float(route_max_cost), max(EST_COST_TREG_PHONE_FIND, remaining_budget))
    st, payload, cost = _invoke_treg(
        treg_fn,
        "treg.people.phone.find",
        method="POST",
        data=id_body,
        headers={"X-Treg-Route-Max-Cost": f"{eff_cap:.4f}"},
        est_cost_usd=EST_COST_TREG_PHONE_FIND,
    )
    raw_phone = _extract_phone_from_payload(payload) if (st is not None and st < 400) else ""
    total_spent = cost

    # Backwards-compatible fallback to direct blitzapi if router returned 404/unsupported
    if not raw_phone and linkedin_url and (st is None or st in {404, 405, 501}) and (remaining_budget - total_spent) >= EST_COST_BLITZ_PHONE - 1e-9:
        st_bz, bz_payload, bz_cost = _invoke_treg(
            treg_fn,
            "blitzapi.people.phone.find",
            method="POST",
            data={"person_linkedin_url": linkedin_url},
            est_cost_usd=EST_COST_BLITZ_PHONE,
        )
        total_spent += bz_cost
        if st_bz is not None and st_bz < 400 and isinstance(bz_payload, Mapping) and bz_payload.get("found"):
            raw_phone = _extract_phone_from_payload(bz_payload)

    if not raw_phone:
        empty_verif["wa_check_status"] = "not_found"
        return "", "", empty_verif, round(total_spent, 6)

    phone_e164 = normalize_e164(raw_phone)
    if not phone_e164:
        empty_verif["wa_check_status"] = "rejected_invalid"
        return "", "", empty_verif, round(total_spent, 6)

    # Step 2: Reject toll-free / support-pattern numbers immediately
    if is_toll_free_or_support_phone(phone_e164):
        return (
            "",
            "",
            {
                "phone_e164": phone_e164,
                "carrier_type": "TOLL_FREE_OR_SUPPORT",
                "carrier_name": "",
                "current_carrier_name": "",
                "is_ported": None,
                "hlr_mnp_checked": False,
                "is_mobile": False,
                "is_support_rejected": True,
                "wa_check_status": "rejected_toll_free",
                "wa_usable": False,
                "is_on_whatsapp": False,
            },
            round(total_spent, 6),
        )

    # Step 3a: FREE HLR validation
    digits = re.sub(r"\D", "", phone_e164)
    st_hlr, hlr_payload, hlr_cost = _invoke_treg(
        treg_fn,
        "hlrlookup.people.phone.validate",
        method="POST",
        data={"telephone_number": digits},
        est_cost_usd=EST_COST_HLR_VALIDATE,
    )
    total_cost = round(total_spent + hlr_cost, 6)
    carrier_type = ""
    carrier_name = ""
    current_carrier_name = ""
    is_ported: bool | None = None
    hlr_mnp_checked = False
    hlr_error = ""
    if st_hlr is not None and st_hlr < 400 and isinstance(hlr_payload, Mapping):
        results = hlr_payload.get("results")
        if isinstance(results, list) and results and isinstance(results[0], Mapping):
            r0 = results[0]
            hlr_error = str(r0.get("error") or "").strip().upper()
            carrier_type = str(r0.get("telephone_number_type") or "").strip().upper()
            net = r0.get("original_network_details")
            if isinstance(net, Mapping):
                carrier_name = str(net.get("name") or "").strip()

    # Step 3b: Owner + live line-type verification via TrestleIQ ($0.03) for +1 numbers when enabled
    eff_carrier = carrier_name
    trestle_checked = False
    trestle_name_match: bool | None = None
    trestle_line_type = ""
    trestle_activity_score: float | None = None
    trestle_grade = ""
    has_full_person_name = bool(full_name and (" " in full_name.strip() or (first_name and last_name)))
    use_trestle = bool(
        verify_owner_trestle
        and digits.startswith("1")
        and has_full_person_name
        and (remaining_budget - total_cost) >= EST_COST_TRESTLE_CONTACT_VERIFY - 1e-9
    )
    if use_trestle:
        st_tr, tr_payload, tr_cost = _invoke_treg(
            treg_fn,
            "trestleiq.people.contact.verify",
            method="GET",
            query={"name": full_name.strip(), "phone": phone_e164},
            est_cost_usd=EST_COST_TRESTLE_CONTACT_VERIFY,
        )
        total_cost = round(total_cost + tr_cost, 6)
        if st_tr is not None and st_tr < 400 and isinstance(tr_payload, Mapping):
            pinfo = tr_payload.get("phone")
            if isinstance(pinfo, Mapping):
                trestle_checked = True
                t_valid = pinfo.get("is_valid")
                t_match = pinfo.get("name_match")
                trestle_name_match = t_match if isinstance(t_match, bool) else None
                trestle_line_type = str(pinfo.get("line_type") or "").strip()
                raw_score = pinfo.get("activity_score")
                if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
                    trestle_activity_score = float(raw_score)
                trestle_grade = str(pinfo.get("contact_grade") or "").strip()

                trestle_rej = ""
                if t_valid is False:
                    trestle_rej = "rejected_trestle_invalid"
                elif t_match is not True:
                    trestle_rej = "rejected_trestle_owner_mismatch"
                elif trestle_line_type.lower() != "mobile":
                    trestle_rej = "rejected_trestle_non_mobile"
                elif trestle_activity_score is not None and trestle_activity_score < 60:
                    trestle_rej = "rejected_trestle_low_activity"
                if trestle_rej:
                    return (
                        "",
                        "",
                        {
                            "phone_e164": phone_e164,
                            "carrier_type": trestle_line_type.upper() or carrier_type or "UNKNOWN",
                            "carrier_name": carrier_name,
                            "current_carrier_name": current_carrier_name or carrier_name,
                            "is_ported": is_ported,
                            "hlr_mnp_checked": hlr_mnp_checked,
                            "trestle_checked": True,
                            "trestle_name_match": trestle_name_match,
                            "trestle_line_type": trestle_line_type,
                            "trestle_activity_score": trestle_activity_score,
                            "trestle_grade": trestle_grade,
                            "is_mobile": False,
                            "is_support_rejected": False,
                            "wa_check_status": trestle_rej,
                            "wa_usable": False,
                            "is_on_whatsapp": None,
                        },
                        total_cost,
                    )
                carrier_type = "MOBILE_TRESTLE_VERIFIED"

    # Step 3c: Live MNP lookup (`hlrlookup.people.phone.network`, $0.0033) if Trestle did not already resolve +1
    need_mnp = (
        not trestle_checked
        and hlr_error in {"", "NONE"}
        and carrier_type == "MOBILE_OR_LANDLINE"
        and (digits.startswith("1") or not carrier_name)
    )
    if need_mnp and (remaining_budget - total_cost) >= EST_COST_HLR_NETWORK - 1e-9:
        st_mnp, mnp_payload, mnp_cost = _invoke_treg(
            treg_fn,
            "hlrlookup.people.phone.network",
            method="POST",
            data={
                "telephone_number": digits,
                "save_to_cache": "PRIVATE",
                "cache_days_global": 0,
                "cache_days_private": 0,
            },
            est_cost_usd=EST_COST_HLR_NETWORK,
        )
        total_cost = round(total_cost + mnp_cost, 6)
        if st_mnp is not None and st_mnp < 400 and isinstance(mnp_payload, Mapping):
            mnp_results = mnp_payload.get("results")
            if isinstance(mnp_results, list) and mnp_results and isinstance(mnp_results[0], Mapping):
                m0 = mnp_results[0]
                mnp_err = str(m0.get("error") or "").strip().upper()
                if mnp_err in {"", "NONE"}:
                    hlr_mnp_checked = True
                    ported_raw = m0.get("is_ported")
                    if isinstance(ported_raw, bool):
                        is_ported = ported_raw
                    elif isinstance(ported_raw, str) and ported_raw.strip().upper() in {"YES", "TRUE", "1"}:
                        is_ported = True
                    elif isinstance(ported_raw, str) and ported_raw.strip().upper() in {"NO", "FALSE", "0"}:
                        is_ported = False
                    curr_net = m0.get("current_network_details")
                    if isinstance(curr_net, Mapping) and curr_net.get("name"):
                        current_carrier_name = str(curr_net["name"]).strip()
                        eff_carrier = current_carrier_name
                    elif not carrier_name:
                        orig_net = m0.get("original_network_details")
                        if isinstance(orig_net, Mapping) and orig_net.get("name"):
                            carrier_name = str(orig_net["name"]).strip()
                            eff_carrier = carrier_name

    wireless_match = bool(
        eff_carrier
        and _WIRELESS_CARRIER_RE.search(eff_carrier)
        and not _VOIP_OR_WIRELINE_CARRIER_RE.search(eff_carrier)
    )
    if trestle_checked and carrier_type == "MOBILE_TRESTLE_VERIFIED":
        is_mobile = True
    else:
        is_mobile = hlr_error in {"", "NONE"} and (
            carrier_type == "MOBILE"
            or (carrier_type == "MOBILE_OR_LANDLINE" and wireless_match)
        )
        if is_mobile and carrier_type == "MOBILE_OR_LANDLINE":
            carrier_type = "MOBILE_WIRELESS"
    if not is_mobile:
        rej_tag = carrier_type.lower() if carrier_type else "invalid"
        return (
            "",
            "",
            {
                "phone_e164": phone_e164,
                "carrier_type": carrier_type or "UNKNOWN",
                "carrier_name": carrier_name,
                "current_carrier_name": current_carrier_name,
                "is_ported": is_ported,
                "hlr_mnp_checked": hlr_mnp_checked,
                "trestle_checked": trestle_checked,
                "trestle_name_match": trestle_name_match,
                "trestle_line_type": trestle_line_type,
                "trestle_activity_score": trestle_activity_score,
                "trestle_grade": trestle_grade,
                "is_mobile": False,
                "is_support_rejected": False,
                "wa_check_status": f"rejected_{rej_tag}",
                "wa_usable": False,
                "is_on_whatsapp": None if not carrier_type else False,
            },
            total_cost,
        )

    # Step 4: Live WhatsApp probe ONLY when injected; NEVER fake is_on_whatsapp=True!
    wa_check_status = "requires_vps_whatsmeow"
    is_on_wa: bool | None = None
    wa_usable = False
    if wa_probe_fn is not None:
        try:
            probe_res = wa_probe_fn(phone_e164)
        except Exception:
            probe_res = None
        if isinstance(probe_res, bool):
            is_on_wa = probe_res
            wa_check_status = "verified_on_whatsapp" if probe_res else "not_on_whatsapp"
            wa_usable = probe_res
        elif isinstance(probe_res, Mapping):
            if probe_res.get("is_on_whatsapp") is True or probe_res.get("exists") is True:
                is_on_wa = True
                wa_check_status = str(probe_res.get("status") or "verified_on_whatsapp")
                wa_usable = True
            elif probe_res.get("is_on_whatsapp") is False or probe_res.get("exists") is False:
                is_on_wa = False
                wa_check_status = str(probe_res.get("status") or "not_on_whatsapp")
                wa_usable = False
            else:
                wa_check_status = str(probe_res.get("status") or "pending_wa_probe")
                wa_usable = False
        else:
            wa_check_status = "pending_wa_probe"

    wa_url = f"https://wa.me/{digits}" if is_on_wa is not False else ""
    verif = {
        "phone_e164": phone_e164,
        "carrier_type": carrier_type,
        "carrier_name": carrier_name,
        "current_carrier_name": current_carrier_name or carrier_name,
        "is_ported": is_ported,
        "hlr_mnp_checked": hlr_mnp_checked,
        "trestle_checked": trestle_checked,
        "trestle_name_match": trestle_name_match,
        "trestle_line_type": trestle_line_type,
        "trestle_activity_score": trestle_activity_score,
        "trestle_grade": trestle_grade,
        "is_mobile": True,
        "is_support_rejected": False,
        "wa_check_status": wa_check_status,
        "wa_usable": wa_usable,
        "is_on_whatsapp": is_on_wa,
    }
    return phone_e164, wa_url, verif, total_cost


def find_company_decision_makers(
    company: str,
    domain: str = "",
    *,
    min_dms: int = 2,
    max_dms: int = 3,
    include_phones: bool = True,
    verify_emails: bool | None = None,
    phone_first: bool = True,
    allow_apollo_bulk_enrich: bool = False,
    discover_socials: bool = True,
    tg_probe_fn: Callable[[list[str]], dict[str, Any]] | None = None,
    budget_cap_usd: float = 0.15,
    treg_fn: Callable[..., Any] | None = None,
    wa_probe_fn: Callable[[str], Any] | None = None,
    site_contacts: Mapping[str, Any] | None = None,
    company_linkedin_url: str = "",
    headcount: int | None = None,
    phone_route_max_cost: float = TREG_PHONE_ROUTE_MAX_COST,
    verify_owner_trestle: bool = False,
) -> list[dict[str, Any]]:
    """Discover and verify a role-diverse set of 2-3 decision-makers for a company.

    In `phone_first=True` (default): skips paid email enrichment/verification and
    expensive `apollo.people.bulk_enrich`, spending budget on personal mobile
    discovery (`treg.people.phone.find` capped at $0.015) + HLR MNP + founder
    IG/X handles + optional isolated Telegram reverse-phone probe.
    """
    eff_verify_emails = (not phone_first) if verify_emails is None else bool(verify_emails)
    clean_company = " ".join(str(company or "").split()).strip()
    clean_dom = _clean_domain(domain)
    target_min = max(1, int(min_dms))
    target_max = max(target_min, int(max_dms))
    cap = max(0.0, float(budget_cap_usd))
    spent = 0.0

    pool: list[dict[str, Any]] = []
    idx_map: dict[str, int] = {}
    _seed_from_site_contacts(site_contacts, pool, idx_map)
    comp_li = str(company_linkedin_url or (site_contacts or {}).get("company_linkedin_url") or "").strip()
    est_headcount = headcount

    # Step 1: Apollo free people search ($0)
    if clean_dom:
        st_ap, ap_payload, ap_cost = _invoke_treg(
            treg_fn,
            "apollo.people.search",
            method="POST",
            data={
                "q_organization_domains_list": [clean_dom],
                "person_titles": [
                    "Founder", "Co-Founder", "CEO", "Owner", "President",
                    "CMO", "Head of Growth", "VP Marketing", "Head of UA",
                    "Growth Lead", "Creative Strategist", "Performance Marketing",
                    "Marketing Director",
                ],
                "per_page": 10,
            },
            est_cost_usd=EST_COST_APOLLO_SEARCH,
        )
        spent += ap_cost
        if st_ap is not None and st_ap < 400 and isinstance(ap_payload, Mapping):
            people = ap_payload.get("people") or (
                ap_payload.get("output", {}).get("people") if isinstance(ap_payload.get("output"), Mapping) else []
            )
            if isinstance(people, list):
                for p in people:
                    if not isinstance(p, Mapping):
                        continue
                    org = p.get("organization")
                    if est_headcount is None and isinstance(org, Mapping) and org.get("estimated_num_employees"):
                        try:
                            est_headcount = int(org["estimated_num_employees"])
                        except (TypeError, ValueError):
                            pass
                    if not comp_li and isinstance(org, Mapping) and org.get("linkedin_url"):
                        comp_li = str(org["linkedin_url"]).strip()
                    _add_candidate(pool, idx_map, _normalize_person_candidate(p, source="apollo"))

    # Step 2a: BlitzAPI waterfall-icp ($0.001/result)
    def _has_diverse_pair() -> bool:
        reachable = [c for c in pool if _is_reachable_dm(c)]
        b = any(c.get("role_class") == "economic_buyer" for c in reachable)
        ch = any(c.get("role_class") == "operational_champion" for c in reachable)
        return len(reachable) >= target_min and (b and ch if target_min >= 2 else True)

    # Step 1.5: Official company LinkedIn page lookup ($0.001) to avoid lookalike X-ray noise
    anchor_company = _short_company_anchor(clean_company, clean_dom)
    if (
        not comp_li
        and clean_dom
        and sum(1 for c in pool if _is_reachable_dm(c)) < target_min
        and (cap - spent) >= (EST_COST_SERPER_SEARCH + EST_COST_BLITZ_SEARCH) - 1e-9
    ):
        st_co, co_payload, co_cost = _invoke_treg(
            treg_fn,
            "serper.web.search",
            method="POST",
            data={"q": f'site:linkedin.com/company "{clean_dom}"', "gl": "us", "hl": "en"},
            est_cost_usd=EST_COST_SERPER_SEARCH,
        )
        spent += co_cost
        if st_co is not None and st_co < 400 and isinstance(co_payload, Mapping):
            comp_li = _extract_company_linkedin_from_serper(co_payload, anchor_company, clean_dom)

    if comp_li and not _has_diverse_pair() and (cap - spent) >= EST_COST_BLITZ_SEARCH - 1e-9:
        st_bz, bz_payload, bz_cost = _invoke_treg(
            treg_fn,
            "blitzapi.people.waterfall-icp",
            method="POST",
            data={
                "company_linkedin_url": comp_li,
                "cascade": [
                    {"include_title": ["Founder", "Co-Founder", "CEO", "Owner", "President"]},
                    {
                        "include_title": [
                            "CMO", "Head of Growth", "VP Marketing", "Head of UA",
                            "Growth Lead", "Creative Strategist", "Performance Marketing",
                            "Marketing Director",
                        ]
                    },
                ],
                "max_results": max(target_max + 2, 5),
            },
            est_cost_usd=EST_COST_BLITZ_SEARCH,
        )
        spent += bz_cost
        if st_bz is not None and st_bz < 400 and isinstance(bz_payload, Mapping):
            rows = bz_payload.get("results") or []
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, Mapping):
                        _add_candidate(pool, idx_map, _normalize_person_candidate(row, source="blitzapi"))

    # Step 2b: BlitzAPI employee-finder ($0.001/result)
    if comp_li and sum(1 for c in pool if _is_reachable_dm(c)) < target_min and (cap - spent) >= EST_COST_BLITZ_SEARCH - 1e-9:
        st_ef, ef_payload, ef_cost = _invoke_treg(
            treg_fn,
            "blitzapi.people.employee-finder",
            method="POST",
            data={"company_linkedin_url": comp_li, "max_results": 10, "page": 1},
            est_cost_usd=EST_COST_BLITZ_SEARCH,
        )
        spent += ef_cost
        if st_ef is not None and st_ef < 400 and isinstance(ef_payload, Mapping):
            rows = ef_payload.get("results") or []
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, Mapping):
                        _add_candidate(pool, idx_map, _normalize_person_candidate(row, source="blitzapi"))

    # Step 3: Strict Serper LinkedIn X-Ray fallback if < min_dms reachable DMs found
    if sum(1 for c in pool if _is_reachable_dm(c)) < target_min and (clean_company or clean_dom) and (cap - spent) >= EST_COST_SERPER_SEARCH - 1e-9:
        dom_stem = clean_dom.split(".", 1)[0].lower() if clean_dom else ""
        if clean_dom and (" " not in anchor_company or len(anchor_company) <= 8):
            anchor = f'("{clean_dom}" OR ("{anchor_company}" "{dom_stem}"))'
        elif anchor_company and clean_dom:
            anchor = f'("{anchor_company}" OR "{clean_dom}")'
        else:
            anchor = f'"{anchor_company or clean_dom}"'
        xray_q = (
            f'site:linkedin.com/in {anchor} '
            '(Founder OR "Co-Founder" OR CEO OR CMO OR "Head of Growth" OR "VP Marketing")'
        )
        st_sr, sr_payload, sr_cost = _invoke_treg(
            treg_fn,
            "serper.web.search",
            method="POST",
            data={"q": xray_q, "gl": "us", "hl": "en", "num": 10},
            est_cost_usd=EST_COST_SERPER_SEARCH,
        )
        spent += sr_cost
        if st_sr is not None and st_sr < 400 and isinstance(sr_payload, Mapping):
            organic = sr_payload.get("organic") or []
            if isinstance(organic, list):
                for hit in organic:
                    if not isinstance(hit, Mapping):
                        continue
                    cand = _parse_serper_xray_result(hit)
                    if not cand:
                        continue
                    if not _role_matches_company_strict(
                        str(cand.get("role") or ""),
                        str(hit.get("snippet") or ""),
                        anchor_company,
                        clean_dom,
                    ):
                        continue
                    _add_candidate(pool, idx_map, cand)

    selected = _select_role_diverse_dms(pool, max_dms=target_max, headcount=est_headcount)
    if not selected:
        return []

    # Per-DM enrichment & verification (only for selected top max_dms!)
    out_dms: list[dict[str, Any]] = []
    # Track DMs still needing email after BlitzAPI for potential batched Apollo bulk_enrich
    need_apollo_bulk: list[tuple[int, dict[str, Any]]] = []
    per_dm_costs: list[float] = [0.0] * len(selected)

    for idx, dm in enumerate(selected):
        if phone_first:
            continue
        # Email enrichment #1: BlitzAPI ($0.001/success)
        if not dm.get("email") and dm.get("linkedin") and (cap - spent) >= EST_COST_BLITZ_EMAIL - 1e-9:
            st_em, em_payload, em_cost = _invoke_treg(
                treg_fn,
                "blitzapi.people.email.find",
                method="POST",
                data={"person_linkedin_url": dm["linkedin"]},
                est_cost_usd=EST_COST_BLITZ_EMAIL,
            )
            spent += em_cost
            per_dm_costs[idx] += em_cost
            if st_em is not None and st_em < 400 and isinstance(em_payload, Mapping) and em_payload.get("found"):
                cand_em = email_of_text(em_payload.get("email") or "")
                if cand_em and _is_personal_or_exec_email(cand_em) and _email_matches_company_domain(cand_em, clean_dom):
                    dm["email"] = cand_em

        # Email enrichment #1.5: routed treg.people.email.find ($0.00099-$0.01 strict domain match!)
        if not dm.get("email") and (dm.get("linkedin") or (dm.get("first_name") and dm.get("last_name") and clean_dom)) and (cap - spent) >= EST_COST_TREG_EMAIL_FIND - 1e-9:
            tf_data: dict[str, Any] = {}
            if clean_dom:
                tf_data["domain"] = clean_dom
            if dm.get("linkedin"):
                tf_data["linkedin_url"] = dm["linkedin"]
            if dm.get("first_name"):
                tf_data["first_name"] = dm["first_name"]
            if dm.get("last_name"):
                tf_data["last_name"] = dm["last_name"]
            if dm.get("name"):
                tf_data["full_name"] = dm["name"]
            tf_max = min(0.01, max(0.001, cap - spent))
            st_tf, tf_payload, tf_cost = _invoke_treg(
                treg_fn,
                "treg.people.email.find",
                method="POST",
                data=tf_data,
                headers={
                    "X-Treg-Route-Max-Cost": f"{tf_max:.4f}",
                    "X-Treg-Route-Domain-Match": "strict",
                },
                est_cost_usd=EST_COST_TREG_EMAIL_FIND,
            )
            spent += tf_cost
            per_dm_costs[idx] += tf_cost
            if st_tf is not None and st_tf < 400 and isinstance(tf_payload, Mapping):
                tf_out = tf_payload.get("output") if isinstance(tf_payload.get("output"), Mapping) else tf_payload
                cand_em = email_of_text(tf_out.get("email") or tf_payload.get("email") or "")
                if cand_em and _is_personal_or_exec_email(cand_em) and _email_matches_company_domain(cand_em, clean_dom):
                    dm["email"] = cand_em

        # Email enrichment #2: Findymail ($0.0198/success)
        if not dm.get("email") and (cap - spent) >= EST_COST_FINDYMAIL - 1e-9:
            if dm.get("name") and clean_dom and dm.get("last_name"):
                st_fm, fm_payload, fm_cost = _invoke_treg(
                    treg_fn,
                    "findymail.search.name",
                    method="POST",
                    data={"name": dm["name"], "domain": clean_dom},
                    est_cost_usd=EST_COST_FINDYMAIL,
                )
            elif dm.get("linkedin"):
                st_fm, fm_payload, fm_cost = _invoke_treg(
                    treg_fn,
                    "findymail.search.business-profile",
                    method="POST",
                    data={"linkedin_url": dm["linkedin"]},
                    est_cost_usd=EST_COST_FINDYMAIL,
                )
            else:
                st_fm, fm_payload, fm_cost = None, None, 0.0
            spent += fm_cost
            per_dm_costs[idx] += fm_cost
            if st_fm is not None and st_fm < 400 and isinstance(fm_payload, Mapping):
                contact = fm_payload.get("contact")
                if isinstance(contact, Mapping):
                    cand_em = email_of_text(contact.get("email") or "")
                    if cand_em and _is_personal_or_exec_email(cand_em) and _email_matches_company_domain(cand_em, clean_dom):
                        dm["email"] = cand_em

        if not dm.get("email") and (dm.get("apollo_id") or dm.get("linkedin") or (dm.get("first_name") and clean_dom)):
            need_apollo_bulk.append((idx, dm))

    # Email enrichment #3: Apollo bulk_enrich fallback (disabled by default — opt-in only!)
    _apollo_reserve = 0.015
    _max_apollo_batch = min(10, len(need_apollo_bulk))
    _est_apollo_cost = EST_COST_APOLLO_BULK_ENRICH * max(1, _max_apollo_batch)
    if allow_apollo_bulk_enrich and not phone_first and need_apollo_bulk and (cap - spent - _apollo_reserve) >= _est_apollo_cost - 1e-9:
        details: list[dict[str, Any]] = []
        for _idx, dm in need_apollo_bulk[:10]:
            obj: dict[str, Any] = {}
            if dm.get("apollo_id"):
                obj["id"] = dm["apollo_id"]
            if dm.get("linkedin"):
                obj["linkedin_url"] = dm["linkedin"]
            if dm.get("first_name"):
                obj["first_name"] = dm["first_name"]
            if dm.get("last_name"):
                obj["last_name"] = dm["last_name"]
            if clean_dom:
                obj["domain"] = clean_dom
            details.append(obj)
        st_bk, bk_payload, bk_cost = _invoke_treg(
            treg_fn,
            "apollo.people.bulk_enrich",
            method="POST",
            data={"details": details},
            est_cost_usd=EST_COST_APOLLO_BULK_ENRICH,
        )
        spent += bk_cost
        split_cost = bk_cost / len(need_apollo_bulk[:10])
        for pos, (dm_idx, dm) in enumerate(need_apollo_bulk[:10]):
            per_dm_costs[dm_idx] += split_cost
            if st_bk is not None and st_bk < 400 and isinstance(bk_payload, Mapping):
                matches = bk_payload.get("matches") or []
                if pos < len(matches) and isinstance(matches[pos], Mapping):
                    m = matches[pos]
                    cand_em = email_of_text(m.get("email") or "")
                    if cand_em and _is_personal_or_exec_email(cand_em) and _email_matches_company_domain(cand_em, clean_dom):
                        dm["email"] = cand_em
                    if not dm.get("linkedin") and m.get("linkedin_url"):
                        dm["linkedin"] = linkedin_in_url(m["linkedin_url"])
                    if not dm.get("x") and m.get("twitter_url"):
                        dm["x"] = x_profile_url({"x_url": m["twitter_url"]})

    # Phone-First verification & social discovery per DM
    for idx, dm in enumerate(selected):
        email = str(dm.get("email") or "").strip().lower()
        email_verif_status = "unknown" if email else ""
        if email and eff_verify_emails:
            email_verif_status, ver_cost = verify_email_cascade(
                email,
                treg_fn=treg_fn,
                remaining_budget=max(0.0, cap - spent),
            )
            spent += ver_cost
            per_dm_costs[idx] += ver_cost

        usable_phone = ""
        wa_url = ""
        wa_verif: dict[str, Any] = {
            "phone_e164": "",
            "carrier_type": "",
            "carrier_name": "",
            "current_carrier_name": "",
            "is_ported": None,
            "hlr_mnp_checked": False,
            "is_mobile": False,
            "is_support_rejected": False,
            "wa_check_status": "skipped",
            "wa_usable": False,
            "is_on_whatsapp": None,
        }
        if include_phones:
            usable_phone, wa_url, wa_verif, ph_cost = verify_lpr_phone_and_wa(
                str(dm.get("linkedin") or ""),
                role_class=str(dm.get("role_class") or "other"),
                treg_fn=treg_fn,
                wa_probe_fn=wa_probe_fn,
                remaining_budget=max(0.0, cap - spent),
                full_name=str(dm.get("name") or ""),
                first_name=str(dm.get("first_name") or ""),
                last_name=str(dm.get("last_name") or ""),
                domain=clean_dom,
                email=email,
                route_max_cost=phone_route_max_cost,
                verify_owner_trestle=verify_owner_trestle,
            )
            spent += ph_cost
            per_dm_costs[idx] += ph_cost

        if discover_socials and not (dm.get("x") and dm.get("ig")) and (cap - spent) >= EST_COST_SERPER_SEARCH - 1e-9:
            fx, fig, soc_cost = _discover_founder_ig_x(
                dm,
                clean_company,
                clean_dom,
                treg_fn=treg_fn,
                remaining_budget=max(0.0, cap - spent),
            )
            if fx and not dm.get("x"):
                dm["x"] = fx
            if fig and not dm.get("ig"):
                dm["ig"] = fig
            spent += soc_cost
            per_dm_costs[idx] += soc_cost

        contacts = {
            "email": email,
            "email_verif_status": email_verif_status,
            "linkedin": str(dm.get("linkedin") or ""),
            "x": str(dm.get("x") or ""),
            "tg": str(dm.get("tg") or ""),
            "ig": str(dm.get("ig") or ""),
            "phone_e164": usable_phone,
            "whatsapp_url": wa_url,
            "whatsapp_verif": wa_verif,
        }
        channel_count = sum(
            1
            for active in (
                bool(email and email_verif_status != "invalid"),
                bool(contacts["linkedin"]),
                bool(contacts["x"]),
                bool(contacts["tg"]),
                bool(contacts["ig"]),
                bool(wa_verif.get("is_mobile") and not wa_verif.get("is_support_rejected")),
            )
            if active
        )
        out_dms.append(
            {
                "dm_slot": f"dm{idx + 1}",
                "name": str(dm.get("name") or ""),
                "first_name": str(dm.get("first_name") or ""),
                "last_name": str(dm.get("last_name") or ""),
                "role": str(dm.get("role") or ""),
                "role_class": str(dm.get("role_class") or "other"),
                "company": clean_company,
                "domain": clean_dom,
                "source": str(dm.get("source") or ""),
                "contacts": contacts,
                "channel_count": channel_count,
                "cost_usd": round(per_dm_costs[idx], 6),
            }
        )

    # Optional reverse Telegram phone probe via strictly isolated phone_checker_*.session
    if tg_probe_fn is not None:
        mobile_phones = [
            d["contacts"]["phone_e164"]
            for d in out_dms
            if d["contacts"].get("phone_e164") and d["contacts"]["whatsapp_verif"].get("is_mobile")
        ]
        if mobile_phones:
            try:
                tg_map = tg_probe_fn(mobile_phones) or {}
            except Exception:
                tg_map = {}
            if isinstance(tg_map, Mapping):
                try:
                    from leadgen.tg_phone_probe import evaluate_tg_probe_match
                except ImportError:
                    from tg_phone_probe import evaluate_tg_probe_match  # type: ignore[no-redef]
                for d in out_dms:
                    ph = d["contacts"].get("phone_e164") or ""
                    hit = tg_map.get(ph)
                    if isinstance(hit, Mapping):
                        wa_v = d["contacts"].get("whatsapp_verif") or {}
                        enriched_hit = evaluate_tg_probe_match(
                            hit,
                            d.get("name") or "",
                            phone_owner_verified=bool(wa_v.get("trestle_name_match") is True),
                        )
                        d["contacts"]["tg_probe"] = enriched_hit
                        if enriched_hit.get("tg_usable") is True and not d["contacts"].get("tg"):
                            uname = str(enriched_hit.get("tg_username") or "").strip().lstrip("@")
                            if uname:
                                d["contacts"]["tg"] = f"@{uname}"
                            elif enriched_hit.get("tg_id"):
                                d["contacts"]["tg"] = f"tg_id:{enriched_hit['tg_id']}"
                            d["channel_count"] = int(d.get("channel_count") or 0) + 1

    return out_dms
