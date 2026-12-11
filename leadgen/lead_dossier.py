#!/usr/bin/env python3
"""4-layer lead dossier builder for SoftUGC v3 outbound outreach.

Layers:
  1. HTTP ($0): Live H1 / hero offer, ad pixel detection (Meta / TikTok / Google Ads),
     and extraction of App Store / Google Play / social links.
  2. Meta Ad Library (treg, budget-capped): Active ads count, video vs static count,
     creative fatigue days, and top 2-3 real ad copy angles matched to brand/domain.
  3. App Store / Google Play ($0): Rating, rating_count, developer, and app_name.
  4. Optional social_freshness ($0 / gated): Internal scoring signal only (never for DM criticism).

All layers persist to a thread-safe atomic disk JSON cache so neither HTTP nor treg
credits are spent twice for the same target.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import html as html_mod
from html.parser import HTMLParser
import json
import logging
import os
from pathlib import Path
import re
import threading
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import requests

try:
    from leadgen.meta_ad_leads import (
        ENDPOINT as META_AD_ENDPOINT,
        _builtin_store_resolver,
        _extract_ad_start_date_raw,
        _extract_project_url_and_domain,
        _is_video_ad,
        _item_active_ads_count,
        _parse_ad_start_datetime_utc,
        _snapshot_body_text,
        compute_creative_fatigue_days,
    )
    from leadgen.social_freshness import check_social_freshness
    from leadgen.treg_client import call_with_cost, check_treg_ready
    from leadgen.treg_enrich import domain_of
except ImportError:
    from meta_ad_leads import (  # type: ignore[no-redef]
        ENDPOINT as META_AD_ENDPOINT,
        _builtin_store_resolver,
        _extract_ad_start_date_raw,
        _extract_project_url_and_domain,
        _is_video_ad,
        _item_active_ads_count,
        _parse_ad_start_datetime_utc,
        _snapshot_body_text,
        compute_creative_fatigue_days,
    )
    from social_freshness import check_social_freshness  # type: ignore[no-redef]
    from treg_client import call_with_cost, check_treg_ready  # type: ignore[no-redef]
    from treg_enrich import domain_of  # type: ignore[no-redef]

logger = logging.getLogger("leadgen.lead_dossier")

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DOSSIER_CACHE_PATH = ROOT / "data" / "leadgen_state" / "lead_dossier_cache.json"
MAX_HTML_BYTES = 131_072  # 128 KB cap per site fetch
HTTP_TIMEOUT_SEC = 8.0
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_META_PIXEL_RE = re.compile(
    r"fbq\s*\(|connect\.facebook\.net|facebook\.com/tr\?",
    re.IGNORECASE,
)
_TIKTOK_PIXEL_RE = re.compile(
    r"\bttq\.|analytics\.tiktok\.com",
    re.IGNORECASE,
)
_GOOGLE_ADS_RE = re.compile(
    r"gtag\(\s*['\"]config['\"]\s*,\s*['\"]AW-|googleadservices\.com",
    re.IGNORECASE,
)
_PARKED_SITE_RE = re.compile(
    r"(?:"
    r"domain\s+(?:is\s+)?for\s+sale|"
    r"buy\s+this\s+domain|"
    r"sedoparking|hugedomains|afternic|dan\.com/buy|"
    r"this\s+domain\s+(?:name\s+)?(?:has\s+expired|is\s+parked)|"
    r"parked\s+free,\s+courtesy\s+of|"
    r"godaddy\s+domain\s+parking"
    r")",
    re.IGNORECASE,
)
_GENERIC_HERO_RE = re.compile(
    r"^(?:home|index|welcome|loading\.{0,3}|menu|sign\s*in|log\s*in|404|403|just\s+a\s+moment|access\s+denied)$",
    re.IGNORECASE,
)
_NON_COMMERCIAL_SITE_HOSTS = frozenset(
    {
        "t.me",
        "telegram.me",
        "telegram.dog",
        "wa.me",
        "api.whatsapp.com",
        "whatsapp.com",
        "instagram.com",
        "facebook.com",
        "fb.com",
        "fb.watch",
        "l.facebook.com",
        "tiktok.com",
        "youtube.com",
        "youtu.be",
        "x.com",
        "twitter.com",
        "linkedin.com",
        "github.com",
        "gitlab.com",
        "apps.apple.com",
        "itunes.apple.com",
        "play.google.com",
        "linktr.ee",
        "linktree.com",
        "beacons.ai",
        "bit.ly",
        "tinyurl.com",
        "calendly.com",
        "cal.com",
        "notion.so",
        "notion.site",
        "docs.google.com",
        "drive.google.com",
        "medium.com",
        "substack.com",
        "discord.gg",
        "discord.com",
        "vk.com",
        "vc.ru",
        "habr.com",
        "hh.ru",
    }
)
_NON_BRAND_AD_HOSTS = _NON_COMMERCIAL_SITE_HOSTS | frozenset(
    {
        "zcal.co",
        "savvycal.com",
        "tidycal.com",
        "acuityscheduling.com",
        "taplink.cc",
        "taplink.at",
        "bio.site",
        "lnk.bio",
        "campsite.bio",
        "carrd.co",
        "t.co",
        "forms.gle",
        "typeform.com",
        "tally.so",
        "airtable.com",
        "lu.ma",
        "eventbrite.com",
        "meetup.com",
        "tenchat.ru",
        "dzen.ru",
        "ok.ru",
    }
)
_NON_BRAND_AD_ROOTS = frozenset(
    {
        "zcal",
        "calendly",
        "savvycal",
        "tidycal",
        "acuityscheduling",
        "linktr",
        "linktree",
        "taplink",
        "beacons",
        "biosite",
        "lnkbio",
        "campsite",
        "carrd",
        "notion",
        "typeform",
        "tally",
        "airtable",
        "luma",
        "eventbrite",
        "meetup",
        "tenchat",
        "telegram",
    }
)
_AD_REDIRECT_HOSTS = frozenset(
    {
        "instagram.com",
        "facebook.com",
        "fb.com",
        "fb.me",
        "l.facebook.com",
        "m.me",
        "t.me",
        "telegram.me",
        "wa.me",
        "api.whatsapp.com",
        "apps.apple.com",
        "itunes.apple.com",
        "play.google.com",
        "linktr.ee",
        "linktree.com",
        "bit.ly",
        "tinyurl.com",
    }
)
_GENERIC_BRAND_TOKENS = frozenset(
    {
        "app",
        "ai",
        "bot",
        "io",
        "co",
        "inc",
        "llc",
        "ltd",
        "team",
        "studio",
        "agency",
        "media",
        "group",
        "labs",
        "lab",
        "digital",
        "tech",
        "product",
        "project",
        "company",
        "startup",
        "founder",
        "admin",
        "owner",
        "shop",
        "store",
        "club",
        "hub",
        "home",
        "online",
        "global",
        "service",
        "services",
        "platform",
        "network",
        "marketing",
        "growth",
        "crypto",
        "web3",
        "defi",
        "softugc",
    }
)
_SOCIAL_SKIP_PATHS = frozenset(
    {
        "share",
        "sharer",
        "intent",
        "home",
        "explore",
        "search",
        "login",
        "signup",
        "accounts",
        "p",
        "reel",
        "reels",
        "stories",
        "watch",
        "hashtag",
        "ads",
        "business",
        "about",
        "privacy",
        "terms",
        "help",
        "support",
        "i",
        "compose",
    }
)
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\]\)\"']+", re.IGNORECASE)
_BARE_DOMAIN_RE = re.compile(
    r"(?<![A-Za-z0-9@._-])([a-z0-9][a-z0-9-]{1,60}\.(?:com|io|ai|app|co|org|net|ru|uk|de|fr|me|so|gg|xyz|tv|shop|store|pro|club|tech|dev))\b",
    re.IGNORECASE,
)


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
        if (
            0xE0 <= b0 <= 0xEF
            and i + 2 < n
            and 0x80 <= raw[i + 1] <= 0xBF
            and 0x80 <= raw[i + 2] <= 0xBF
        ):
            try:
                out.append(raw[i : i + 3].decode("utf-8"))
                i += 3
                continue
            except UnicodeDecodeError:
                pass
        if (
            0xF0 <= b0 <= 0xF4
            and i + 3 < n
            and all(0x80 <= raw[i + k] <= 0xBF for k in (1, 2, 3))
        ):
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
    """Recover UTF-8 text accidentally decoded as ISO-8859-1/Latin-1 (even with C1 space damage)."""
    s = str(text or "")
    if not s or not _MOJIBAKE_DETECT_RE.search(s):
        return s
    # Recover Latin-1 C1 whitespace bytes (\x85 in 'Ñ\x85'=['х'], \xa0 in 'Ð\xa0'=['Р']) corrupted to ASCII space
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


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_text(raw: Any) -> str:
    txt = fix_utf8_mojibake(html_mod.unescape(str(raw or "")))
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


def _normalize_alnum(raw: Any) -> str:
    return re.sub(r"[^a-z0-9а-яё]+", "", str(raw or "").casefold())


def _is_non_commercial_host(host: str) -> bool:
    clean = str(host or "").strip().lower().removeprefix("www.").rstrip(".")
    if not clean:
        return True
    return any(
        clean == bad or clean.endswith("." + bad) for bad in _NON_COMMERCIAL_SITE_HOSTS
    )


def _normalize_http_url(raw: Any) -> str:
    s = str(raw or "").strip().strip(".,;)")
    if not s or "@" in s.split("/", 1)[0]:
        return ""
    low = s.lower()
    if low.startswith(("mailto:", "tel:", "javascript:", "whatsapp:")):
        return ""
    if "://" not in s:
        if " " in s or "." not in s:
            return ""
        s = f"https://{s}"
    try:
        parsed = urlparse(s)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"}:
        return ""
    host = (parsed.hostname or "").lower().removeprefix("www.").rstrip(".")
    if not host or "." not in host:
        return ""
    return s


def _extract_extra_dict(lead: Mapping[str, Any]) -> dict[str, Any]:
    raw = lead.get("extra_json")
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}


class _DossierHTMLParser(HTMLParser):
    """Extract title, meta description, H1s, and anchor links from HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_title = False
        self._in_h1 = False
        self._skip_depth = 0
        self.title_parts: list[str] = []
        self._current_h1: list[str] = []
        self.h1_list: list[str] = []
        self.meta_description = ""
        self.og_title = ""
        self.og_description = ""
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs if k}
        if t == "title":
            self._in_title = True
        elif t == "h1":
            self._in_h1 = True
            self._current_h1 = []
        elif t in {"script", "style", "noscript"}:
            self._skip_depth += 1
        elif t == "meta":
            name_val = attr_map.get("name", "").strip().lower()
            prop_val = attr_map.get("property", "").strip().lower()
            content = attr_map.get("content", "").strip()
            if not content:
                return
            if name_val == "description" and not self.meta_description:
                self.meta_description = content
            elif prop_val == "og:title" or name_val == "og:title":
                if not self.og_title:
                    self.og_title = content
            elif prop_val == "og:description" or name_val == "og:description":
                if not self.og_description:
                    self.og_description = content
        elif t == "a":
            href = (attr_map.get("href") or "").strip()
            if href and len(self.links) < 400:
                self.links.append(href)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        elif t == "h1":
            if self._in_h1:
                h1_txt = _clean_text(" ".join(self._current_h1))
                if h1_txt:
                    self.h1_list.append(h1_txt)
            self._in_h1 = False
            self._current_h1 = []
        elif t in {"script", "style", "noscript"} and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self._in_title:
            self.title_parts.append(data)
        if self._in_h1 and self._skip_depth == 0:
            self._current_h1.append(data)


