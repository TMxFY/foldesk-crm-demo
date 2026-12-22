#!/usr/bin/env python3
"""Layer 2: Company Freshness Gate executed BEFORE paid DM enrichment.

Verifies that a candidate B2C company is actually alive, monetizing, and
investing in acquisition before spending decision-maker enrichment credits:
  - Live site check (HTTP 200, non-parked, Shopify /products.json + AOV,
    paid-spend/monetization pixels & Meta Pixel fbq IDs)
  - App Store check (free iTunes lookup + Apple RSS 30-day review velocity)
  - Meta Ad Library check (budget-gated via treg.meta-ads.library.advertiser
    with fallback to treg.meta-ads.library.search)
  - Brand organic short-form gap check (free monid social first: TikTok/IG)
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import inspect
import json
import re
import ssl
import statistics
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

try:
    from leadgen.lead_helpers import domain_of
    from leadgen.monid_free_social import (
        _extract_item_epoch,
        _parse_epoch_seconds,
        fetch_instagram_reels_free,
        fetch_tiktok_videos_free,
        is_monid_free_enabled,
    )
    from leadgen.treg_client import call_with_cost
except ImportError:  # pragma: no cover - direct script execution fallback
    from lead_helpers import domain_of  # type: ignore[no-redef]
    from monid_free_social import (  # type: ignore[no-redef]
        _extract_item_epoch,
        _parse_epoch_seconds,
        fetch_instagram_reels_free,
        fetch_tiktok_videos_free,
        is_monid_free_enabled,
    )
    from treg_client import call_with_cost  # type: ignore[no-redef]

DEFAULT_HTTP_TIMEOUT_SEC = 8
EST_COST_META_ADVERTISER = 0.00165
EST_COST_META_SEARCH = 0.0015
MAX_ACTIVE_AD_AGE_DAYS = 30
CREATIVE_FATIGUE_DAYS = 21
ORGANIC_GAP_STALE_DAYS = 14
ORGANIC_GAP_LOW_VIEWS = 5000
MAX_APP_RELEASE_FRESH_DAYS = 90
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

PAID_PIXEL_PATTERNS: dict[str, re.Pattern[str]] = {
    "triplewhale": re.compile(r"(?:triplepixel|triplewhale)", re.I),
    "northbeam": re.compile(r"\bnorthbeam\b", re.I),
    "hyros": re.compile(r"\bhyros\b", re.I),
    "klaviyo": re.compile(r"\bklaviyo\b", re.I),
    "recharge": re.compile(r"(?:rechargepayments|rechargeapps|rc-container|\brecharge\b)", re.I),
    "skio": re.compile(r"(?:skio\.com|useskio|\bskio\b)", re.I),
    "meta_pixel": re.compile(r"fbq\s*\(\s*['\"]init['\"]", re.I),
    "tiktok_pixel": re.compile(r"ttq\.load\s*\(", re.I),
    "revenuecat": re.compile(r"\brevenuecat\b", re.I),
    "superwall": re.compile(r"\bsuperwall\b", re.I),
}

_FBQ_PIXEL_ID_RE = re.compile(
    r"fbq\s*\(\s*['\"]init['\"]\s*,\s*['\"](\d{15,16})['\"]",
    re.I,
)
_SHOPIFY_MARKER_RE = re.compile(
    r"(?:cdn\.shopify\.com|Shopify\.theme|myshopify\.com|shopify-section)",
    re.I,
)
_PARKED_RE = re.compile(
    r"(?:domain\s+is\s+for\s+sale|buy\s+this\s+domain|this\s+domain\s+has\s+expired|"
    r"sedo\.com/search|dan\.com/buy-domain|afternic\.com|hugedomains\.com|"
    r"parkingcrew\.net|bodis\.com|godaddy\.com/domain|parked\s+free|"
    r"<title[^>]*>[^<]*(?:parked|for\s+sale)[^<]*</title>)",
    re.I,
)
_APP_ID_RE = re.compile(r"(?:^|/id)(\d{6,12})(?:[/?#]|$)")
_TT_HANDLE_RE = re.compile(r"tiktok\.com/@([A-Za-z0-9._]{2,40})", re.I)
_IG_HANDLE_RE = re.compile(r"instagram\.com/([A-Za-z0-9._]{2,32})", re.I)
_IG_NOISE = frozenset({"p", "reel", "reels", "explore", "stories", "accounts", "directory", "tv", "about"})


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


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


def _extract_app_id(raw_app_id: str, *fallbacks: str) -> str:
    for candidate in (raw_app_id, *fallbacks):
        text = str(candidate or "").strip()
        if not text:
            continue
        if text.isdigit() and 6 <= len(text) <= 12:
            return text
        m = _APP_ID_RE.search(text)
        if m:
            return m.group(1)
    return ""


def _default_http_get(url: str, timeout: int = DEFAULT_HTTP_TIMEOUT_SEC) -> tuple[int | None, str]:
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "text/html,application/json,*/*"})
    try:
        import certifi  # type: ignore

        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read(1_048_576)
            return status, raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(65_536).decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return int(exc.code), body
    except Exception:
        return None, ""


def _fetch_url(http_get_fn: Callable[..., Any] | None, url: str) -> tuple[int | None, str]:
    getter = _default_http_get if http_get_fn is None else http_get_fn
    try:
        res = getter(url)
    except Exception:
        return None, ""
    if res is None:
        return None, ""
    if isinstance(res, tuple) and len(res) >= 2:
        code = int(res[0]) if res[0] is not None else None
        body = res[1].decode("utf-8", errors="replace") if isinstance(res[1], bytes) else str(res[1] or "")
        return code, body
    if isinstance(res, Mapping):
        code_raw = res.get("status") if res.get("status") is not None else res.get("status_code")
        code = int(code_raw) if code_raw is not None else 200
        body = str(res.get("text") or res.get("body") or "")
        return code, body
    if isinstance(res, bytes):
        return 200, res.decode("utf-8", errors="replace")
    return 200, str(res)


def _invoke_treg(
    treg_fn: Callable[..., Any] | None,
    endpoint: str,
    *,
    method: str = "POST",
    data: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    est_cost_usd: float = 0.0,
) -> tuple[int | None, dict[str, Any] | None, float]:
    if treg_fn is None:
        return call_with_cost(endpoint, method=method, data=data, headers=headers)
    try:
        sig = inspect.signature(treg_fn)
        params = sig.parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kw: dict[str, Any] = {}
        if has_varkw or "method" in params:
            kw["method"] = method
        if has_varkw or "data" in params:
            kw["data"] = data
        if has_varkw or "headers" in params:
            kw["headers"] = headers
        res = treg_fn(endpoint, **kw)
    except Exception:
        return None, None, 0.0
    if isinstance(res, tuple):
        if len(res) >= 3:
            status = int(res[0]) if res[0] is not None else None
            body = res[1] if isinstance(res[1], dict) else None
            return status, body, max(0.0, float(res[2] or 0.0))
        if len(res) == 2:
            status = int(res[0]) if res[0] is not None else None
            body = res[1] if isinstance(res[1], dict) else None
            charged = est_cost_usd if (status is not None and status < 400 and body is not None) else 0.0
            return status, body, charged
    if isinstance(res, Mapping):
        return 200, dict(res), est_cost_usd
    return None, None, 0.0


def _is_parked_html(html: str) -> bool:
    if not html:
        return False
    stripped = html.strip()
    if _PARKED_RE.search(stripped[:20_000]):
        return True
    if len(stripped) < 400 and re.search(r"coming\s+soon|under\s+construction", stripped, re.I):
        return True
    return False


def _detect_pixels(html: str) -> tuple[list[str], list[str]]:
    detected: list[str] = []
    for name, rx in PAID_PIXEL_PATTERNS.items():
        if rx.search(html):
            detected.append(name)
    pixel_ids = list(dict.fromkeys(_FBQ_PIXEL_ID_RE.findall(html)))
    if pixel_ids and "meta_pixel" not in detected:
        detected.append("meta_pixel")
    return detected, pixel_ids


def _extract_social_handles_from_html(html: str) -> dict[str, str]:
    handles: dict[str, str] = {}
    tt = _TT_HANDLE_RE.search(html)
    if tt:
        handles["tiktok"] = tt.group(1).strip(".")
    for m in _IG_HANDLE_RE.finditer(html):
        cand = m.group(1).strip("._")
        if cand and cand.lower() not in _IG_NOISE:
            handles["instagram"] = cand
            break
    return handles


def _parse_shopify_products_json(raw_text: str) -> tuple[int, float | None]:
    if not raw_text or not raw_text.lstrip().startswith("{"):
        return 0, None
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        return 0, None
    products = parsed.get("products") if isinstance(parsed, Mapping) else None
    if not isinstance(products, list) or not products:
        return 0, None
    prices: list[float] = []
    for prod in products:
        if not isinstance(prod, Mapping):
            continue
        variants = prod.get("variants")
        if isinstance(variants, list) and variants:
            for var in variants:
                if not isinstance(var, Mapping):
                    continue
                try:
                    p = float(str(var.get("price") or "").replace(",", "").strip())
                except (TypeError, ValueError):
                    continue
                if p > 0:
                    prices.append(p)
                    break
    aov = round(float(statistics.median(prices)), 2) if prices else None
    return len(products), aov


def _check_app_store(
    app_id: str,
    http_get_fn: Callable[..., Any] | None,
    now_dt: datetime,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "app_id": app_id,
        "app_name": "",
        "seller_url": "",
        "rating_count": 0,
        "average_rating": None,
        "last_release_days": None,
        "reviews_30d": 0,
        "lookup_ok": False,
    }
    if not app_id:
        return out
    st, body = _fetch_url(http_get_fn, f"https://itunes.apple.com/lookup?id={app_id}&country=us")
    if st == 200 and body:
        try:
            parsed = json.loads(body)
            results = parsed.get("results") if isinstance(parsed, Mapping) else None
            if isinstance(results, list) and results and isinstance(results[0], Mapping):
                item = results[0]
                out["lookup_ok"] = True
                out["app_name"] = str(item.get("trackName") or "").strip()
                out["seller_url"] = str(item.get("sellerUrl") or "").strip()
                out["rating_count"] = int(item.get("userRatingCount") or 0)
                if item.get("averageUserRating") is not None:
                    out["average_rating"] = round(float(item["averageUserRating"]), 2)
                rel_epoch = _parse_epoch_seconds(item.get("currentVersionReleaseDate"), now=now_dt)
                if rel_epoch is not None:
                    out["last_release_days"] = max(0.0, round((now_dt.timestamp() - rel_epoch) / 86400.0, 1))
        except (json.JSONDecodeError, TypeError, ValueError):
            pass

    rss_st, rss_body = _fetch_url(
        http_get_fn,
        f"https://itunes.apple.com/us/rss/customerreviews/id={app_id}/sortBy=mostRecent/json",
    )
    if rss_st == 200 and rss_body:
        try:
            rss = json.loads(rss_body)
            feed = rss.get("feed") if isinstance(rss, Mapping) else None
            raw_entries = feed.get("entry") if isinstance(feed, Mapping) else None
            entries = (
                raw_entries
                if isinstance(raw_entries, list)
                else ([raw_entries] if isinstance(raw_entries, Mapping) else [])
            )
            cutoff = now_dt.timestamp() - (30 * 86400.0)
            count_30d = 0
            for entry in entries:
                if not isinstance(entry, Mapping):
                    continue
                if "im:rating" not in entry and "content" not in entry:
                    continue
                upd = entry.get("updated")
                upd_label = upd.get("label") if isinstance(upd, Mapping) else upd
                epoch = _parse_epoch_seconds(upd_label, now=now_dt)
                if epoch is not None and epoch >= cutoff:
                    count_30d += 1
            out["reviews_30d"] = count_30d
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    return out


def _extract_ads_list(payload: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(payload, Mapping):
        return []
    containers: list[Mapping[str, Any]] = [payload]
    for k in ("output", "data", "result"):
        sub = payload.get(k)
        if isinstance(sub, Mapping):
            containers.append(sub)
            for inner_k in ("data", "result"):
                inner = sub.get(inner_k)
                if isinstance(inner, Mapping):
                    containers.append(inner)
    for box in containers:
        for list_k in ("ads", "items", "results", "data"):
            cand = box.get(list_k)
            if isinstance(cand, list):
                return [x for x in cand if isinstance(x, Mapping)]
    return []


def _is_active_us_en_ad(ad: Mapping[str, Any]) -> bool:
    if ad.get("is_active") is False or ad.get("active") is False:
        return False
    status = str(ad.get("status") or "").strip().lower()
    if status in {"inactive", "paused", "ended", "archived"}:
        return False
    countries = ad.get("countries") or ad.get("targeted_countries") or ad.get("country_codes")
    if isinstance(countries, list) and countries:
        norm = {str(c).strip().upper() for c in countries if str(c).strip()}
        if norm and not (norm & {"US", "USA", "GB", "UK", "CA", "AU", "NZ", "IE", "ALL", "WW", "GLOBAL"}):
            return False
    lang = str(ad.get("language") or ad.get("lang") or "").strip().lower()
    if lang and not lang.startswith(("en", "und")):
        return False
    return True


def _extract_ad_start_epoch(ad: Mapping[str, Any], now_dt: datetime) -> int | None:
    snap = ad.get("snapshot") if isinstance(ad.get("snapshot"), Mapping) else {}
    for src in (ad, snap):
        for key in (
            "start_date",
            "startDate",
            "ad_delivery_start_time",
            "started_at",
            "ad_creation_time",
            "creation_time",
            "created_at",
            "createdAt",
            "start_date_formatted",
        ):
            if key in src:
                ep = _parse_epoch_seconds(src.get(key), now=now_dt)
                if ep is not None:
                    return ep
    return None


def _check_meta_ads(
    *,
    company_name: str,
    domain: str,
    page_id: str,
    treg_fn: Callable[..., Any] | None,
    remaining_budget: float,
    now_dt: datetime,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "active_ads_count": 0,
        "newest_ad_age_days": None,
        "oldest_ad_age_days": None,
        "creative_fatigue_hook": False,
        "cost_usd": 0.0,
        "endpoint_used": "",
        "checked": False,
    }
    spent = 0.0
    ads: list[dict[str, Any]] = []

    if (page_id or domain or company_name) and remaining_budget >= EST_COST_META_ADVERTISER - 1e-9:
        body: dict[str, Any] = {}
        if page_id:
            body["page_id"] = str(page_id).strip()
        if domain:
            body["company_domain"] = domain
        if company_name:
            body["company_name"] = company_name
        st, payload, cost = _invoke_treg(
            treg_fn,
            "treg.meta-ads.library.advertiser",
            method="POST",
            data=body,
            headers={"X-Treg-Route-Max-Cost": str(round(min(0.02, remaining_budget), 4))},
            est_cost_usd=EST_COST_META_ADVERTISER,
        )
        spent += cost
        out["checked"] = True
        out["endpoint_used"] = "treg.meta-ads.library.advertiser"
        if st is not None and st < 400:
            ads = _extract_ads_list(payload)

    if not ads and company_name and (remaining_budget - spent) >= EST_COST_META_SEARCH - 1e-9:
        st2, payload2, cost2 = _invoke_treg(
            treg_fn,
            "treg.meta-ads.library.search",
            method="POST",
            data={"q": company_name, "country": "US"},
            headers={"X-Treg-Route-Max-Cost": str(round(min(0.02, remaining_budget - spent), 4))},
            est_cost_usd=EST_COST_META_SEARCH,
        )
        spent += cost2
        out["checked"] = True
        out["endpoint_used"] = "treg.meta-ads.library.search"
        if st2 is not None and st2 < 400:
            ads = _extract_ads_list(payload2)

    active = [a for a in ads if _is_active_us_en_ad(a)]
    ages: list[float] = []
    for ad in active:
        ep = _extract_ad_start_epoch(ad, now_dt)
        if ep is not None:
            ages.append(max(0.0, round((now_dt.timestamp() - ep) / 86400.0, 1)))
    out["active_ads_count"] = len(active)
    if ages:
        out["newest_ad_age_days"] = min(ages)
        out["oldest_ad_age_days"] = max(ages)
        out["creative_fatigue_hook"] = out["oldest_ad_age_days"] >= CREATIVE_FATIGUE_DAYS
    out["cost_usd"] = round(spent, 6)
    return out


def _extract_view_count(item: Mapping[str, Any]) -> int | None:
    for key in ("playCount", "play_count", "views", "viewCount", "view_count", "videoViewCount"):
        raw = item.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            val = int(float(raw))
        except (TypeError, ValueError):
            continue
        if val >= 0:
            return val
    return None


def _extract_social_items(payload: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(payload, Mapping):
        return []
    for list_k in ("videos", "reels", "posts", "items", "results"):
        cand = payload.get(list_k)
        if isinstance(cand, list):
            return [x for x in cand if isinstance(x, Mapping)]
    for wrap_k in ("data", "output", "result"):
        sub = payload.get(wrap_k)
        if isinstance(sub, Mapping):
            for list_k in ("videos", "reels", "posts", "items", "results"):
                cand = sub.get(list_k)
                if isinstance(cand, list):
                    return [x for x in cand if isinstance(x, Mapping)]
    return []


def _format_views_short(views: int | None) -> str:
    if views is None:
        return "n/a"
    if views >= 1_000_000:
        return f"{views / 1_000_000:.1f}M"
    if views >= 1_000:
        return f"{views / 1_000:.1f}K"
    return str(views)


def _check_organic_gap(
    *,
    company_name: str,
    domain: str,
    site_handles: Mapping[str, str],
    social_fn: Callable[..., Any] | None,
    now_dt: datetime,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "checked": False,
        "has_gap": False,
        "weak_organic": False,
        "platform": "",
        "handle": "",
        "median_views": None,
        "last_post_age_days": None,
        "organic_gap_note": "",
    }
    fallback_slug = re.sub(r"[^a-z0-9]", "", (domain.split(".", 1)[0] if domain else company_name).lower())
    targets: list[tuple[str, str]] = []
    if site_handles.get("tiktok"):
        targets.append(("tiktok", site_handles["tiktok"]))
    elif fallback_slug:
        targets.append(("tiktok", fallback_slug))
    if site_handles.get("instagram"):
        targets.append(("instagram", site_handles["instagram"]))
    elif fallback_slug:
        targets.append(("instagram", fallback_slug))

    if not targets:
        return out

    if social_fn is None and not is_monid_free_enabled():
        return out

    best_observation: dict[str, Any] | None = None
    for platform, handle in targets:
        payload: dict[str, Any] | None = None
        if social_fn is not None:
            try:
                sig = inspect.signature(social_fn)
                pnames = list(sig.parameters.keys())
                if "platform" in pnames:
                    res = social_fn(platform, handle)
                elif len(pnames) >= 2 and pnames[0] in {"company_name", "company"}:
                    res = social_fn(company_name, domain)
                else:
                    res = social_fn(platform, handle)
                payload = dict(res) if isinstance(res, Mapping) else None
            except Exception:
                payload = None
        else:
            if platform == "tiktok":
                payload = fetch_tiktok_videos_free(handle, limit=6, lane="discovery_tt_yt", allow_paid_fallback=False)
            elif platform == "instagram":
                try:
                    ig_sig = inspect.signature(fetch_instagram_reels_free)
                    if "allow_paid_fallback" in ig_sig.parameters:
                        payload = fetch_instagram_reels_free(handle, limit=6, lane="contact_waterfall", allow_paid_fallback=False)
                    else:
                        # Avoid unguarded paid fallback outside SpendGuard when monid_free_social lacks the flag.
                        payload = None
                except Exception:
                    payload = None

        if not payload:
            continue
        out["checked"] = True
        median_views: int | None = None
        last_age: float | None = None

        if payload.get("median_views") is not None:
            try:
                median_views = int(float(payload["median_views"]))
            except (TypeError, ValueError):
                median_views = None
        if payload.get("last_post_age_days") is not None:
            try:
                last_age = max(0.0, round(float(payload["last_post_age_days"]), 1))
            except (TypeError, ValueError):
                last_age = None

        items = _extract_social_items(payload)
        if items:
            if median_views is None:
                views = [v for it in items if (v := _extract_view_count(it)) is not None]
                if views:
                    median_views = int(round(statistics.median(views)))
            if last_age is None:
                epochs = [ep for it in items if (ep := _extract_item_epoch(it, now=now_dt)) is not None]
                if epochs:
                    newest = max(epochs)
                    last_age = max(0.0, round((now_dt.timestamp() - newest) / 86400.0, 1))

        obs = {
            "platform": platform,
            "handle": handle,
            "median_views": median_views,
            "last_post_age_days": last_age,
            "empty": isinstance(payload, Mapping) and not items and median_views is None and last_age is None,
        }
        if best_observation is None or (not obs["empty"] and best_observation["empty"]):
            best_observation = obs
        if not obs["empty"]:
            break

    if best_observation is None:
        return out

    plat = best_observation["platform"]
    handle = best_observation["handle"]
    med = best_observation["median_views"]
    age = best_observation["last_post_age_days"]
    out["platform"] = plat
    out["handle"] = handle
    out["median_views"] = med
    out["last_post_age_days"] = age

    is_stale = age is not None and age > ORGANIC_GAP_STALE_DAYS
    is_low = med is not None and med < ORGANIC_GAP_LOW_VIEWS
    if is_stale or is_low or best_observation["empty"]:
        out["has_gap"] = True
        out["weak_organic"] = True
        parts: list[str] = []
        if age is not None:
            parts.append(f"last post {int(round(age))}d ago")
        if med is not None:
            parts.append(f"median {_format_views_short(med)} views")
        if not parts:
            parts.append("no recent organic short-form posts")
        out["organic_gap_note"] = f"{plat.title()} @{handle}: " + ", ".join(parts)
    else:
        out["organic_gap_note"] = (
            f"{plat.title()} @{handle}: active "
            f"(last post {int(round(age or 0))}d ago, median {_format_views_short(med)} views)"
        )
    return out


def check_company_freshness(
    company_name: str,
    domain: str,
    *,
    source: str = "",
    app_id: str = "",
    page_id: str = "",
    treg_fn: Callable[..., Any] | None = None,
    http_get_fn: Callable[..., Any] | None = None,
    social_fn: Callable[..., Any] | None = None,
    check_meta_ads: bool = True,
    check_social_gap: bool = True,
    budget_cap_usd: float = 0.02,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run Layer 2 freshness & budget-proof checks before paid DM enrichment."""
    now_dt = _utc_now(now)
    clean_company = " ".join(str(company_name or "").split()).strip()
    clean_dom = _clean_domain(domain)
    resolved_app_id = _extract_app_id(app_id, domain, source)

    freshness_reasons: list[str] = []
    fail_reasons: list[str] = []
    budget_proof: list[str] = []
    detected_pixels: list[str] = []
    pixel_ids: list[str] = []
    site_handles: dict[str, str] = {}
    aov_est: float | None = None
    shopify_products_count = 0
    is_shopify = False
    site_ok = False
    site_status: int | None = None
    parked = False

    if clean_dom:
        site_status, html = _fetch_url(http_get_fn, f"https://{clean_dom}")
        if site_status is not None and 200 <= site_status < 400 and html:
            if _is_parked_html(html):
                parked = True
                fail_reasons.append("parked_domain")
            else:
                site_ok = True
                detected_pixels, pixel_ids = _detect_pixels(html)
                site_handles = _extract_social_handles_from_html(html)
                is_shopify = bool(_SHOPIFY_MARKER_RE.search(html))
                prod_st, prod_body = _fetch_url(http_get_fn, f"https://{clean_dom}/products.json?limit=5")
                if prod_st == 200 and prod_body:
                    cnt, med_price = _parse_shopify_products_json(prod_body)
                    if cnt > 0:
                        is_shopify = True
                        shopify_products_count = cnt
                        aov_est = med_price
                        freshness_reasons.append(f"shopify_active_catalog:{cnt}")
                        aov_tag = f"_aov_${aov_est:.0f}" if aov_est is not None else ""
                        budget_proof.append(f"shopify:{cnt}_products{aov_tag}")
                for px in detected_pixels:
                    budget_proof.append(f"pixel:{px}")
                if detected_pixels:
                    freshness_reasons.append(f"paid_or_monetization_pixels:{len(detected_pixels)}")
        else:
            fail_reasons.append(f"site_unreachable:{site_status or 'error'}")

    app_info = _check_app_store(resolved_app_id, http_get_fn, now_dt) if resolved_app_id else {
        "app_id": "",
        "app_name": "",
        "seller_url": "",
        "rating_count": 0,
        "average_rating": None,
        "last_release_days": None,
        "reviews_30d": 0,
        "lookup_ok": False,
    }
    app_reviews_30d = int(app_info["reviews_30d"])
    app_last_release_days = app_info["last_release_days"]
    if app_reviews_30d > 0:
        freshness_reasons.append(f"app_reviews_30d:{app_reviews_30d}")
        budget_proof.append(f"app_store:{app_reviews_30d}_reviews_30d")
    if app_last_release_days is not None and app_last_release_days <= MAX_APP_RELEASE_FRESH_DAYS:
        freshness_reasons.append(f"app_release_recent:{app_last_release_days:.0f}d")

    total_cost = 0.0
    meta_info: dict[str, Any] = {
        "active_ads_count": 0,
        "newest_ad_age_days": None,
        "oldest_ad_age_days": None,
        "creative_fatigue_hook": False,
        "cost_usd": 0.0,
        "endpoint_used": "",
        "checked": False,
    }
    if check_meta_ads and (page_id or clean_dom or clean_company) and not parked and budget_cap_usd > 0:
        meta_info = _check_meta_ads(
            company_name=clean_company,
            domain=clean_dom,
            page_id=page_id,
            treg_fn=treg_fn,
            remaining_budget=max(0.0, float(budget_cap_usd) - total_cost),
            now_dt=now_dt,
        )
        total_cost += float(meta_info["cost_usd"])
        active_ads = int(meta_info["active_ads_count"])
        newest_age = meta_info["newest_ad_age_days"]
        oldest_age = meta_info["oldest_ad_age_days"]
        if active_ads > 0:
            budget_proof.append(f"meta_ads:{active_ads}_active")
            if newest_age is None or newest_age <= MAX_ACTIVE_AD_AGE_DAYS:
                freshness_reasons.append(f"meta_ads_active_fresh:{active_ads}")
                if oldest_age is not None and oldest_age >= CREATIVE_FATIGUE_DAYS:
                    freshness_reasons.append(f"creative_fatigue_hook:{oldest_age:.0f}d")
            else:
                fail_reasons.append(f"stale_meta_ads_over_{MAX_ACTIVE_AD_AGE_DAYS}d")

    organic_gap: dict[str, Any] = {
        "checked": False,
        "has_gap": False,
        "weak_organic": False,
        "platform": "",
        "handle": "",
        "median_views": None,
        "last_post_age_days": None,
        "organic_gap_note": "",
    }
    if check_social_gap and not parked:
        organic_gap = _check_organic_gap(
            company_name=clean_company,
            domain=clean_dom,
            site_handles=site_handles,
            social_fn=social_fn,
            now_dt=now_dt,
        )

    has_live_signal = bool(freshness_reasons)
    non_pixel_fresh = [r for r in freshness_reasons if not r.startswith("pixel:")]
    stale_ads_only = (
        "stale_meta_ads_over_30d" in fail_reasons
        and not non_pixel_fresh
    )
    if parked:
        passed = False
    elif not has_live_signal:
        passed = False
        if "no_freshness_signal" not in fail_reasons:
            fail_reasons.append("no_freshness_signal")
    elif stale_ads_only:
        passed = False
    else:
        # Remove soft site_unreachable failure when App Store or Meta Ads proved life
        if not clean_dom or app_info["lookup_ok"] or int(meta_info["active_ads_count"]) > 0:
            fail_reasons = [r for r in fail_reasons if not r.startswith("site_unreachable:")]
            passed = True
        else:
            passed = site_ok

    return {
        "passed": passed,
        "freshness_reasons": freshness_reasons,
        "fail_reasons": fail_reasons,
        "budget_proof": list(dict.fromkeys(budget_proof)),
        "organic_gap": organic_gap,
        "pixel_ids": pixel_ids,
        "aov_est": aov_est,
        "active_ads_count": int(meta_info["active_ads_count"]),
        "newest_ad_age_days": meta_info["newest_ad_age_days"],
        "oldest_ad_age_days": meta_info["oldest_ad_age_days"],
        "app_reviews_30d": app_reviews_30d,
        "app_last_release_days": app_last_release_days,
        "cost_usd": round(total_cost, 6),
        "signals": {
            "source": source,
            "domain": clean_dom,
            "company_name": clean_company,
            "site_ok": site_ok,
            "site_status": site_status,
            "parked": parked,
            "is_shopify": is_shopify,
            "shopify_products_count": shopify_products_count,
            "pixels": detected_pixels,
            "site_social_handles": site_handles,
            "app_store": app_info,
            "meta_ads": {
                "checked": bool(meta_info["checked"]),
                "endpoint_used": meta_info["endpoint_used"],
                "creative_fatigue_hook": bool(meta_info["creative_fatigue_hook"]),
            },
        },
    }
