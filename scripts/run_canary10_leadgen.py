#!/usr/bin/env python3
"""Read-only Canary-10 Company-First leadgen runner (ZERO prod mutation, ZERO outreach).

Runs the 4-layer SoftUGC v6.10 pipeline across 3 live US/Tier-1 veins:
  - Vein A: Free Apple Top-Grossing Apps RSS + iTunes Lookup (Staia clones)
  - Vein B: US D2C Pet / GLP-1-Adjacent Wellness / Hardware / Exam Prep Meta Ads
  - Vein C: Public ATS UGC / Growth hiring via Serper (topping up pool diversity)

Then executes:
  freshness_gate -> multi_dm_waterfall (>=2 DMs, MV/BB verify, HLR phone check)
  -> online_activity -> tg_catalog_discovery social chat/invite hunter
  -> exports JSON + Russian Markdown reports under `--out-dir`.

Strictly read-only against CRM prod DB and NEVER sends any Telegram/WA/Email messages.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping
import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import math
from pathlib import Path
import re
import subprocess
import sys
from typing import Any
from urllib.parse import urlparse

import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from leadgen.budget_guard import parse_treg_balance_output
from leadgen.lead_helpers import domain_of, root_company_domain
from leadgen.monid_client import is_megacorp_app
from leadgen.treg_client import call_with_cost as treg_call_with_cost, treg_bin

logger = logging.getLogger("run_canary10_leadgen")

APPLE_RSS_URLS: tuple[str, ...] = (
    "https://itunes.apple.com/us/rss/topgrossingapplications/genre=6012/limit=50/json",  # Lifestyle
    "https://itunes.apple.com/us/rss/topgrossingapplications/genre=6013/limit=50/json",  # Health & Fitness
    "https://itunes.apple.com/us/rss/topgrossingapplications/genre=6007/limit=50/json",  # Productivity
    "https://itunes.apple.com/us/rss/topgrossingapplications/genre=6006/limit=50/json",  # Reference (Bible/Faith)
    "https://itunes.apple.com/us/rss/topgrossingapplications/genre=6017/limit=50/json",  # Education
    "https://itunes.apple.com/us/rss/topgrossingapplications/genre=6008/limit=50/json",  # Photo & Video
    "https://itunes.apple.com/us/rss/topgrossingapplications/genre=6015/limit=50/json",  # Finance
)
_THIRD_PARTY_LANDER_DOMAINS: frozenset[str] = frozenset(
    {
        "gotoaisle.com", "ashbyprd.com", "ashbyhq.com", "greenhouse.io", "lever.co",
        "linktr.ee", "beacons.ai", "typeform.com", "calendly.com", "bit.ly",
        "shopify.com", "myshopify.com", "webflow.io", "notion.site", "carrd.co",
        "wixsite.com", "squarespace.com", "stan.store",
    }
)
APPLE_LOOKUP_URL = "https://itunes.apple.com/lookup"
VEIN_A_ALLOWED_GENRES: frozenset[str] = frozenset(
    {
        "Lifestyle",
        "Health & Fitness",
        "Productivity",
        "Reference",
        "Photo & Video",
        "Education",
        "Finance",
    }
)
VEIN_B_META_QUERIES: tuple[str, ...] = (
    "dog joint chews",
    "menopause supplement",
    "water filter TDS",
    "collagen peptides",
    "NCLEX prep",
    "real estate exam prep",
    "pet insurance",
    "bible prayer app",
    "screen time blocker app",
    "red light therapy mask",
    "cold plunge tub",
    "keepsake memory book",
    "gut health probiotic",
    "hair growth serum",
    "creatine gummies",
    "sleep tracking app",
)
VEIN_C_ATS_QUERIES: tuple[str, ...] = (
    '(site:jobs.ashbyhq.com OR site:boards.greenhouse.io OR site:jobs.lever.co) "UGC" ("supplement" OR "app" OR "pet" OR "wellness")',
    '(site:jobs.ashbyhq.com OR site:boards.greenhouse.io OR site:jobs.lever.co) "creator partnerships" ("consumer" OR "D2C" OR "health")',
    '(site:jobs.ashbyhq.com OR site:boards.greenhouse.io OR site:jobs.lever.co) "paid social" "TikTok" ("wellness" OR "app" OR "skincare")',
)
_ATS_HOSTS: frozenset[str] = frozenset(
    {"jobs.ashbyhq.com", "boards.greenhouse.io", "job-boards.greenhouse.io", "jobs.lever.co"}
)
_EXTRA_MEGACORP_DOMAINS: frozenset[str] = frozenset(
    {
        "amazon.com", "walmart.com", "target.com", "costco.com", "chewy.com",
        "petco.com", "petsmart.com", "cvs.com", "walgreens.com", "sephora.com",
        "ulta.com", "etsy.com", "ebay.com", "temu.com", "shein.com", "aliexpress.com",
        "google.com", "apple.com", "microsoft.com", "meta.com", "facebook.com",
        "instagram.com", "tiktok.com", "bytedance.com", "youtube.com", "netflix.com",
        "spotify.com", "duolingo.com", "openai.com", "adobe.com", "salesforce.com",
        "hubspot.com", "shopify.com", "stripe.com", "paypal.com", "uber.com",
        "airbnb.com", "nike.com", "adidas.com", "pg.com", "nestle.com", "mars.com",
        "unilever.com", "loreal.com", "pfizer.com", "abbvie.com", "lilly.com",
        "novonordisk.com", "kaplan.com", "coursera.org", "pearson.com", "gnc.com",
        "iherb.com", "vitacost.com", "hims.com", "ro.co",
        "tp-link.com", "tapo.com",
    }
)
_EXTRA_MEGACORP_NAMES_RE = re.compile(
    r"\b(?:google|meta|facebook|instagram|bytedance|tiktok|microsoft|apple|netflix|"
    r"spotify|duolingo|openai|anthropic|amazon|walmart|target|costco|chewy|petco|"
    r"petsmart|cvs|walgreens|sephora|ulta|nestle|mars|unilever|loreal|pfizer|"
    r"abbvie|eli\s+lilly|novo\s+nordisk|procter\s*&\s*gamble|johnson\s*&\s*johnson|"
    r"kaplan|coursera|pearson|match\s+group|tinder|bumble|hinge|calm|headspace|"
    r"noom|peloton|strava|canva|adobe|disney|warner|sony|electronic\s+arts|roblox|"
    r"tp-?link|tapo)\b",
    re.IGNORECASE,
)
_SUPPORT_LOCALPART_RE = re.compile(r"^(?:support|info|help|hello|contact|sales|admin|noreply|no-reply|privacy|legal)@", re.I)
_HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
}
_FORBIDDEN_OUT_PREFIXES = (Path("/opt/crmtg"),)
_FORBIDDEN_OUT_PARTS = ("sessions",)
_VERIFIED_VALID_STATUSES = frozenset({"valid", "deliverable", "ok"})
_VERIFIED_BB_STATUSES = frozenset(
    {"catchall_verified", "catchall_verified_bb", "catch_all_verified", "bb_verified", "catchall_valid"}
)
_ACTIVE_TIERS = frozenset({"HOT_ACTIVE", "ACTIVE", "HOT_7D", "ACTIVE_30D"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
        return num if num == num else default
    except (TypeError, ValueError):
        return default


def _md_cell(text: Any, limit: int = 160) -> str:
    clean = re.sub(r"\s+", " ", str(text or "")).replace("|", "\\|").strip()
    if len(clean) > limit:
        return clean[: limit - 1].rstrip() + "…"
    return clean or "—"


def _validate_out_dir(out_dir: Path) -> Path:
    resolved = out_dir.resolve()
    for prefix in _FORBIDDEN_OUT_PREFIXES:
        try:
            resolved.relative_to(prefix.resolve())
        except ValueError:
            continue
        raise ValueError(f"Refusing to write Canary-10 outputs inside prod path: {resolved}")
    if resolved.name in _FORBIDDEN_OUT_PARTS or (resolved / "crm.db").exists():
        raise ValueError(f"Refusing to write Canary-10 outputs inside prod/sessions dir: {resolved}")
    return resolved


def probe_treg_balance(*, timeout: int = 15, runner: Callable[..., Any] | None = None) -> float | None:
    """Query live `treg balance` CLI without mutating any state."""
    binary = treg_bin() or "treg"
    exec_fn = runner or subprocess.run
    try:
        proc = exec_fn([binary, "balance"], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    return parse_treg_balance_output(getattr(proc, "stdout", "") or "")


@dataclass
class SpendGuard:
    """Hard running USD budget ceiling around `treg.call_with_cost`."""

    max_budget_usd: float
    spent_usd: float = 0.0
    calls: int = 0
    blocked_calls: int = 0
    halted: bool = False
    ledger: list[dict[str, Any]] = field(default_factory=list)
    real_balance_checks: list[dict[str, Any]] = field(default_factory=list)
    _underlying_call: Callable[..., tuple[int | None, dict[str, Any] | None, float]] = treg_call_with_cost

    @property
    def remaining_usd(self) -> float:
        return max(0.0, round(self.max_budget_usd - self.spent_usd, 6))

    def sync_live_balance(
        self,
        balance_before_usd: float | None,
        live_balance_usd: float | None,
        *,
        safety_cushion_usd: float = 0.15,
    ) -> float | None:
        if (
            balance_before_usd is None
            or live_balance_usd is None
            or isinstance(balance_before_usd, bool)
            or isinstance(live_balance_usd, bool)
            or not math.isfinite(float(balance_before_usd))
            or not math.isfinite(float(live_balance_usd))
        ):
            return None
        real_delta = max(0.0, round(float(balance_before_usd) - float(live_balance_usd), 6))
        self.spent_usd = max(self.spent_usd, real_delta)
        cushion = min(max(0.0, float(safety_cushion_usd)), round(self.max_budget_usd * 0.2, 6))
        if real_delta >= self.max_budget_usd - cushion - 1e-9:
            self.halted = True
            logger.warning(
                "Real-balance stop triggered: before=$%.4f live=$%.4f delta=$%.4f cap=$%.4f (cushion=$%.4f)",
                float(balance_before_usd),
                float(live_balance_usd),
                real_delta,
                self.max_budget_usd,
                cushion,
            )
        self.real_balance_checks.append(
            {
                "ts": _utc_now(),
                "live_balance_usd": round(float(live_balance_usd), 6),
                "real_delta_usd": real_delta,
                "halted": self.halted,
            }
        )
        return real_delta

    def _estimate_cost(self, endpoint: str) -> float:
        low = str(endpoint or "").strip().lower()
        if low.startswith("apollo.people.search") or low.startswith("hlrlookup.people.phone.validate"):
            return 0.0
        if low.startswith("hlrlookup.people.phone.network"):
            return 0.0033
        if low.startswith("treg.people.phone.find"):
            return 0.005
        if low.startswith("trestleiq.people.contact.verify"):
            return 0.03
        if low.startswith("trestleiq.people.phone.verify"):
            return 0.015
        if low.startswith("anyapi.x.search"):
            return 0.0004
        if low.startswith("treg.linkedin."):
            return 0.001
        if low.startswith("serper."):
            return 0.001
        if low.startswith("blitzapi."):
            return 0.001
        if low.startswith("treg.meta-ads.library.advertiser"):
            return 0.0012
        if low.startswith("treg.meta-ads.library.search"):
            return 0.0015
        if low.startswith("millionverifier."):
            return 0.0018
        if low.startswith("filtrat."):
            return 0.0009
        if low.startswith("treg.people.email.find"):
            return 0.001
        if low.startswith("bounceban."):
            return 0.004
        if low.startswith("findymail."):
            return 0.02
        if low.startswith("apollo.people.bulk_enrich"):
            return 0.026
        return 0.005

    def call_with_cost(
        self,
        endpoint: str,
        *,
        method: str | None = None,
        data: dict[str, Any] | list[Any] | None = None,
        query: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: int = 60,
    ) -> tuple[int | None, dict[str, Any] | None, float]:
        est = self._estimate_cost(endpoint)
        if est > 0.0 and (self.halted or self.spent_usd + est > self.max_budget_usd + 1e-9):
            self.blocked_calls += 1
            if self.remaining_usd < 0.001:
                self.halted = True
            return None, None, 0.0
        call_headers = dict(headers or {})
        if est > 0.0 and endpoint.startswith("treg.") and "X-Treg-Route-Max-Cost" not in call_headers:
            cap_hdr = min(0.05, max(0.001, self.remaining_usd))
            call_headers["X-Treg-Route-Max-Cost"] = f"{cap_hdr:.4f}"
        status, body, cost = self._underlying_call(
            endpoint,
            method=method,
            data=data,
            query=query,
            headers=call_headers or None,
            timeout=timeout,
        )
        settled = max(0.0, _safe_float(cost, 0.0))
        self.calls += 1
        self.spent_usd = round(self.spent_usd + settled, 6)
        self.ledger.append(
            {
                "ts": _utc_now(),
                "endpoint": endpoint,
                "status": status,
                "cost_usd": settled,
                "total_spent_usd": self.spent_usd,
            }
        )
        if self.spent_usd >= self.max_budget_usd - 1e-9:
            self.halted = True
        return status, body, settled


def _norm_candidate_domain(url_or_dom: str) -> str:
    dom = root_company_domain(url_or_dom) or domain_of(url_or_dom)
    clean = (dom or "").strip().lower().removeprefix("www.")
    if not clean or clean in _THIRD_PARTY_LANDER_DOMAINS or any(
        clean.endswith("." + d) for d in _THIRD_PARTY_LANDER_DOMAINS
    ):
        return ""
    return clean


def _is_excluded_megacorp(name: str, domain: str, *, genre: str = "", rating_count: int = 0) -> bool:
    if genre and genre not in VEIN_A_ALLOWED_GENRES:
        return True
    clean_dom = (domain or "").strip().lower().removeprefix("www.")
    if clean_dom in _THIRD_PARTY_LANDER_DOMAINS or any(
        clean_dom.endswith("." + d) for d in _THIRD_PARTY_LANDER_DOMAINS
    ):
        return True
    if clean_dom in _EXTRA_MEGACORP_DOMAINS or any(
        clean_dom.endswith("." + d) for d in _EXTRA_MEGACORP_DOMAINS
    ):
        return True
    if _EXTRA_MEGACORP_NAMES_RE.search(f"{name} {clean_dom}"):
        return True
    if is_megacorp_app(developer=name, app_name=name, domain=clean_dom, rating_count=0):
        return True
    if rating_count and rating_count > 200_000:
        return True
    return False


def _http_get_json(url: str, *, timeout: int = 12) -> Any:
    resp = requests.get(url, headers=_HTTP_HEADERS, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def discover_vein_a_apps(
    *,
    max_candidates: int = 12,
    http_get_json_fn: Callable[[str], Any] = _http_get_json,
) -> list[dict[str, Any]]:
    """Vein A: Free US Top-Grossing iOS apps (Staia lookalikes), excluding games & megacorps."""
    app_ids: list[str] = []
    for rss_url in APPLE_RSS_URLS:
        try:
            feed_data = http_get_json_fn(rss_url)
        except Exception as exc:
            logger.warning("Apple RSS fetch failed (%s): %s", rss_url, exc)
            continue
        if not isinstance(feed_data, dict):
            continue
        feed = feed_data.get("feed") or {}
        # Support both legacy iTunes RSS (`feed.entry`) and v2 (`feed.results`).
        entries = feed.get("entry") or []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            cat_label = str(((entry.get("category") or {}).get("attributes") or {}).get("label") or "")
            if cat_label.lower() == "games":
                continue
            aid = str(((entry.get("id") or {}).get("attributes") or {}).get("im:id") or "").strip()
            if aid.isdigit() and aid not in app_ids:
                app_ids.append(aid)
        results = feed.get("results") or []
        for item in results:
            if not isinstance(item, dict):
                continue
            genres = [str(g.get("name") or "") for g in (item.get("genres") or []) if isinstance(g, dict)]
            if any(g.lower() == "games" for g in genres):
                continue
            aid = str(item.get("id") or "").strip()
            if aid.isdigit() and aid not in app_ids:
                app_ids.append(aid)
        if not entries and results:
            break
    if not app_ids:
        return []

    candidates: list[dict[str, Any]] = []
    seen_domains: set[str] = set()
    for start in range(0, len(app_ids), 50):
        batch = ",".join(app_ids[start : start + 50])
        try:
            lookup = http_get_json_fn(f"{APPLE_LOOKUP_URL}?id={batch}&country=us")
        except Exception as exc:
            logger.warning("iTunes lookup failed: %s", exc)
            continue
        for row in (lookup or {}).get("results") or []:
            if not isinstance(row, dict):
                continue
            genre = str(row.get("primaryGenreName") or "").strip()
            if genre not in VEIN_A_ALLOWED_GENRES:
                continue
            name = str(row.get("trackName") or row.get("sellerName") or "").strip()
            seller_name = str(row.get("sellerName") or name).strip()
            seller_url = str(row.get("sellerUrl") or "").strip()
            dom = _norm_candidate_domain(seller_url)
            rating_count = int(row.get("userRatingCount") or 0)
            if not dom or dom in seen_domains:
                continue
            if rating_count < 150 or rating_count > 200_000:
                continue
            if _is_excluded_megacorp(f"{name} {seller_name}", dom, genre=genre, rating_count=rating_count):
                continue
            seen_domains.add(dom)
            candidates.append(
                {
                    "vein": "A_app_store",
                    "company_name": name,
                    "developer": seller_name,
                    "domain": dom,
                    "vertical": genre,
                    "geo": "US",
                    "source": "apple_top_grossing_rss",
                    "app_id": str(row.get("trackId") or ""),
                    "page_id": "",
                    "seed_signal": f"US Top-Grossing {genre} ({rating_count} ratings)",
                }
            )
            if len(candidates) >= max_candidates:
                return candidates
    return candidates


def _extract_ad_rows(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    for container in (payload, payload.get("output"), payload.get("raw"), payload.get("data")):
        if isinstance(container, dict):
            for key in ("ads", "results", "data", "items"):
                val = container.get(key)
                if isinstance(val, list):
                    return [x for x in val if isinstance(x, dict)]
    return []


def _extract_url_from_ad(ad: Mapping[str, Any]) -> str:
    for key in ("link_url", "landing_url", "url", "website", "destination_url", "page_url"):
        raw = str(ad.get(key) or "").strip()
        if raw.startswith(("http://", "https://")) and domain_of(raw):
            return raw
    snap = ad.get("snapshot")
    if isinstance(snap, Mapping):
        for key in ("link_url", "cta_url"):
            raw = str(snap.get(key) or "").strip()
            if raw.startswith(("http://", "https://")) and domain_of(raw):
                return raw
        for card in snap.get("cards") or []:
            if isinstance(card, Mapping):
                raw = str(card.get("link_url") or "").strip()
                if raw.startswith(("http://", "https://")) and domain_of(raw):
                    return raw
    return ""


def discover_vein_b_meta_ads(
    spend_guard: SpendGuard,
    *,
    queries: Iterable[str] = VEIN_B_META_QUERIES,
    max_candidates: int = 12,
    exclude_domains: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Vein B: US D2C Pet / Wellness / Hardware / Exam Prep via `treg.meta-ads.library.search`."""
    candidates: list[dict[str, Any]] = []
    seen_domains: set[str] = set(exclude_domains or set())
    for query in queries:
        if len(candidates) >= max_candidates or spend_guard.halted:
            break
        status, body, _cost = spend_guard.call_with_cost(
            "treg.meta-ads.library.search",
            method="POST",
            data={"q": query, "country": "US"},
            timeout=45,
        )
        if status is None or status >= 400 or not body:
            continue
        for ad in _extract_ad_rows(body):
            raw_url = _extract_url_from_ad(ad)
            dom = _norm_candidate_domain(raw_url)
            if not dom or dom in seen_domains:
                continue
            page_name = str(ad.get("page_name") or ad.get("advertiser_name") or ad.get("advertiser") or "").strip()
            if not page_name:
                snap = ad.get("snapshot")
                if isinstance(snap, Mapping):
                    page_name = str(snap.get("page_name") or "").strip()
            company_name = page_name or dom.split(".")[0].replace("-", " ").title()
            if _is_excluded_megacorp(company_name, dom):
                continue
            page_id = str(ad.get("page_id") or ad.get("advertiser_id") or "").strip()
            seen_domains.add(dom)
            candidates.append(
                {
                    "vein": "B_meta_ads",
                    "company_name": company_name,
                    "developer": "",
                    "domain": dom,
                    "vertical": query,
                    "geo": "US",
                    "source": "meta_ads_library",
                    "app_id": "",
                    "page_id": page_id,
                    "seed_signal": f"Active Meta Ad match for '{query}'",
                }
            )
            if len(candidates) >= max_candidates:
                break
    return candidates