class _DossierCacheStore:
    """Thread-safe JSON disk cache for dossiers across HTTP, Meta Ads, and App Store."""

    def __init__(self, cache_path: Path | None) -> None:
        self.path = cache_path
        self._lock = threading.RLock()
        self._inflight_locks: dict[tuple[str, str], threading.Lock] = {}
        self._data: dict[str, Any] = self._load()

    def key_lock(self, bucket: str, key: str) -> threading.Lock:
        with self._lock:
            lk = self._inflight_locks.get((bucket, key))
            if lk is None:
                lk = threading.Lock()
                self._inflight_locks[(bucket, key)] = lk
            return lk

    def _load(self) -> dict[str, Any]:
        if self.path is None or not self.path.is_file():
            return {"sites": {}, "meta_ads": {}, "stores": {}}
        try:
            parsed = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                return {
                    "sites": dict(parsed.get("sites") or {}),
                    "meta_ads": dict(parsed.get("meta_ads") or {}),
                    "stores": dict(parsed.get("stores") or {}),
                }
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            pass
        return {"sites": {}, "meta_ads": {}, "stores": {}}

    def get(self, bucket: str, key: str) -> dict[str, Any] | None:
        if not key:
            return None
        with self._lock:
            entry = (self._data.get(bucket) or {}).get(key)
            return dict(entry) if isinstance(entry, dict) else None

    def set(self, bucket: str, key: str, value: Mapping[str, Any], *, flush: bool = True) -> None:
        if not key:
            return
        with self._lock:
            b = self._data.setdefault(bucket, {})
            b[key] = dict(value)
            if flush:
                self.flush()

    def flush(self) -> None:
        if self.path is None:
            return
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.path.with_suffix(f"{self.path.suffix}.{os.getpid()}.tmp")
            tmp_path.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp_path, self.path)


class _TregBudgetTracker:
    """Thread-safe hard USD budget guard for treg Meta Ad Library lookups (hard capped <= $10)."""

    def __init__(self, max_usd: float) -> None:
        self.max_usd = min(10.0, max(0.0, float(max_usd)))
        self.spent_usd = 0.0
        self.calls_made = 0
        self.inflight = 0
        self.capped = False
        self._cond = threading.Condition()

    def try_acquire(self) -> bool:
        with self._cond:
            # Wait for first cold-start probe so concurrent workers know real per-call treg cost
            while self.calls_made == 0 and self.inflight > 0 and self.max_usd > 0.0:
                self._cond.wait(timeout=30.0)
            if self.max_usd <= 0.0 or self.spent_usd >= self.max_usd:
                self.capped = True
                return False
            avg_cost = (self.spent_usd / self.calls_made) if self.calls_made > 0 else 0.0
            projected = self.spent_usd + ((self.inflight + 1) * avg_cost)
            if avg_cost > 0.0 and projected > self.max_usd and (self.spent_usd > 0.0 or self.inflight > 0):
                self.capped = True
                return False
            self.inflight += 1
            return True

    def finish(self, cost_usd: float) -> None:
        with self._cond:
            self.inflight = max(0, self.inflight - 1)
            self.calls_made += 1
            self.spent_usd = round(self.spent_usd + max(0.0, float(cost_usd or 0.0)), 6)
            if self.max_usd > 0.0 and self.spent_usd >= self.max_usd:
                self.capped = True
            self._cond.notify_all()


def _extract_candidate_urls_from_lead(lead: Mapping[str, Any]) -> dict[str, Any]:
    extra = _extract_extra_dict(lead)
    live_status = str(
        lead.get("live_site_status") or extra.get("live_site_status") or ""
    ).strip().lower()
    dead_website = str(
        lead.get("dead_website") or extra.get("dead_website") or ""
    ).strip()
    dead_host = domain_of(dead_website) if dead_website else ""

    raw_url_fields = [
        lead.get("website"),
        lead.get("lead_url"),
        lead.get("url"),
        lead.get("project_url"),
        lead.get("site"),
        lead.get("company_domain"),
        extra.get("website"),
        extra.get("verified_site"),
        extra.get("site_url"),
        extra.get("domain"),
    ]
    text_blobs = [
        str(lead.get("bio") or ""),
        str(lead.get("live_tg_bio") or extra.get("live_tg_bio") or ""),
        str(lead.get("note") or lead.get("lead_note") or ""),
        str(lead.get("description") or ""),
        str(lead.get("their_angle") or ""),
        str(extra.get("personal_channel") or ""),
        str(extra.get("bio") or ""),
    ]

    commercial_urls: list[str] = []
    store_urls: list[str] = []
    social_links: dict[str, str] = {}

    def _classify_url(raw_u: str, *, allow_bare_text: bool = False) -> None:
        u = _normalize_http_url(raw_u)
        if not u:
            return
        parsed = urlparse(u)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        if host in {"apps.apple.com", "itunes.apple.com", "play.google.com"}:
            if u not in store_urls:
                store_urls.append(u)
            return
        if host in {"instagram.com", "tiktok.com", "youtube.com", "youtu.be", "x.com", "twitter.com"}:
            _capture_social_url(u, social_links)
            return
        if _is_non_commercial_host(host):
            return
        dom = domain_of(u)
        if not dom or (dead_host and dom == dead_host) or (live_status == "dead_rescued" and allow_bare_text is False):
            return
        if u not in commercial_urls:
            commercial_urls.append(u)

    if live_status != "dead_rescued":
        for rf in raw_url_fields:
            if rf:
                _classify_url(str(rf))

    for blob in text_blobs:
        for m in _URL_IN_TEXT_RE.finditer(blob):
            _classify_url(m.group(0), allow_bare_text=True)
        if live_status != "dead_rescued":
            for m in _BARE_DOMAIN_RE.finditer(blob):
                _classify_url(m.group(1), allow_bare_text=True)

    # Also honor explicit app store URLs already in extra_json
    for sk in ("app_store_url", "play_store_url", "store_url"):
        val = str(lead.get(sk) or extra.get(sk) or "").strip()
        if val:
            _classify_url(val)

    return {
        "site_url": commercial_urls[0] if commercial_urls else "",
        "all_site_urls": commercial_urls,
        "store_urls": store_urls,
        "social_links": social_links,
    }


def _capture_social_url(raw_url: str, target: dict[str, str]) -> None:
    u = _normalize_http_url(raw_url)
    if not u:
        return
    parsed = urlparse(u)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    segs = [s for s in parsed.path.split("/") if s]
    if not segs:
        return
    first = segs[0].lstrip("@").lower()
    if first in _SOCIAL_SKIP_PATHS:
        return
    if host == "instagram.com" and "instagram_url" not in target:
        target["instagram_url"] = f"https://instagram.com/{first}"
    elif host == "tiktok.com" and "tiktok_url" not in target:
        handle = segs[0] if segs[0].startswith("@") else f"@{first}"
        if handle.lower() != "@tiktok":
            target["tiktok_url"] = f"https://tiktok.com/{handle}"
    elif host in {"youtube.com", "youtu.be"} and "youtube_url" not in target:
        if host == "youtube.com" and (segs[0].startswith("@") or segs[0] in {"c", "channel", "user"}):
            target["youtube_url"] = f"https://youtube.com/{'/'.join(segs[:2])}"
    elif host in {"x.com", "twitter.com"} and "x_url" not in target:
        if re.fullmatch(r"[A-Za-z0-9_]{1,15}", first):
            target["x_url"] = f"https://x.com/{first}"


def _default_http_fetch(url: str) -> dict[str, Any]:
    sess = requests.Session()
    sess.max_redirects = 5
    try:
        resp = sess.get(
            url,
            timeout=HTTP_TIMEOUT_SEC,
            allow_redirects=True,
            stream=True,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )
        chunks: list[bytes] = []
        read_bytes = 0
        for chunk in resp.iter_content(chunk_size=16_384):
            if not chunk:
                continue
            need = MAX_HTML_BYTES - read_bytes
            if need <= 0:
                break
            chunks.append(chunk[:need])
            read_bytes += min(len(chunk), need)
            if read_bytes >= MAX_HTML_BYTES:
                break
        raw_bytes = b"".join(chunks)
        ct_header = str(resp.headers.get("Content-Type") or "")
        m_hdr = re.search(r"charset\s*=\s*['\"]?([A-Za-z0-9_.-]+)", ct_header, re.I)
        hdr_charset = m_hdr.group(1).strip() if m_hdr else ""
        if hdr_charset:
            try:
                html_text = raw_bytes.decode(hdr_charset, errors="replace")
            except LookupError:
                html_text = raw_bytes.decode("utf-8", errors="replace")
        else:
            html_text = ""
            try:
                html_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                head_ascii = raw_bytes[:4096].decode("ascii", errors="ignore")
                m_meta = re.search(r"<meta[^>]+charset=['\"]?\s*([A-Za-z0-9_.-]+)", head_ascii, re.I)
                cand_encs: list[str] = []
                if m_meta:
                    cand_encs.append(m_meta.group(1).strip())
                app_enc = getattr(resp, "apparent_encoding", None)
                if app_enc:
                    cand_encs.append(str(app_enc).strip())
                cand_encs.extend(["cp1251", "windows-1251"])
                for enc_cand in cand_encs:
                    try:
                        html_text = raw_bytes.decode(enc_cand)
                        break
                    except (UnicodeDecodeError, LookupError):
                        continue
                if not html_text:
                    html_text = raw_bytes.decode("utf-8", errors="replace")
        html_text = fix_utf8_mojibake(html_text)
        return {
            "status_code": int(resp.status_code),
            "url": str(resp.url or url),
            "html": html_text,
        }
    except (requests.RequestException, ValueError, OSError) as exc:
        logger.debug("HTTP fetch failed for %s: %s", url, exc)
        return {"status_code": 0, "url": url, "html": "", "error": str(exc)[:180]}
    finally:
        sess.close()