UK_APPLE_RSS_URLS: tuple[str, ...] = (
    "https://itunes.apple.com/gb/rss/topgrossingapplications/genre=6012/limit=30/json",  # Lifestyle
    "https://itunes.apple.com/gb/rss/topgrossingapplications/genre=6013/limit=30/json",  # Health & Fitness
    "https://itunes.apple.com/gb/rss/topgrossingapplications/genre=6007/limit=30/json",  # Productivity
    "https://itunes.apple.com/gb/rss/topgrossingapplications/genre=6017/limit=30/json",  # Education
)
UK_META_QUERIES: tuple[str, ...] = (
    "dog joint chews",
    "menopause supplement",
    "collagen peptides",
    "habit tracker app",
)


def discover_vein_d_intl_to_us(
    spend_guard: SpendGuard,
    *,
    max_candidates: int = 12,
    exclude_domains: set[str] | None = None,
    http_get_json_fn: Callable[[str], Any] = _http_get_json,
) -> list[dict[str, Any]]:
    """Track 2 (Vein D): UK/EU English consumer apps & D2C brands (high WA/TG reach)."""
    candidates: list[dict[str, Any]] = []
    seen_domains: set[str] = set(exclude_domains or set())

    app_ids: list[str] = []
    for rss_url in UK_APPLE_RSS_URLS:
        try:
            feed_data = http_get_json_fn(rss_url)
        except Exception as exc:
            logger.warning("UK Apple RSS fetch failed (%s): %s", rss_url, exc)
            continue
        if not isinstance(feed_data, dict):
            continue
        entries = (feed_data.get("feed") or {}).get("entry") or []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            cat_label = str(((entry.get("category") or {}).get("attributes") or {}).get("label") or "")
            if cat_label.lower() == "games":
                continue
            aid = str(((entry.get("id") or {}).get("attributes") or {}).get("im:id") or "").strip()
            if aid.isdigit() and aid not in app_ids:
                app_ids.append(aid)

    app_cap = max(1, (max_candidates * 2) // 3)
    for start in range(0, len(app_ids), 50):
        if len(candidates) >= app_cap:
            break
        batch = ",".join(app_ids[start : start + 50])
        try:
            lookup = http_get_json_fn(f"{APPLE_LOOKUP_URL}?id={batch}&country=gb")
        except Exception as exc:
            logger.warning("UK iTunes lookup failed: %s", exc)
            continue
        for row in (lookup or {}).get("results") or []:
            if not isinstance(row, dict):
                continue
            genre = str(row.get("primaryGenreName") or "").strip()
            if genre not in VEIN_A_ALLOWED_GENRES:
                continue
            name = str(row.get("trackName") or row.get("sellerName") or "").strip()
            seller_name = str(row.get("sellerName") or name).strip()
            dom = _norm_candidate_domain(str(row.get("sellerUrl") or "").strip())
            rating_count = int(row.get("userRatingCount") or 0)
            if not dom or dom in seen_domains or rating_count < 100 or rating_count > 200_000:
                continue
            if _is_excluded_megacorp(f"{name} {seller_name}", dom, genre=genre, rating_count=rating_count):
                continue
            seen_domains.add(dom)
            candidates.append(
                {
                    "vein": "D_intl_to_us_app",
                    "company_name": name,
                    "developer": seller_name,
                    "domain": dom,
                    "vertical": genre,
                    "geo": "GB/EU",
                    "source": "apple_top_grossing_gb",
                    "app_id": str(row.get("trackId") or ""),
                    "page_id": "",
                    "seed_signal": f"UK Top-Grossing {genre} ({rating_count} ratings)",
                }
            )
            if len(candidates) >= app_cap:
                break

    for query in UK_META_QUERIES:
        if len(candidates) >= max_candidates or spend_guard.halted:
            break
        status, body, _cost = spend_guard.call_with_cost(
            "treg.meta-ads.library.search",
            method="POST",
            data={"q": query, "country": "GB"},
            timeout=45,
        )
        if status is None or status >= 400 or not body:
            continue
        for ad in _extract_ad_rows(body):
            raw_url = _extract_url_from_ad(ad)
            dom = _norm_candidate_domain(raw_url)
            if not dom or dom in seen_domains:
                continue
            page_name = str(ad.get("page_name") or ad.get("advertiser_name") or ad.get("advertiser") or "").strip()
            if not page_name:
                snap = ad.get("snapshot")
                if isinstance(snap, Mapping):
                    page_name = str(snap.get("page_name") or "").strip()
            company_name = page_name or dom.split(".")[0].replace("-", " ").title()
            if _is_excluded_megacorp(company_name, dom):
                continue
            seen_domains.add(dom)
            candidates.append(
                {
                    "vein": "D_intl_to_us_meta",
                    "company_name": company_name,
                    "developer": "",
                    "domain": dom,
                    "vertical": query,
                    "geo": "GB/EU",
                    "source": "meta_ads_library_gb",
                    "app_id": "",
                    "page_id": str(ad.get("page_id") or ad.get("advertiser_id") or "").strip(),
                    "seed_signal": f"Active UK Meta Ad match for '{query}'",
                }
            )
            if len(candidates) >= max_candidates:
                break
    return candidates


def _resolve_company_from_ats_url(
    ats_url: str,
    title: str,
    *,
    http_get_fn: Callable[[str], str] | None = None,
) -> tuple[str, str]:
    parsed = urlparse(ats_url)
    host = (parsed.hostname or "").lower()
    if host not in _ATS_HOSTS:
        return "", ""
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return "", ""
    slug = parts[0].strip().lower()
    if slug in {"jobs", "embed", "api", "v1"}:
        return "", ""
    company_name = slug.replace("-", " ").replace("_", " ").title()
    if " - " in title:
        tail = title.split(" - ")[-1].strip()
        if 2 <= len(tail) <= 40 and "greenhouse" not in tail.lower() and "lever" not in tail.lower() and "ashby" not in tail.lower():
            company_name = tail
    if http_get_fn is None:
        return company_name, ""
    board_url = f"https://{host}/{slug}"
    try:
        html = http_get_fn(board_url)
    except Exception:
        return company_name, ""
    for match in re.finditer(r'href=["\'](https?://[^"\'\s>]+)["\']', html or "", re.I):
        dom = _norm_candidate_domain(match.group(1))
        if dom and dom not in _ATS_HOSTS and not any(
            bad in dom for bad in ("greenhouse.io", "lever.co", "ashbyhq.com", "ashbyprd.com", "schema.org", "w3.org", "sentry.io")
        ):
            return company_name, dom
    return company_name, ""


def discover_vein_c_ats_hirers(
    spend_guard: SpendGuard,
    *,
    queries: Iterable[str] = VEIN_C_ATS_QUERIES,
    max_candidates: int = 8,
    exclude_domains: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Vein C: Public ATS UGC/Growth hirers via `serper.web.search`."""
    candidates: list[dict[str, Any]] = []
    seen_domains: set[str] = set(exclude_domains or set())

    def _fetch_text(url: str) -> str:
        resp = requests.get(url, headers=_HTTP_HEADERS, timeout=8)
        if resp.status_code >= 400:
            return ""
        return resp.text[:250_000]

    for query in queries:
        if len(candidates) >= max_candidates or spend_guard.halted:
            break
        status, body, _cost = spend_guard.call_with_cost(
            "serper.web.search",
            method="POST",
            data={"q": query, "gl": "us", "hl": "en"},
            timeout=30,
        )
        if status is None or status >= 400 or not body:
            continue
        organic = body.get("organic") or ((body.get("output") or {}).get("organic") if isinstance(body.get("output"), dict) else []) or []
        for item in organic:
            if not isinstance(item, dict):
                continue
            link = str(item.get("link") or "").strip()
            title = str(item.get("title") or "").strip()
            company_name, dom = _resolve_company_from_ats_url(link, title, http_get_fn=_fetch_text)
            if not dom or dom in seen_domains:
                continue
            if _is_excluded_megacorp(company_name, dom):
                continue
            seen_domains.add(dom)
            candidates.append(
                {
                    "vein": "C_ats_hiring",
                    "company_name": company_name,
                    "developer": "",
                    "domain": dom,
                    "vertical": "ATS UGC/Growth Hiring",
                    "geo": "US",
                    "source": "public_ats_serper",
                    "app_id": "",
                    "page_id": "",
                    "seed_signal": f"Hiring: {title[:90]}",
                }
            )
            if len(candidates) >= max_candidates:
                break
    return candidates


def _interleave_veins(vein_lists: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    max_len = max((len(lst) for lst in vein_lists), default=0)
    seen: set[str] = set()
    for idx in range(max_len):
        for lst in vein_lists:
            if idx < len(lst):
                item = lst[idx]
                dom = str(item.get("domain") or "").lower()
                if dom and dom not in seen:
                    seen.add(dom)
                    merged.append(item)
    return merged


def _extract_dm_contacts(dm: Mapping[str, Any]) -> dict[str, Any]:
    contacts = dm.get("contacts")
    return dict(contacts) if isinstance(contacts, Mapping) else {}


def _is_verified_non_generic_email(email: str, status: str) -> tuple[bool, bool]:
    if not email or _SUPPORT_LOCALPART_RE.match(email):
        return False, False
    st = str(status or "").strip().lower()
    if st in _VERIFIED_VALID_STATUSES:
        return True, False
    if st in _VERIFIED_BB_STATUSES:
        return False, True
    return False, False


def _dm_tg_username(dm: Mapping[str, Any], contacts: Mapping[str, Any]) -> str:
    tg_probe = contacts.get("tg_probe") if isinstance(contacts.get("tg_probe"), Mapping) else {}
    raw = str(contacts.get("tg") or tg_probe.get("tg_username") or dm.get("username") or "").strip()
    if not raw:
        return ""
    return raw if raw.startswith("@") else f"@{raw}"


def _dm_organic_gap_text(comp: Mapping[str, Any]) -> str:
    fresh = comp.get("freshness") or {}
    gap_raw = fresh.get("organic_gap")
    if isinstance(gap_raw, Mapping):
        return str(gap_raw.get("note") or gap_raw.get("organic_gap_note") or "").strip()
    return str(gap_raw or "").strip()


def _dm_budget_proof_text(comp: Mapping[str, Any]) -> str:
    fresh = comp.get("freshness") or {}
    return str(fresh.get("budget_proof") or "; ".join(fresh.get("freshness_reasons") or [])).strip()


def _format_dm_cell(dm: Mapping[str, Any] | None) -> str:
    if not dm:
        return "—"
    name = str(dm.get("name") or "").strip() or "Unknown"
    role = str(dm.get("role") or dm.get("title") or "").strip() or "DM"
    act = dm.get("activity") if isinstance(dm.get("activity"), Mapping) else {}
    score = act.get("online_score", dm.get("online_score"))
    tier = act.get("online_tier") or act.get("tier") or dm.get("online_tier") or "—"
    contacts = _extract_dm_contacts(dm)
    ch_parts: list[str] = []
    phone_e164 = str(contacts.get("phone_e164") or "").strip()
    if phone_e164:
        ch_parts.append(f"Phone:{phone_e164}")
    tg_user = _dm_tg_username(dm, contacts)
    if tg_user:
        ch_parts.append(f"TG:{tg_user}")
    ig_val = str(contacts.get("ig") or "").strip()
    if ig_val:
        ch_parts.append(f"IG:{ig_val}")
    x_val = str(contacts.get("x") or dm.get("founder_x") or "").strip()
    if x_val:
        ch_parts.append(f"X:{x_val}")
    email = str(contacts.get("email") or dm.get("work_email") or dm.get("email") or "").strip()
    email_st = str(contacts.get("email_verif_status") or dm.get("email_verif_status") or "").strip()
    if email:
        ch_parts.append(f"Email({email_st or 'unverified'})")
    if contacts.get("linkedin") or dm.get("founder_linkedin"):
        ch_parts.append("LI")
    online_str = f"{tier}" + (f" ({score})" if score is not None else "")
    return _md_cell(f"{name} — {role} | {online_str} | {', '.join(ch_parts) or 'no channels'}", limit=360)


_CONTACTS_CSV_FIELDS: tuple[str, ...] = (
    "company_name",
    "domain",
    "vein",
    "vertical",
    "track",
    "budget_proof",
    "organic_gap",
    "dm_name",
    "dm_role",
    "role_class",
    "online_tier",
    "online_score",
    "best_channel",
    "phone_e164",
    "phone_is_mobile",
    "phone_carrier",
    "trestle_name_match",
    "trestle_activity_score",
    "trestle_grade",
    "trestle_line_type",
    "wa_status",
    "tg_username",
    "tg_probe_status",
    "tg_last_seen",
    "tg_first_name",
    "tg_name_match",
    "tg_usable",
    "tg_reject_reason",
    "ig_handle",
    "x_handle",
    "linkedin_url",
    "email",
    "email_status",
)


def _classify_dm_track(contacts: Mapping[str, Any]) -> str:
    wa = contacts.get("whatsapp_verif") if isinstance(contacts.get("whatsapp_verif"), Mapping) else {}
    tg_probe = contacts.get("tg_probe") if isinstance(contacts.get("tg_probe"), Mapping) else {}
    phone = str(contacts.get("phone_e164") or wa.get("phone_e164") or "").strip()
    is_mob = wa.get("is_mobile") is True and not wa.get("is_support_rejected")
    if tg_probe.get("tg_usable") is True:
        return "track_2_intl_wa_tg"
    if phone and is_mob:
        if phone.startswith("+1"):
            return "track_1_us_imessage_call"
        return "track_2_intl_wa_tg"
    return ""


def _extract_contact_row(comp: Mapping[str, Any], dm: Mapping[str, Any]) -> dict[str, Any]:
    contacts = _extract_dm_contacts(dm)
    wa = contacts.get("whatsapp_verif") if isinstance(contacts.get("whatsapp_verif"), Mapping) else {}
    tg_probe = contacts.get("tg_probe") if isinstance(contacts.get("tg_probe"), Mapping) else {}
    act = dm.get("activity") if isinstance(dm.get("activity"), Mapping) else {}
    phone_e164 = str(contacts.get("phone_e164") or wa.get("phone_e164") or "").strip()
    carrier = str(wa.get("current_carrier_name") or wa.get("carrier_name") or "").strip()
    is_mobile = wa.get("is_mobile") if wa else ""
    if wa.get("is_support_rejected"):
        is_mobile = False
    return {
        "company_name": str(comp.get("company_name") or "").strip(),
        "domain": str(comp.get("domain") or "").strip(),
        "vein": str(comp.get("vein") or "").strip(),
        "vertical": str(comp.get("vertical") or "").strip(),
        "track": _classify_dm_track(contacts),
        "budget_proof": _dm_budget_proof_text(comp),
        "organic_gap": _dm_organic_gap_text(comp),
        "dm_name": str(dm.get("name") or "").strip(),
        "dm_role": str(dm.get("role") or dm.get("title") or "").strip(),
        "role_class": str(dm.get("role_class") or "").strip(),
        "online_tier": str(act.get("online_tier") or act.get("tier") or dm.get("online_tier") or "").strip(),
        "online_score": act.get("online_score", dm.get("online_score", "")),
        "best_channel": str(act.get("best_channel") or dm.get("best_channel") or "").strip(),
        "phone_e164": phone_e164,
        "phone_is_mobile": "" if is_mobile == "" else str(bool(is_mobile)),
        "phone_carrier": carrier,
        "trestle_name_match": "" if wa.get("trestle_name_match") is None else str(bool(wa.get("trestle_name_match"))),
        "trestle_activity_score": "" if wa.get("trestle_activity_score") is None else str(wa.get("trestle_activity_score")),
        "trestle_grade": str(wa.get("trestle_grade") or "").strip(),
        "trestle_line_type": str(wa.get("trestle_line_type") or "").strip(),
        "wa_status": str(wa.get("wa_check_status") or "").strip(),
        "tg_username": _dm_tg_username(dm, contacts),
        "tg_probe_status": str(tg_probe.get("status") or "").strip(),
        "tg_last_seen": str(tg_probe.get("tg_last_seen_bucket") or "").strip(),
        "tg_first_name": str(tg_probe.get("tg_first_name") or "").strip(),
        "tg_name_match": "" if tg_probe.get("tg_name_match") is None else str(bool(tg_probe.get("tg_name_match"))),
        "tg_usable": "" if tg_probe.get("tg_usable") is None else str(bool(tg_probe.get("tg_usable"))),
        "tg_reject_reason": str(tg_probe.get("tg_reject_reason") or "").strip(),
        "ig_handle": str(contacts.get("ig") or "").strip(),
        "x_handle": str(contacts.get("x") or dm.get("founder_x") or "").strip(),
        "linkedin_url": str(contacts.get("linkedin") or dm.get("founder_linkedin") or "").strip(),
        "email": str(contacts.get("email") or dm.get("work_email") or dm.get("email") or "").strip(),
        "email_status": str(contacts.get("email_verif_status") or dm.get("email_verif_status") or "").strip(),
    }


def _write_contacts_csv(
    csv_path: Path,
    companies: list[dict[str, Any]],
    partial_hits: list[dict[str, Any]] | None = None,
) -> int:
    rows: list[dict[str, Any]] = []
    for comp in companies:
        for dm in comp.get("decision_makers") or []:
            if isinstance(dm, Mapping):
                rows.append(_extract_contact_row(comp, dm))
    for comp in partial_hits or []:
        for dm in comp.get("decision_makers") or []:
            if isinstance(dm, Mapping):
                rows.append(_extract_contact_row(comp, dm))
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=_CONTACTS_CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def _format_phone_verdict(dms: list[dict[str, Any]]) -> str:
    verdicts: list[str] = []
    for dm in dms:
        contacts = _extract_dm_contacts(dm)
        wa = contacts.get("whatsapp_verif")
        if not isinstance(wa, Mapping):
            continue
        phone = str(wa.get("phone_e164") or contacts.get("phone_e164") or "").strip()
        if not phone:
            continue
        carrier = str(wa.get("carrier_type") or "unknown").strip()
        if wa.get("is_support_rejected"):
            verdicts.append(f"REJECT(support:{phone})")
        elif wa.get("is_mobile") is True:
            wa_st = str(wa.get("wa_check_status") or "pending_wa_probe").strip()
            verdicts.append(f"MOBILE({wa_st})")
        else:
            verdicts.append(f"REJECT({carrier})")
    return _md_cell("; ".join(verdicts) if verdicts else "no phone found", limit=160)


def _render_canary10_markdown(payload: Mapping[str, Any]) -> str:
    funnel = payload.get("funnel") or {}
    companies = payload.get("companies") or []
    partial_hits = payload.get("partial_phone_hits") or []
    bal_before = payload.get("balance_before_usd")
    bal_after = payload.get("balance_after_usd")
    bal_before_s = f"${bal_before:.4f}" if isinstance(bal_before, (int, float)) else "n/a"
    bal_after_s = f"${bal_after:.4f}" if isinstance(bal_after, (int, float)) else "n/a"
    tracked_s = f"${_safe_float(payload.get('tracked_spend_usd')):.4f}"
    delta_val = payload.get("balance_delta_usd")
    delta_s = f"${delta_val:.4f}" if isinstance(delta_val, (int, float)) else "n/a"
    real_checks = payload.get("real_balance_checks") or []

    lines = [
        "# Canary-10 Leadgen Report (Read-Only, Zero Outreach)",
        "",
        f"- **Timestamp (UTC):** `{payload.get('generated_at')}`",
        f"- **Mode:** `{'dry-run-discovery' if payload.get('dry_run_discovery') else 'live-canary'}` | **Hard Budget Cap:** `${_safe_float(payload.get('max_budget_usd')):.2f}` | **Budget Halted:** `{payload.get('budget_halted')}`",
        f"- **treg balance before:** `{bal_before_s}` | **treg balance after:** `{bal_after_s}` | **Delta:** `{delta_s}` | **Tracked spend:** `{tracked_s}` | **Live balance checkpoints:** `{len(real_checks)}`",
        "",
        "## Воронка (Funnel)",
        "",
        f"- `candidates_raw`: **{funnel.get('candidates_raw', 0)}**",
        f"- `fresh_passed`: **{funnel.get('fresh_passed', 0)}**",
        f"- `qualified_companies`: **{funnel.get('qualified_companies', 0)}**",
        f"- `total_dms`: **{funnel.get('total_dms', 0)}**",
        f"- `verified_emails`: **{funnel.get('verified_emails', 0)}**",
        f"- `catchall_bb_verified`: **{funnel.get('catchall_bb_verified', 0)}**",
        f"- `active_online_dms`: **{funnel.get('active_online_dms', 0)}**",
        f"- `hlr_mobile_phones`: **{funnel.get('hlr_mobile_phones', 0)}**",
        f"- `rejected_non_mobile_phones`: **{funnel.get('rejected_non_mobile_phones', 0)}**",
        f"- `tg_phone_hits`: **{funnel.get('tg_phone_hits', 0)}** | `tg_usable_hits`: **{funnel.get('tg_usable_hits', 0)}** | `tg_rejected_stale_or_mismatch`: **{funnel.get('tg_rejected_stale_or_mismatch', 0)}**",
        f"- `trestle_verified_mobiles`: **{funnel.get('trestle_verified_mobiles', 0)}** | `trestle_rejected_mismatch`: **{funnel.get('trestle_rejected_mismatch', 0)}** | `ig_x_handles_found`: **{funnel.get('ig_x_handles_found', 0)}**",
        f"- **Pipeline Mode:** `{payload.get('mode', 'phone-first')}` | **Contacts CSV:** `{payload.get('contacts_csv', '')}`",
        "",
        "## Отобранные компании",
        "",
        "| # | Ниша / Компания | Бюджет и Свежесть | Organic Gap | DM #1 (Имя / Роль / Онлайн / Каналы) | DM #2 (Имя / Роль / Онлайн / Каналы) | Verified Mobile / WA вердикт | Cost USD |",
        "|---|---|---|---|---|---|---|---|",
    ]
    if not companies:
        lines.append("| — | Нет компаний в текущем прогоне | — | — | — | — | — | $0.0000 |")
    for idx, comp in enumerate(companies, 1):
        dms = comp.get("decision_makers") or []
        dm1 = dms[0] if len(dms) >= 1 else None
        dm2 = dms[1] if len(dms) >= 2 else None
        niche_cell = _md_cell(f"{comp.get('company_name')} ({comp.get('domain')}) — {comp.get('vertical')} [{comp.get('vein')}]", 180)
        budget_cell = _md_cell(_dm_budget_proof_text(comp), 200)
        gap_cell = _md_cell(_dm_organic_gap_text(comp), 180)
        cost_cell = f"${_safe_float(comp.get('cost_usd')):.4f}"
        lines.append(
            f"| {idx} | {niche_cell} | {budget_cell} | {gap_cell} | "
            f"{_format_dm_cell(dm1)} | {_format_dm_cell(dm2)} | {_format_phone_verdict(dms)} | {cost_cell} |"
        )
    lines += [
        "",
        "## Все найденные контакты ЛПР (Mobile / TG / IG / X)",
        "",
        "| Track | Компания | Domain | DM | Роль | Mobile (E.164) | Trestle / Carrier | TG (<=14д + имя) | IG | X | LinkedIn | Organic Gap |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    contact_rows: list[dict[str, Any]] = []
    for comp in list(companies) + list(partial_hits):
        for dm in comp.get("decision_makers") or []:
            if not isinstance(dm, Mapping):
                continue
            row = _extract_contact_row(comp, dm)
            if (
                (row["phone_e164"] and row["phone_is_mobile"] == "True")
                or row["tg_usable"] == "True"
                or row["ig_handle"]
                or row["x_handle"]
            ):
                contact_rows.append(row)
    if not contact_rows:
        lines.append("| — | — | — | Нет найденных мобильных / TG / IG / X контактов | — | — | — | — | — | — | — | — |")
    for row in contact_rows:
        mob = row["phone_e164"] if row["phone_is_mobile"] == "True" else "—"
        tc = row["phone_carrier"]
        if row["trestle_name_match"] == "True":
            tc = f"Trestle(match, score={row['trestle_activity_score']}, grade={row['trestle_grade']})"
        tg_disp = f"{row['tg_username']} ({row['tg_last_seen']})" if row["tg_usable"] == "True" else "—"
        lines.append(
            f"| {_md_cell(row['track'], 26)} | {_md_cell(row['company_name'], 60)} | {_md_cell(row['domain'], 40)} | {_md_cell(row['dm_name'], 60)} | "
            f"{_md_cell(row['dm_role'], 60)} | {_md_cell(mob, 24)} | {_md_cell(tc, 60)} | "
            f"{_md_cell(tg_disp, 50)} | {_md_cell(row['ig_handle'], 80)} | {_md_cell(row['x_handle'], 80)} | "
            f"{_md_cell(row['linkedin_url'], 90)} | {_md_cell(row['organic_gap'], 120)} |"
        )
    lines += [
        "",
        f"- **TG Chat Hunter report:** `{payload.get('tg_report_md', '')}` (total ranked: **{payload.get('tg_candidates_count', 0)}**)",
        "",
    ]
    return "\n".join(lines)


def _run_tg_chat_hunter(
    spend_guard: SpendGuard,
    out_dir: Path,
    *,
    dry_run_discovery: bool,
) -> tuple[int, str, str]:
    from leadgen import tg_catalog_discovery as tcd

    out_json = out_dir / "top_tg_chats.json"
    out_md = out_dir / "top_tg_chats.md"
    invite_queue = out_dir / "discovered_invite_chats.jsonl"
    discovered: list[dict[str, Any]] = []
    if not dry_run_discovery and not spend_guard.halted and spend_guard.remaining_usd >= 0.002:
        try:
            discovered = tcd.discover_high_signal_tg_chats_via_social(
                treg_fn=spend_guard.call_with_cost,
                max_queries=8,
                budget_cap_usd=min(0.05, spend_guard.remaining_usd),
                out_invite_queue=invite_queue,
            ) or []
        except Exception as exc:
            logger.warning("TG social chat hunter failed: %s", exc)

    combined: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for item in discovered:
        if not isinstance(item, Mapping):
            continue
        scored = tcd.score_tg_chat_candidate(dict(item))
        key = str(scored.get("url") or scored.get("invite_code") or scored.get("handle") or "").strip().lower()
        if key and key in seen_keys:
            continue
        if key:
            seen_keys.add(key)
        combined.append(scored)

    for handle in list(tcd.CURATED_CHANNEL_POOL)[:40]:
        key = str(handle or "").strip().lstrip("@").lower()
        if not key or key in seen_keys or f"https://t.me/{key}" in seen_keys:
            continue
        seen_keys.add(key)
        combined.append(
            tcd.score_tg_chat_candidate(
                {
                    "handle": handle,
                    "url": f"https://t.me/{handle}",
                    "source_platform": "curated_pool",
                }
            )
        )

    # Enrich top public candidates with FREE t.me web metadata so real subscriber counts rank AUTO_JOIN_RO!
    try:
        from leadgen import tg_web_client
    except ImportError:
        tg_web_client = None  # type: ignore[assignment]
    if tg_web_client is not None and not dry_run_discovery:
        probed = 0
        for item in combined:
            if probed >= 30:
                break
            if item.get("is_invite") or item.get("invite_code"):
                continue
            handle = str(item.get("handle") or "").strip().lstrip("@")
            if not handle or (item.get("join_recommendation") == "SKIP" and int(item.get("chat_quality_score") or 0) == 0):
                continue
            try:
                info = tg_web_client.probe_tme_handle_web(handle)
            except Exception:
                info = None
            probed += 1
            if isinstance(info, Mapping) and str(info.get("kind") or "").lower() not in {"", "missing", "bot", "user", "unknown"}:
                item["title"] = item.get("title") or str(info.get("title") or "")
                item["bio"] = item.get("bio") or str(info.get("bio") or "")
                if info.get("subscribers"):
                    item["subscribers"] = int(info.get("subscribers") or 0)
                if info.get("kind"):
                    item["kind"] = str(info.get("kind") or "")
                rescored = tcd.score_tg_chat_candidate(item)
                item.update(rescored)

    tcd.export_ranked_tg_chats_report(combined, out_json, out_md)
    return len(combined), str(out_json), str(out_md)


def _dm_has_verified_mobile(dm: Mapping[str, Any]) -> bool:
    contacts = _extract_dm_contacts(dm)
    wa = contacts.get("whatsapp_verif")
    if not isinstance(wa, Mapping):
        return False
    phone = str(wa.get("phone_e164") or contacts.get("phone_e164") or "").strip()
    return bool(phone and wa.get("is_mobile") is True and not wa.get("is_support_rejected"))


def _load_replay_candidates(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        return []
    combined: list[dict[str, Any]] = []
    seen_doms: set[str] = set()
    for section in ("companies", "partial_phone_hits"):
        rows = raw.get(section) or []
        if not isinstance(rows, list):
            continue
        for item in rows:
            if not isinstance(item, Mapping):
                continue
            dom = str(item.get("domain") or "").strip().lower()
            if not dom or dom.endswith(".edu") or dom in seen_doms:
                continue
            seen_doms.add(dom)
            combined.append(dict(item))
    return combined


def run_canary10(
    *,
    target: int = 10,
    max_budget_usd: float = 0.85,
    out_dir: Path = Path("data/canary10"),
    dry_run_discovery: bool = False,
    mode: str = "phone-first",
    tg_phone_probe: bool = False,
    skip_tg_hunter: bool = False,
    from_companies_json: Path | None = None,
    phone_route_max_cost: float = 0.015,
    verify_owner_trestle: bool = False,
    dual_track: bool = False,
) -> dict[str, Any]:
    norm_mode = "balanced" if str(mode or "").strip().lower() == "balanced" else "phone-first"
    phone_first = norm_mode == "phone-first"
    out_path = _validate_out_dir(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    spend_guard = SpendGuard(max_budget_usd=max(0.0, float(max_budget_usd)))
    replay_mode = from_companies_json is not None

    balance_before = None if dry_run_discovery else probe_treg_balance()
    if balance_before is not None and balance_before < 0.05 and not dry_run_discovery:
        logger.warning("treg balance critically low ($%.4f); halting paid calls", balance_before)
        spend_guard.halted = True

    vein_a: list[dict[str, Any]] = []
    vein_b: list[dict[str, Any]] = []
    vein_c: list[dict[str, Any]] = []
    vein_d: list[dict[str, Any]] = []
    if replay_mode and from_companies_json is not None:
        candidates = _load_replay_candidates(from_companies_json)
    else:
        if not dry_run_discovery and not spend_guard.halted:
            if dual_track:
                vein_a = discover_vein_a_apps(max_candidates=max(8, target // 2))
                seen_a = {c["domain"] for c in vein_a}
                vein_b = discover_vein_b_meta_ads(
                    spend_guard, max_candidates=max(8, target // 2), exclude_domains=seen_a
                )
                seen_ab = seen_a | {c["domain"] for c in vein_b}
                vein_d = discover_vein_d_intl_to_us(
                    spend_guard, max_candidates=max(8, target), exclude_domains=seen_ab
                )
            else:
                vein_a = discover_vein_a_apps(max_candidates=max(12, target))
                seen_a = {c["domain"] for c in vein_a}
                vein_b = discover_vein_b_meta_ads(
                    spend_guard, max_candidates=max(12, target), exclude_domains=seen_a
                )
                seen_ab = seen_a | {c["domain"] for c in vein_b}
                vein_c = discover_vein_c_ats_hirers(
                    spend_guard, max_candidates=max(8, target // 2), exclude_domains=seen_ab
                )
            if balance_before is not None:
                spend_guard.sync_live_balance(
                    balance_before, probe_treg_balance(), safety_cushion_usd=0.15
                )
        candidates = _interleave_veins([vein_a, vein_b, vein_d] if dual_track else [vein_a, vein_b, vein_c])

    funnel: dict[str, int] = {
        "candidates_raw": len(candidates),
        "fresh_passed": 0,
        "qualified_companies": 0,
        "total_dms": 0,
        "verified_emails": 0,
        "catchall_bb_verified": 0,
        "active_online_dms": 0,
        "hlr_mobile_phones": 0,
        "trestle_verified_mobiles": 0,
        "trestle_rejected_mismatch": 0,
        "rejected_non_mobile_phones": 0,
        "tg_phone_hits": 0,
        "tg_usable_hits": 0,
        "tg_rejected_stale_or_mismatch": 0,
        "ig_x_handles_found": 0,
    }
    qualified: list[dict[str, Any]] = []
    partial_phone_hits: list[dict[str, Any]] = []

    if candidates and not dry_run_discovery and not spend_guard.halted:
        from leadgen.freshness_gate import check_company_freshness
        from leadgen.multi_dm_waterfall import _discover_founder_ig_x, find_company_decision_makers
        from leadgen.online_activity import check_dm_online_activity

        probe_cb = None
        if tg_phone_probe:
            from leadgen.tg_phone_probe import probe_phones_in_telegram

            probe_cb = probe_phones_in_telegram

        processed_candidates = 0
        for cand in candidates:
            if len(qualified) >= target or spend_guard.halted:
                break
            if (
                processed_candidates > 0
                and processed_candidates % 3 == 0
                and balance_before is not None
            ):
                spend_guard.sync_live_balance(
                    balance_before, probe_treg_balance(), safety_cushion_usd=0.15
                )
                if spend_guard.halted:
                    break
            processed_candidates += 1

            spent_before = spend_guard.spent_usd
            if replay_mode:
                fresh = cand.get("freshness") if isinstance(cand.get("freshness"), Mapping) else {"passed": True}
                fresh_cost = 0.0
                funnel["fresh_passed"] += 1
            else:
                fresh = check_company_freshness(
                    cand["company_name"],
                    cand["domain"],
                    source=cand["source"],
                    app_id=cand.get("app_id", ""),
                    page_id=cand.get("page_id", ""),
                    treg_fn=spend_guard.call_with_cost,
                    check_meta_ads=not spend_guard.halted,
                    check_social_gap=True,
                    budget_cap_usd=min(0.02, spend_guard.remaining_usd),
                )
                fresh_cost = round(max(_safe_float(fresh.get("cost_usd")), spend_guard.spent_usd - spent_before), 6)
                if not fresh.get("passed"):
                    continue
                funnel["fresh_passed"] += 1

            existing_dms = [dict(dm) for dm in (cand.get("decision_makers") or []) if isinstance(dm, Mapping)]
            already_has_mobile = replay_mode and any(_dm_has_verified_mobile(dm) for dm in existing_dms)
            reserve_end = 0.0 if skip_tg_hunter else 0.05
            enrich_pool = max(0.0, spend_guard.remaining_usd - reserve_end)
            if already_has_mobile:
                spent_before_dm = spend_guard.spent_usd
                enriched_dms: list[dict[str, Any]] = []
                for dm_copy in existing_dms:
                    contacts = _extract_dm_contacts(dm_copy)
                    dm_for_soc = {
                        "name": dm_copy.get("name", ""),
                        "first_name": dm_copy.get("first_name", ""),
                        "last_name": dm_copy.get("last_name", ""),
                        "x": contacts.get("x", ""),
                        "ig": contacts.get("ig", ""),
                    }
                    if not (dm_for_soc["x"] and dm_for_soc["ig"]) and enrich_pool >= 0.001 and not spend_guard.halted:
                        fx, fig, _soc_cost = _discover_founder_ig_x(
                            dm_for_soc,
                            str(cand.get("company_name") or ""),
                            str(cand.get("domain") or ""),
                            treg_fn=spend_guard.call_with_cost,
                            remaining_budget=min(0.01, spend_guard.remaining_usd),
                        )
                        if fx and not contacts.get("x"):
                            contacts["x"] = fx
                        if fig and not contacts.get("ig"):
                            contacts["ig"] = fig
                        dm_copy["contacts"] = contacts
                    enriched_dms.append(dm_copy)
            else:
                slots_left = (
                    max(1, len(candidates) - processed_candidates + 1)
                    if replay_mode
                    else max(1, target - len(qualified))
                )
                max_per_co = 0.08 if replay_mode else (0.06 if phone_first else 0.12)
                per_company_cap = min(max_per_co, enrich_pool / slots_left) if enrich_pool > 0 else 0.0
                if per_company_cap <= 0.002:
                    spend_guard.halted = True
                    break

                spent_before_dm = spend_guard.spent_usd
                dms = find_company_decision_makers(
                    cand["company_name"],
                    cand["domain"],
                    min_dms=2,
                    max_dms=3,
                    include_phones=True,
                    verify_emails=not phone_first,
                    phone_first=phone_first,
                    allow_apollo_bulk_enrich=False,
                    discover_socials=True,
                    tg_probe_fn=probe_cb,
                    budget_cap_usd=per_company_cap,
                    treg_fn=spend_guard.call_with_cost,
                    phone_route_max_cost=phone_route_max_cost,
                    verify_owner_trestle=verify_owner_trestle,
                ) or []
                enriched_dms = []
                for dm in dms:
                    dm_copy = dict(dm)
                    activity = check_dm_online_activity(
                        dm_copy,
                        treg_fn=spend_guard.call_with_cost,
                        allow_paid=not spend_guard.halted and spend_guard.remaining_usd >= 0.002,
                        budget_cap_usd=min(0.02, spend_guard.remaining_usd),
                    )
                    dm_copy["activity"] = activity
                    dm_copy["online_score"] = activity.get("online_score")
                    dm_tier = activity.get("online_tier") or activity.get("tier")
                    dm_copy["online_tier"] = dm_tier
                    dm_copy["best_channel"] = activity.get("best_channel")
                    enriched_dms.append(dm_copy)

            has_verified_mobile = False
            for dm_copy in enriched_dms:
                funnel["total_dms"] += 1
                contacts = _extract_dm_contacts(dm_copy)
                email = str(contacts.get("email") or dm_copy.get("work_email") or dm_copy.get("email") or "").strip()
                email_st = str(contacts.get("email_verif_status") or dm_copy.get("email_verif_status") or "").strip()
                is_valid, is_bb = _is_verified_non_generic_email(email, email_st)
                if is_valid:
                    funnel["verified_emails"] += 1
                elif is_bb:
                    funnel["catchall_bb_verified"] += 1

                act = dm_copy.get("activity") if isinstance(dm_copy.get("activity"), Mapping) else {}
                dm_tier = dm_copy.get("online_tier") or act.get("online_tier") or act.get("tier")
                tier = str(dm_tier or "").strip().upper()
                score = _safe_float(act.get("online_score", dm_copy.get("online_score")), 0.0)
                if tier in _ACTIVE_TIERS or score >= 40:
                    funnel["active_online_dms"] += 1

                wa = contacts.get("whatsapp_verif")
                if isinstance(wa, Mapping):
                    phone = str(wa.get("phone_e164") or contacts.get("phone_e164") or "").strip()
                    if phone:
                        if wa.get("is_mobile") is True and not wa.get("is_support_rejected"):
                            funnel["hlr_mobile_phones"] += 1
                            has_verified_mobile = True
                            if wa.get("trestle_checked") and wa.get("trestle_name_match") is True:
                                funnel["trestle_verified_mobiles"] += 1
                        else:
                            funnel["rejected_non_mobile_phones"] += 1
                            if wa.get("trestle_checked"):
                                funnel["trestle_rejected_mismatch"] += 1
                tg_probe = contacts.get("tg_probe")
                if isinstance(tg_probe, Mapping) and tg_probe.get("found"):
                    funnel["tg_phone_hits"] += 1
                    if tg_probe.get("tg_usable") is True:
                        funnel["tg_usable_hits"] += 1
                    else:
                        funnel["tg_rejected_stale_or_mismatch"] += 1
                if contacts.get("ig") or contacts.get("x"):
                    funnel["ig_x_handles_found"] += 1

            comp_cost = round(
                fresh_cost + max(0.0, spend_guard.spent_usd - spent_before_dm),
                6,
            )
            record = {
                "vein": cand.get("vein", ""),
                "company_name": cand.get("company_name", ""),
                "domain": cand.get("domain", ""),
                "vertical": cand.get("vertical", ""),
                "geo": cand.get("geo", "US"),
                "source": cand.get("source", ""),
                "seed_signal": cand.get("seed_signal", ""),
                "freshness": dict(fresh) if isinstance(fresh, Mapping) else {},
                "decision_makers": enriched_dms,
                "cost_usd": comp_cost,
            }
            if len(enriched_dms) >= 2:
                funnel["qualified_companies"] += 1
                qualified.append(record)
            elif enriched_dms and has_verified_mobile:
                partial_phone_hits.append(record)

    if skip_tg_hunter:
        tg_count, tg_json, tg_md = 0, "", ""
    else:
        tg_count, tg_json, tg_md = _run_tg_chat_hunter(
            spend_guard, out_path, dry_run_discovery=dry_run_discovery
        )
    balance_after = None if dry_run_discovery else probe_treg_balance()
    balance_delta = (
        round(balance_before - balance_after, 6)
        if balance_before is not None and balance_after is not None
        else None
    )

    csv_path = out_path / "phone_first_contacts.csv"
    _write_contacts_csv(csv_path, qualified, partial_phone_hits)

    payload: dict[str, Any] = {
        "generated_at": _utc_now(),
        "dry_run_discovery": dry_run_discovery,
        "mode": norm_mode,
        "target": target,
        "max_budget_usd": max_budget_usd,
        "budget_halted": spend_guard.halted,
        "balance_before_usd": balance_before,
        "balance_after_usd": balance_after,
        "balance_delta_usd": balance_delta,
        "tracked_spend_usd": spend_guard.spent_usd,
        "treg_calls": spend_guard.calls,
        "treg_blocked_calls": spend_guard.blocked_calls,
        "real_balance_checks": spend_guard.real_balance_checks,
        "funnel": funnel,
        "companies": qualified,
        "partial_phone_hits": partial_phone_hits,
        "contacts_csv": str(csv_path),
        "tg_candidates_count": tg_count,
        "tg_report_json": tg_json,
        "tg_report_md": tg_md,
        "spend_ledger": spend_guard.ledger,
    }
    json_path = out_path / "canary10_companies.json"
    md_path = out_path / "canary10_report.md"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(_render_canary10_markdown(payload), encoding="utf-8")
    return payload


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Read-only Canary-10 Company-First leadgen runner")
    parser.add_argument("--target", type=int, default=10, help="Target qualified companies (default: 10)")
    parser.add_argument(
        "--max-budget-usd",
        type=float,
        default=0.85,
        help="Hard running USD spend cap for treg calls (default: 0.85)",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("data/canary10"),
        help="Output directory for JSON and Markdown reports (default: data/canary10)",
    )
    parser.add_argument(
        "--dry-run-discovery",
        action="store_true",
        help="Offline smoke mode: zero live treg calls and zero spending",
    )
    parser.add_argument(
        "--mode",
        choices=("phone-first", "balanced"),
        default="phone-first",
        help="Enrichment mode: phone-first (default, skips paid email/Apollo bulk) or balanced",
    )
    parser.add_argument(
        "--tg-phone-probe",
        action="store_true",
        help="Reverse-probe HLR-verified mobiles in Telegram via isolated scraper_sessions/phone_checker_*.session",
    )
    parser.add_argument(
        "--skip-tg-hunter",
        action="store_true",
        help="Skip social TG chat/invite hunter step at end of run",
    )
    parser.add_argument(
        "--from-companies-json",
        type=Path,
        default=None,
        help="Replay enrichment over already-fresh companies JSON (skips discovery & freshness)",
    )
    parser.add_argument(
        "--phone-route-max-cost",
        type=float,
        default=0.015,
        help="Max X-Treg-Route-Max-Cost USD for treg.people.phone.find (default: 0.015)",
    )
    parser.add_argument(
        "--verify-owner-trestle",
        action="store_true",
        help="Verify +1 phone ownership, live Mobile line_type, and activity_score via TrestleIQ ($0.03)",
    )
    parser.add_argument(
        "--dual-track",
        action="store_true",
        help="Interleave Track 1 (US iMessage/call) with Track 2 (UK/EU-to-US WA/TG)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = parse_args(argv)
    payload = run_canary10(
        target=max(1, args.target),
        max_budget_usd=max(0.0, args.max_budget_usd),
        out_dir=args.out_dir,
        dry_run_discovery=bool(args.dry_run_discovery),
        mode=str(args.mode),
        tg_phone_probe=bool(args.tg_phone_probe),
        skip_tg_hunter=bool(args.skip_tg_hunter),
        from_companies_json=args.from_companies_json,
        phone_route_max_cost=max(0.001, float(args.phone_route_max_cost)),
        verify_owner_trestle=bool(args.verify_owner_trestle),
        dual_track=bool(args.dual_track),
    )
    print(
        json.dumps(
            {
                "qualified_companies": payload["funnel"]["qualified_companies"],
                "candidates_raw": payload["funnel"]["candidates_raw"],
                "fresh_passed": payload["funnel"]["fresh_passed"],
                "hlr_mobile_phones": payload["funnel"]["hlr_mobile_phones"],
                "trestle_verified_mobiles": payload["funnel"]["trestle_verified_mobiles"],
                "trestle_rejected_mismatch": payload["funnel"]["trestle_rejected_mismatch"],
                "tg_phone_hits": payload["funnel"]["tg_phone_hits"],
                "tg_usable_hits": payload["funnel"]["tg_usable_hits"],
                "tg_rejected_stale_or_mismatch": payload["funnel"]["tg_rejected_stale_or_mismatch"],
                "ig_x_handles_found": payload["funnel"]["ig_x_handles_found"],
                "tracked_spend_usd": payload["tracked_spend_usd"],
                "balance_before_usd": payload["balance_before_usd"],
                "balance_after_usd": payload["balance_after_usd"],
                "balance_delta_usd": payload["balance_delta_usd"],
                "budget_halted": payload["budget_halted"],
                "contacts_csv": payload["contacts_csv"],
                "out_dir": str(args.out_dir),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