def _normalize_fetch_payload(raw: Any, fallback_url: str) -> dict[str, Any]:
    if raw is None:
        return {"status_code": 0, "url": fallback_url, "html": ""}
    if isinstance(raw, str):
        return {"status_code": 200 if raw.strip() else 0, "url": fallback_url, "html": raw[:MAX_HTML_BYTES * 2]}
    if isinstance(raw, tuple) and len(raw) >= 2:
        return {
            "status_code": int(raw[0] or 0),
            "url": str(raw[2] if len(raw) >= 3 and raw[2] else fallback_url),
            "html": str(raw[1] or "")[:MAX_HTML_BYTES * 2],
        }
    if isinstance(raw, Mapping):
        html_txt = str(raw.get("html") or raw.get("text") or raw.get("body") or "")
        st = raw.get("status_code")
        if st is None:
            st = raw.get("status")
        if st is None:
            st = 200 if html_txt.strip() else 0
        return {
            "status_code": int(st or 0),
            "url": str(raw.get("url") or raw.get("final_url") or fallback_url),
            "html": html_txt[:MAX_HTML_BYTES * 2],
            "title": str(raw.get("title") or ""),
            "meta_description": str(raw.get("meta_description") or raw.get("description") or ""),
            "h1": str(raw.get("h1") or ""),
            "error": str(raw.get("error") or ""),
        }
    return {
        "status_code": int(getattr(raw, "status_code", 0) or 0),
        "url": str(getattr(raw, "url", fallback_url) or fallback_url),
        "html": str(getattr(raw, "text", "") or "")[:MAX_HTML_BYTES * 2],
    }


def _pick_hero_offer(h1: str, title: str, meta_desc: str) -> str:
    for cand in (h1, title, meta_desc):
        txt = _clean_text(cand)
        if not txt or len(txt) < 5:
            continue
        if _GENERIC_HERO_RE.match(txt):
            continue
        if len(txt) > 160:
            txt = txt[:157].rstrip(" ,;:-") + "..."
        return txt
    return ""


def analyze_site_html(
    site_url: str,
    *,
    http_fetch_fn: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Layer 1 ($0): fetch up to 128KB of HTML, detect pixels, extract H1/offer & links."""
    norm_url = _normalize_http_url(site_url)
    if not norm_url:
        return {
            "ok": False,
            "status_code": 0,
            "final_url": "",
            "domain": "",
            "title": "",
            "meta_description": "",
            "h1": "",
            "hero_offer": "",
            "pixels": {"meta_pixel": False, "tiktok_pixel": False, "google_ads": False},
            "app_store_url": "",
            "play_store_url": "",
            "social_links": {},
            "parked": False,
        }

    fetcher = _default_http_fetch if http_fetch_fn is None else http_fetch_fn
    try:
        raw_resp = fetcher(norm_url)
    except Exception as exc:
        logger.debug("http_fetch_fn error for %s: %s", norm_url, exc)
        raw_resp = {"status_code": 0, "url": norm_url, "html": "", "error": str(exc)[:180]}
    norm = _normalize_fetch_payload(raw_resp, norm_url)
    status_code = int(norm.get("status_code") or 0)
    final_url = str(norm.get("url") or norm_url)
    html_txt = str(norm.get("html") or "")
    dom = domain_of(final_url) or domain_of(norm_url)

    parser = _DossierHTMLParser()
    if html_txt:
        try:
            parser.feed(html_txt)
            parser.close()
        except (ValueError, TypeError):
            pass

    title = _clean_text(norm.get("title") or " ".join(parser.title_parts) or parser.og_title)
    meta_desc = _clean_text(norm.get("meta_description") or parser.meta_description or parser.og_description)
    h1 = _clean_text(norm.get("h1") or next((h for h in parser.h1_list if not _GENERIC_HERO_RE.match(h) and len(h) >= 4), ""))
    hero_offer = _pick_hero_offer(h1, title, meta_desc)

    parked_probe = f"{title} {meta_desc} {h1} {html_txt[:4000]}"
    is_parked = bool(html_txt and _PARKED_SITE_RE.search(parked_probe))
    ok = (200 <= status_code < 400) and not is_parked

    pixels = {
        "meta_pixel": bool(_META_PIXEL_RE.search(html_txt)),
        "tiktok_pixel": bool(_TIKTOK_PIXEL_RE.search(html_txt)),
        "google_ads": bool(_GOOGLE_ADS_RE.search(html_txt)),
    }

    app_store_url = ""
    play_store_url = ""
    social_links: dict[str, str] = {}

    candidate_links: list[str] = []
    for href in parser.links:
        abs_url = urljoin(final_url, href)
        candidate_links.append(abs_url)
    for m in _URL_IN_TEXT_RE.finditer(html_txt):
        candidate_links.append(m.group(0).rstrip(".,;)\"'"))

    for link in candidate_links:
        u = _normalize_http_url(link)
        if not u:
            continue
        p = urlparse(u)
        h = (p.hostname or "").lower().removeprefix("www.")
        if h in {"apps.apple.com", "itunes.apple.com"} and "/id" in p.path and not app_store_url:
            app_store_url = u
        elif h == "play.google.com" and "store/apps/details" in p.path and not play_store_url:
            play_store_url = u
        elif h in {"instagram.com", "tiktok.com", "youtube.com", "youtu.be", "x.com", "twitter.com"}:
            _capture_social_url(u, social_links)

    return {
        "ok": ok,
        "status_code": status_code,
        "final_url": final_url,
        "domain": dom,
        "title": title[:220],
        "meta_description": meta_desc[:320],
        "h1": h1[:200],
        "hero_offer": hero_offer,
        "pixels": pixels,
        "app_store_url": app_store_url,
        "play_store_url": play_store_url,
        "social_links": social_links,
        "parked": is_parked,
        "fetched_at": _utc_now_iso(),
    }


def _is_host_in_set(host: str, host_set: frozenset[str]) -> bool:
    clean = str(host or "").strip().lower().removeprefix("www.").rstrip(".")
    if not clean:
        return False
    return any(clean == bad or clean.endswith("." + bad) for bad in host_set)


def _is_non_brand_ad_host(host: str) -> bool:
    return _is_host_in_set(host, _NON_BRAND_AD_HOSTS)


def _clean_ad_brand_query(lead: Mapping[str, Any], site_domain: str) -> str:
    """Pick a clean brand or domain query for Meta Ad Library without generic/scheduling/person-name spam."""
    clean_dom = str(site_domain or "").strip().lower().removeprefix("www.").rstrip(".")
    usable_dom = "" if _is_non_brand_ad_host(clean_dom) else clean_dom
    dom_root = usable_dom.split(".")[0].strip() if usable_dom else ""
    dom_root_norm = _normalize_alnum(dom_root)

    person_norms: set[str] = set()
    first_norms: set[str] = set()
    for fld in ("name", "live_tg_name", "first_name"):
        raw_p = _clean_text(lead.get(fld) or "")
        p_norm = _normalize_alnum(raw_p)
        if p_norm:
            person_norms.add(p_norm)
            p_toks = re.sub(r"[^a-zа-яё0-9]+", " ", raw_p.casefold()).strip().split()
            if p_toks:
                first_norms.add(_normalize_alnum(p_toks[0]))

    company = _clean_text(lead.get("company") or "")
    if company and not company.startswith("@"):
        comp_low = re.sub(r"[^a-zа-яё0-9]+", " ", company.casefold()).strip()
        words = comp_low.split()
        comp_norm = _normalize_alnum(company)
        raw_dom_root = _normalize_alnum(clean_dom.split(".")[0]) if clean_dom else ""
        is_scheduling_or_generic = (
            _is_non_brand_ad_host(company.lower())
            or comp_norm in _NON_BRAND_AD_ROOTS
            or (bool(clean_dom) and _is_non_brand_ad_host(clean_dom) and comp_norm == raw_dom_root)
            or (len(words) == 1 and words[0] in _GENERIC_BRAND_TOKENS)
        )
        matches_person = bool(
            comp_norm
            and (
                comp_norm in person_norms
                or (len(words) == 1 and comp_norm in first_norms)
            )
        )
        dom_confirms_brand = bool(
            dom_root_norm
            and len(dom_root_norm) >= 4
            and (
                comp_norm == dom_root_norm
                or comp_norm in dom_root_norm
                or dom_root_norm in comp_norm
            )
        )
        # Skip personal-name companies (e.g. 'Roman Medvedev' on appstorespy.com, 'Vadim' on upwms.com) unless domain matches brand
        if matches_person and not dom_confirms_brand:
            company = ""
        elif not usable_dom and not is_scheduling_or_generic:
            if len(words) == 1 and len(comp_norm) < 6 and company.islower():
                company = ""
        if (
            company
            and len(company) >= 3
            and not is_scheduling_or_generic
        ):
            return company[:64]

    if usable_dom and len(dom_root) >= 3 and dom_root.lower() not in _GENERIC_BRAND_TOKENS:
        return usable_dom
    return ""


def _default_treg_adlibrary_search(query: str, country: str = "ALL") -> tuple[dict[str, Any] | None, float]:
    status, body, cost_usd = call_with_cost(
        META_AD_ENDPOINT,
        query={
            "query": query,
            "trim": "true",
            "status": "ACTIVE",
            "country": country,
        },
        timeout=45,
    )
    if status != 200 or not isinstance(body, dict):
        return None, cost_usd
    return body, cost_usd


def _item_matches_lead_brand(
    item: Mapping[str, Any],
    snapshot: Mapping[str, Any],
    *,
    target_domain: str,
    target_brand: str,
) -> bool:
    clean_target_dom = str(target_domain or "").strip().lower().removeprefix("www.")
    if _is_non_brand_ad_host(clean_target_dom):
        clean_target_dom = ""

    page_name = _clean_text(snapshot.get("page_name") or item.get("page_name") or "")
    proj_url, ad_dom = _extract_project_url_and_domain(dict(snapshot))
    clean_ad_dom = str(ad_dom or "").strip().lower().removeprefix("www.")
    if clean_target_dom and clean_ad_dom:
        if (
            clean_ad_dom == clean_target_dom
            or clean_ad_dom.endswith("." + clean_target_dom)
            or clean_target_dom.endswith("." + clean_ad_dom)
        ):
            return True
        if not _is_host_in_set(clean_ad_dom, _AD_REDIRECT_HOSTS):
            return False
    if clean_target_dom and proj_url and clean_target_dom in proj_url.lower():
        return True
    # Check raw link_url / caption for target domain
    raw_link_blob = " ".join(
        str(snapshot.get(k) or "") for k in ("link_url", "caption", "website")
    ).lower()
    if clean_target_dom and clean_target_dom in raw_link_blob:
        return True

    # Exact/strong normalized page_name match ONLY when ad_dom is empty or redirect/app-store
    page_norm = _normalize_alnum(page_name)
    brand_norm = _normalize_alnum(target_brand)
    dom_root_norm = _normalize_alnum(clean_target_dom.split(".")[0]) if clean_target_dom else ""
    if page_norm and dom_root_norm and len(dom_root_norm) >= 5 and page_norm == dom_root_norm:
        return True
    if page_norm and brand_norm and len(brand_norm) >= 5 and page_norm == brand_norm:
        if not clean_target_dom:
            return True
        brand_toks = [
            _normalize_alnum(t)
            for t in re.sub(r"[^a-zа-яё0-9]+", " ", str(target_brand or "").casefold()).split()
            if len(_normalize_alnum(t)) >= 4
        ]
        if (
            brand_norm in dom_root_norm
            or dom_root_norm in brand_norm
            or any(tok in dom_root_norm for tok in brand_toks)
        ):
            return True
    return False


def _parse_meta_ads_for_lead(
    payload: Mapping[str, Any] | None,
    *,
    target_domain: str,
    target_brand: str,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        return {
            "active_ads_count": 0,
            "video_ads_count": 0,
            "static_ads_count": 0,
            "creative_fatigue_days": None,
            "ad_angles": [],
        }
    output = payload.get("output") if isinstance(payload.get("output"), Mapping) else payload
    items = (
        output.get("searchResults")
        or output.get("results")
        or payload.get("searchResults")
        or payload.get("results")
        or []
    )
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        items = []

    matched_items = 0
    active_ads_count = 0
    video_ads_count = 0
    static_ads_count = 0
    max_fatigue_days: int | None = None
    ad_angles: list[str] = []
    seen_angles: set[str] = set()

    for raw_item in items:
        if not isinstance(raw_item, Mapping):
            continue
        if raw_item.get("is_active") is False or raw_item.get("isActive") is False:
            continue
        snapshot = raw_item.get("snapshot")
        if not isinstance(snapshot, Mapping):
            snapshot = {}
        if not _item_matches_lead_brand(
            raw_item, snapshot, target_domain=target_domain, target_brand=target_brand
        ):
            continue
        matched_items += 1
        cnt = _item_active_ads_count(dict(raw_item), dict(snapshot))
        active_ads_count += max(1, int(cnt))
        if _is_video_ad(dict(raw_item)):
            video_ads_count += max(1, int(cnt))
        else:
            static_ads_count += max(1, int(cnt))

        start_raw = _extract_ad_start_date_raw(dict(raw_item), dict(snapshot))
        start_dt = _parse_ad_start_datetime_utc(start_raw)
        if start_dt is not None:
            fatigue = compute_creative_fatigue_days(start_dt, now_utc=now_utc)
            if fatigue is not None and (max_fatigue_days is None or fatigue > max_fatigue_days):
                max_fatigue_days = fatigue

        body = _snapshot_body_text(dict(snapshot))
        if body:
            snippet = re.sub(r"https?://\S+", "", body).strip()
            snippet = re.sub(r"\s+", " ", snippet)[:160].strip(" ,;:-")
            norm_s = snippet.casefold()
            if len(snippet) >= 15 and norm_s not in seen_angles and len(ad_angles) < 3:
                seen_angles.add(norm_s)
                ad_angles.append(snippet)

    return {
        "active_ads_count": active_ads_count,
        "video_ads_count": video_ads_count,
        "static_ads_count": static_ads_count,
        "creative_fatigue_days": max_fatigue_days,
        "ad_angles": ad_angles,
        "matched_items": matched_items,
    }


def select_outreach_branch(dossier: Mapping[str, Any]) -> str:
    """Select Step 1 outreach branch ('A' | 'B' | 'C') strictly from verified dossier facts."""
    meta = dossier.get("meta_ads") if isinstance(dossier.get("meta_ads"), Mapping) else {}
    pixels = dossier.get("pixels") if isinstance(dossier.get("pixels"), Mapping) else {}
    app_store = dossier.get("app_store") if isinstance(dossier.get("app_store"), Mapping) else {}

    active_ads = int(meta.get("active_ads_count") or 0)
    has_meta_pixel = bool(pixels.get("meta_pixel"))
    if active_ads > 0 or has_meta_pixel:
        return "A"

    has_store = bool(
        int(app_store.get("rating_count") or 0) > 0
        or str(app_store.get("app_name") or "").strip()
        or str(app_store.get("store_url") or "").strip()
    )
    if has_store:
        return "B"

    return "C"


def _compute_internal_score(dossier: Mapping[str, Any]) -> int:
    score = 0
    site = dossier.get("site") if isinstance(dossier.get("site"), Mapping) else {}
    pixels = dossier.get("pixels") if isinstance(dossier.get("pixels"), Mapping) else {}
    meta = dossier.get("meta_ads") if isinstance(dossier.get("meta_ads"), Mapping) else {}
    app_store = dossier.get("app_store") if isinstance(dossier.get("app_store"), Mapping) else {}

    if site.get("ok"):
        score += 20
    if site.get("hero_offer"):
        score += 10
    if pixels.get("meta_pixel"):
        score += 20
    if pixels.get("tiktok_pixel"):
        score += 10
    if pixels.get("google_ads"):
        score += 5
    ads_cnt = int(meta.get("active_ads_count") or 0)
    if ads_cnt > 0:
        score += min(30, 15 + ads_cnt * 2)
    if int(app_store.get("rating_count") or 0) > 0 or app_store.get("app_name"):
        score += 15
    return min(100, score)


def build_lead_dossier(
    lead: Mapping[str, Any],
    *,
    cache_path: Path | None = DEFAULT_DOSSIER_CACHE_PATH,
    cache_store: _DossierCacheStore | None = None,
    allow_treg: bool = True,
    allow_social_freshness: bool = False,
    treg_budget_usd: float = 8.0,
    budget_tracker: _TregBudgetTracker | None = None,
    http_fetch_fn: Callable[[str], Any] | None = None,
    treg_search_fn: Callable[..., Any] | None = None,
    store_resolver_fn: Callable[[str], dict[str, Any]] | None = None,
    social_freshness_fn: Callable[..., dict[str, Any]] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Build a 4-layer SoftUGC v3 dossier for a single lead using disk cache + budget guard."""
    store = cache_store if cache_store is not None else _DossierCacheStore(cache_path)
    tracker = budget_tracker if budget_tracker is not None else _TregBudgetTracker(treg_budget_usd)
    extra = _extract_extra_dict(lead)

    extracted = _extract_candidate_urls_from_lead(lead)
    site_url = extracted["site_url"]
    social_links: dict[str, str] = dict(extracted["social_links"])
    store_urls: list[str] = list(extracted["store_urls"])

    # Layer 1: Live HTTP ($0, cached by domain/URL)
    site_info: dict[str, Any] = {
        "ok": False,
        "status_code": 0,
        "final_url": "",
        "domain": "",
        "title": "",
        "meta_description": "",
        "h1": "",
        "hero_offer": "",
        "parked": False,
    }
    pixels: dict[str, bool] = {"meta_pixel": False, "tiktok_pixel": False, "google_ads": False}
    if site_url:
        site_cache_key = domain_of(site_url) or site_url.lower()
        with store.key_lock("sites", site_cache_key):
            cached_site = store.get("sites", site_cache_key)
            if isinstance(cached_site, Mapping):
                cached_blob = " ".join(
                    str(cached_site.get(k) or "")
                    for k in ("title", "hero_offer", "meta_description", "h1")
                )
                if _MOJIBAKE_DETECT_RE.search(cached_blob):
                    cached_site = None
            if cached_site is None:
                cached_site = analyze_site_html(site_url, http_fetch_fn=http_fetch_fn)
                store.set("sites", site_cache_key, cached_site, flush=(cache_store is None))
        site_info = {
            "ok": bool(cached_site.get("ok")),
            "status_code": int(cached_site.get("status_code") or 0),
            "final_url": str(cached_site.get("final_url") or ""),
            "domain": str(cached_site.get("domain") or domain_of(site_url) or ""),
            "title": fix_utf8_mojibake(str(cached_site.get("title") or "")),
            "meta_description": fix_utf8_mojibake(str(cached_site.get("meta_description") or "")),
            "h1": fix_utf8_mojibake(str(cached_site.get("h1") or "")),
            "hero_offer": fix_utf8_mojibake(str(cached_site.get("hero_offer") or "")),
            "parked": bool(cached_site.get("parked")),
        }
        raw_px = cached_site.get("pixels") or {}
        pixels = {
            "meta_pixel": bool(raw_px.get("meta_pixel")),
            "tiktok_pixel": bool(raw_px.get("tiktok_pixel")),
            "google_ads": bool(raw_px.get("google_ads")),
        }
        for sk in ("app_store_url", "play_store_url"):
            su = str(cached_site.get(sk) or "").strip()
            if su and su not in store_urls:
                store_urls.append(su)
        for k_soc, v_soc in (cached_site.get("social_links") or {}).items():
            if v_soc and k_soc not in social_links:
                social_links[k_soc] = str(v_soc)

    site_domain = str(site_info.get("domain") or domain_of(site_url) or "").strip()
    brand_query = _clean_ad_brand_query(lead, site_domain)

    # Layer 2: Meta Ad Library (cached by domain/brand; pre-seed from meta_ads lead source if present)
    meta_info: dict[str, Any] = {
        "active_ads_count": int(
            lead.get("active_video_ads_count")
            or extra.get("active_video_ads_count")
            or extra.get("active_ads_count")
            or 0
        ),
        "video_ads_count": int(
            lead.get("active_video_ads_count")
            or extra.get("active_video_ads_count")
            or 0
        ),
        "static_ads_count": 0,
        "creative_fatigue_days": (
            lead.get("creative_fatigue_days")
            if lead.get("creative_fatigue_days") is not None
            else extra.get("creative_fatigue_days")
        ),
        "ad_angles": [],
        "query_used": "",
        "treg_cost_usd": 0.0,
        "cached": False,
    }
    existing_angle = _clean_text(lead.get("their_angle") or extra.get("what_they_do") or "")
    lead_source_low = str(lead.get("lead_source") or lead.get("source") or "").strip().lower()
    if lead_source_low == "meta_ads" and meta_info["active_ads_count"] == 0:
        meta_info["active_ads_count"] = 1
    if lead_source_low == "meta_ads" and existing_angle:
        cleaned_ex = re.sub(r"^Active Meta video ads\s*\([^)]*\):\s*", "", existing_angle, flags=re.I).strip()
        if cleaned_ex:
            meta_info["ad_angles"] = [cleaned_ex[:160]]

    should_query_meta = bool(
        allow_treg
        and brand_query
        and (
            site_info.get("ok")
            or pixels.get("meta_pixel")
            or bool(store_urls)
            or lead_source_low == "meta_ads"
        )
        and (treg_search_fn is not None or check_treg_ready())
    )
    if should_query_meta:
        meta_cache_key = (site_domain or brand_query).casefold()
        with store.key_lock("meta_ads", meta_cache_key):
            cached_meta = store.get("meta_ads", meta_cache_key)
            if (
                isinstance(cached_meta, Mapping)
                and str(cached_meta.get("query_used") or "").strip().casefold() != brand_query.casefold()
            ):
                cached_meta = None
            if cached_meta is not None:
                meta_info.update(
                    {
                        "active_ads_count": max(meta_info["active_ads_count"], int(cached_meta.get("active_ads_count") or 0)),
                        "video_ads_count": max(meta_info["video_ads_count"], int(cached_meta.get("video_ads_count") or 0)),
                        "static_ads_count": int(cached_meta.get("static_ads_count") or 0),
                        "creative_fatigue_days": cached_meta.get("creative_fatigue_days"),
                        "ad_angles": list(cached_meta.get("ad_angles") or meta_info["ad_angles"])[:3],
                        "query_used": str(cached_meta.get("query_used") or brand_query),
                        "treg_cost_usd": 0.0,
                        "cached": True,
                    }
                )
            elif tracker.try_acquire():
                search_caller = _default_treg_adlibrary_search if treg_search_fn is None else treg_search_fn
                raw_payload: Any = None
                call_cost = 0.0
                try:
                    res = search_caller(brand_query, "ALL")
                    if isinstance(res, tuple) and len(res) == 2:
                        raw_payload, call_cost = res[0], float(res[1] or 0.0)
                    else:
                        raw_payload = res
                except Exception as exc:
                    logger.debug("Meta Ad Library search failed for %r: %s", brand_query, exc)
                    raw_payload = None
                finally:
                    tracker.finish(call_cost)
                parsed_meta = _parse_meta_ads_for_lead(
                    raw_payload,
                    target_domain=site_domain,
                    target_brand=brand_query,
                    now_utc=now_utc,
                )
                parsed_meta["query_used"] = brand_query
                parsed_meta["treg_cost_usd"] = round(call_cost, 6)
                parsed_meta["fetched_at"] = _utc_now_iso()
                store.set("meta_ads", meta_cache_key, parsed_meta, flush=(cache_store is None))
                meta_info.update(
                    {
                        "active_ads_count": max(meta_info["active_ads_count"], int(parsed_meta.get("active_ads_count") or 0)),
                        "video_ads_count": max(meta_info["video_ads_count"], int(parsed_meta.get("video_ads_count") or 0)),
                        "static_ads_count": int(parsed_meta.get("static_ads_count") or 0),
                        "creative_fatigue_days": parsed_meta.get("creative_fatigue_days")
                        if parsed_meta.get("creative_fatigue_days") is not None
                        else meta_info["creative_fatigue_days"],
                        "ad_angles": list(parsed_meta.get("ad_angles") or meta_info["ad_angles"])[:3],
                        "query_used": brand_query,
                        "treg_cost_usd": round(call_cost, 6),
                        "cached": False,
                    }
                )
            else:
                meta_info["skipped_reason"] = "budget_cap_reached"

    # Layer 3: App Store / Google Play ($0)
    app_store_info: dict[str, Any] = {
        "store_url": store_urls[0] if store_urls else "",
        "app_name": "",
        "developer": "",
        "rating_count": 0,
        "is_megacorp": False,
    }
    if store_urls:
        target_store = store_urls[0]
        cached_store = store.get("stores", target_store)
        if cached_store is None:
            resolver = _builtin_store_resolver if store_resolver_fn is None else store_resolver_fn
            try:
                resolved = dict(resolver(target_store) or {})
            except Exception as exc:
                logger.debug("Store resolver failed for %s: %s", target_store, exc)
                resolved = {}
            resolved["store_url"] = target_store
            resolved["fetched_at"] = _utc_now_iso()
            store.set("stores", target_store, resolved, flush=(cache_store is None))
            cached_store = resolved
        app_store_info = {
            "store_url": str(cached_store.get("store_url") or target_store),
            "app_name": str(cached_store.get("app_name") or ""),
            "developer": str(cached_store.get("developer") or ""),
            "rating_count": int(cached_store.get("rating_count") or 0),
            "is_megacorp": bool(cached_store.get("is_megacorp")),
        }

    # Layer 4 (Optional): social_freshness ONLY for internal scoring (never for DM copy)
    social_freshness_info: dict[str, Any] | None = None
    if allow_social_freshness:
        fresh_fn = check_social_freshness if social_freshness_fn is None else social_freshness_fn
        for plat, url_key in (("instagram", "instagram_url"), ("tiktok", "tiktok_url"), ("x", "x_url")):
            target_soc = social_links.get(url_key)
            if target_soc:
                try:
                    social_freshness_info = dict(fresh_fn(plat, target_soc) or {})
                except Exception as exc:
                    logger.debug("social_freshness skipped for %s: %s", target_soc, exc)
                break

    dossier: dict[str, Any] = {
        "version": "softugc_v3_dossier_1",
        "built_at": _utc_now_iso(),
        "site": site_info,
        "pixels": pixels,
        "meta_ads": meta_info,
        "app_store": app_store_info,
        "social_links": social_links,
        "social_freshness": social_freshness_info,
    }
    dossier["branch"] = select_outreach_branch(dossier)
    dossier["score"] = _compute_internal_score(dossier)
    return dossier


def format_dossier_crm_note(dossier: Mapping[str, Any]) -> str:
    """Render concise structured CRM note for Vlad inside `[SoftUGC v3 Dossier]`."""
    branch = str(dossier.get("branch") or "C")
    score = int(dossier.get("score") or 0)
    site = dossier.get("site") if isinstance(dossier.get("site"), Mapping) else {}
    pixels = dossier.get("pixels") if isinstance(dossier.get("pixels"), Mapping) else {}
    meta = dossier.get("meta_ads") if isinstance(dossier.get("meta_ads"), Mapping) else {}
    app_store = dossier.get("app_store") if isinstance(dossier.get("app_store"), Mapping) else {}
    socials = dossier.get("social_links") if isinstance(dossier.get("social_links"), Mapping) else {}

    domain = str(site.get("domain") or "").strip() or "-"
    site_status = (
        f"HTTP {site.get('status_code')}"
        if site.get("ok")
        else ("dead/parked" if site.get("parked") else "no_live_site")
    )
    hero = fix_utf8_mojibake(str(site.get("hero_offer") or site.get("title") or "").strip())

    px_tags = [
        lbl
        for key, lbl in (
            ("meta_pixel", "Meta Pixel"),
            ("tiktok_pixel", "TikTok Pixel"),
            ("google_ads", "Google Ads"),
        )
        if pixels.get(key)
    ]
    px_line = ", ".join(px_tags) if px_tags else "не обнаружены"

    ads_cnt = int(meta.get("active_ads_count") or 0)
    vid_cnt = int(meta.get("video_ads_count") or 0)
    stat_cnt = int(meta.get("static_ads_count") or 0)
    fatigue = meta.get("creative_fatigue_days")
    angles = [str(a).strip() for a in (meta.get("ad_angles") or []) if str(a).strip()]
    if ads_cnt > 0:
        fatigue_part = f", до {fatigue} дн." if fatigue is not None else ""
        meta_line = f"{ads_cnt} активн. (видео {vid_cnt} / статика {stat_cnt}{fatigue_part})"
        if angles:
            meta_line += f" | углы: {' ; '.join(angles[:2])}"
    else:
        meta_line = "0 активных"

    app_name = str(app_store.get("app_name") or "").strip()
    rc = int(app_store.get("rating_count") or 0)
    store_url = str(app_store.get("store_url") or "").strip()
    store_line = f"{app_name or store_url} ({rc} отзывов)" if (app_name or store_url) else "-"

    soc_line = ", ".join(f"{k.replace('_url', '')}: {v}" for k, v in socials.items() if v) or "-"

    lines = [
        f"[SoftUGC v3 Dossier] Ветка {branch} | Скоринг {score}/100",
        f"Сайт: {domain} ({site_status})",
    ]
    if hero:
        lines.append(f"Оффер с сайта: {hero[:160]}")
    lines.append(f"Пиксели: {px_line}")
    lines.append(f"Meta Ad Library: {meta_line}")
    if store_line != "-":
        lines.append(f"App Store / Play: {store_line}")
    if soc_line != "-":
        lines.append(f"Соцсети: {soc_line}")
    return "\n".join(lines)


def enrich_leads_with_dossiers(
    leads: Sequence[Mapping[str, Any]],
    *,
    cache_path: Path | None = DEFAULT_DOSSIER_CACHE_PATH,
    max_workers: int = 8,
    max_treg_usd: float = 8.0,
    allow_treg: bool = True,
    allow_social_freshness: bool = False,
    http_fetch_fn: Callable[[str], Any] | None = None,
    treg_search_fn: Callable[..., Any] | None = None,
    store_resolver_fn: Callable[[str], dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Concurrently enrich leads with 4-layer dossiers, respecting hard treg USD cap."""
    store = _DossierCacheStore(cache_path)
    tracker = _TregBudgetTracker(max_treg_usd)
    enriched: list[dict[str, Any]] = [dict(x) for x in leads]

    if enriched:
        workers = max(1, min(int(max_workers), len(enriched)))
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {
                    pool.submit(
                        build_lead_dossier,
                        item,
                        cache_store=store,
                        allow_treg=allow_treg,
                        allow_social_freshness=allow_social_freshness,
                        budget_tracker=tracker,
                        http_fetch_fn=http_fetch_fn,
                        treg_search_fn=treg_search_fn,
                        store_resolver_fn=store_resolver_fn,
                    ): idx
                    for idx, item in enumerate(enriched)
                }
                for fut in as_completed(future_map):
                    idx = future_map[fut]
                    dossier = fut.result()
                    enriched[idx]["dossier"] = dossier
                    enriched[idx]["outreach_branch"] = dossier["branch"]
                    enriched[idx]["dossier_note"] = format_dossier_crm_note(dossier)
        finally:
            store.flush()

    branch_counts = {"A": 0, "B": 0, "C": 0}
    sites_ok = 0
    meta_pixels = 0
    meta_ads_active = 0
    stores_found = 0
    for item in enriched:
        d = item.get("dossier") or {}
        br = str(d.get("branch") or "C")
        branch_counts[br] = branch_counts.get(br, 0) + 1
        if (d.get("site") or {}).get("ok"):
            sites_ok += 1
        if (d.get("pixels") or {}).get("meta_pixel"):
            meta_pixels += 1
        if int((d.get("meta_ads") or {}).get("active_ads_count") or 0) > 0:
            meta_ads_active += 1
        st = d.get("app_store") or {}
        if st.get("app_name") or st.get("store_url"):
            stores_found += 1

    stats = {
        "total": len(enriched),
        "branch_counts": branch_counts,
        "sites_ok": sites_ok,
        "meta_pixels": meta_pixels,
        "meta_ads_active": meta_ads_active,
        "stores_found": stores_found,
        "treg_calls_made": tracker.calls_made,
        "treg_spent_usd": tracker.spent_usd,
        "treg_max_usd": tracker.max_usd,
        "treg_budget_capped": tracker.capped,
    }
    return enriched, stats
